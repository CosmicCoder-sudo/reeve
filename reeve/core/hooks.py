"""Shell hooks: the owner's scripts around the agent's own actions.

The enforcement layer *above* the guard: a config-declared script can
inspect, veto or reshape a tool call before the guard even sees it
(`pre_tool_call`), inject context into or veto the whole turn before the
model is called (`pre_llm_call`), and observe results (`post_tool_call`).
The contract comes from a bigger engine: JSON payload on stdin, one of
two response dialects on stdout, exit code 2 = block, fail-open by
default with an explicit `fail_closed` for pre_tool_call only.

Consent is per (event, exact command) pair in an allowlist file next to
the database; interactive sessions prompt once, unattended contexts skip
unapproved hooks with a warning — a hook can never become an unattended
bypass. No hook failure can crash the turn, and no hook replaces the
guard: the gate still evaluates the (possibly modified) arguments.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from reeve.config import HooksConfig

HOOK_EVENTS = ("pre_llm_call", "pre_tool_call", "post_tool_call",
               "post_llm_call", "session_start", "session_end")
BLOCK_EXIT_CODE = 2
_MAX_MESSAGE_CHARS = 400
_MAX_HOOK_TIMEOUT = 300

# Events whose specs may carry a `matcher` (fullmatch on the tool name).
_TOOL_EVENTS = {"pre_tool_call", "post_tool_call"}


@dataclass(frozen=True)
class HookSpec:
    """One parsed hook entry; argv[0] is executed directly, no shell."""

    event: str
    argv: list[str]
    raw_command: str
    matcher: re.Pattern[str] | None
    timeout: int
    fail_closed: bool


@dataclass(frozen=True)
class HookToolOutcome:
    """Result of pre_tool_call hooks: block, or args possibly modified."""

    blocked: bool = False
    message: str = ""
    args: dict[str, Any] | None = None  # non-None → the guard sees these


@dataclass(frozen=True)
class HookLLMOutcome:
    """Result of pre_llm_call hooks: veto the turn, or context to append."""

    blocked: bool = False
    message: str = ""
    context: str = ""


def parse_hook_specs(config: HooksConfig) -> list[HookSpec]:
    """Config → validated specs; malformed entries warn-and-skip."""
    specs: list[HookSpec] = []
    for event in HOOK_EVENTS:
        for entry in getattr(config, event):
            specs.extend(_parse_entry(event, entry))
    return specs


def _parse_entry(event: str, entry: Any) -> list[HookSpec]:
    try:
        argv = _split_command(str(entry.command))
        if not argv:
            raise ValueError("пустая команда")
        matcher = None
        raw_matcher = str(entry.matcher or "").strip()
        if raw_matcher:
            if event not in _TOOL_EVENTS:
                print(f"[hooks] matcher у «{event}» игнорируется (только для tool-событий)", file=sys.stderr)
            else:
                matcher = re.compile(raw_matcher)
        return [
            HookSpec(
                event=event,
                argv=argv,
                raw_command=str(entry.command),
                matcher=matcher,
                timeout=int(min(max(entry.timeout, 1), _MAX_HOOK_TIMEOUT)),
                fail_closed=bool(entry.fail_closed),
            )
        ]
    except Exception as exc:  # noqa: BLE001 — a bad entry must not break the rest
        print(f"[hooks] пропуск битой записи для «{event}»: {exc}", file=sys.stderr)
        return []


def _split_command(command: str) -> list[str]:
    argv = shlex.split(command)
    if argv:
        argv[0] = os.path.expanduser(argv[0])
    return argv


class HookConsent:
    """Allowlist of (event, command) pairs, next to the state file."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def is_approved(self, event: str, command: str) -> bool:
        for record in self._read():
            if record.get("event") == event and record.get("command") == command:
                return True
        return False

    def approve(self, event: str, command: str) -> None:
        records = self._read()
        records.append({"event": event, "command": command, "approved_at": _now()})
        self._write(records)

    def _read(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return list(data.get("approvals", [])) if isinstance(data, dict) else []
        except (OSError, json.JSONDecodeError):
            return []  # a broken allowlist never grants, never crashes

    def _write(self, records: list[dict[str, Any]]) -> None:
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"approvals": records}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass  # last-resort: consent not persisted, prompt again next time


def _now() -> str:
    import datetime

    return datetime.datetime.now().isoformat(timespec="seconds")


class HookRunner:
    """Executes parsed hooks with consent, timeouts and honest failures."""

    def __init__(
        self,
        specs: list[HookSpec],
        *,
        consent: HookConsent,
        accept: bool = False,
        confirm: Callable[[str], bool] | None = None,
        interactive: bool = False,
        cwd: Path,
    ) -> None:
        self._by_event: dict[str, list[HookSpec]] = {event: [] for event in HOOK_EVENTS}
        for spec in specs:
            self._by_event[spec.event].append(spec)
        self._consent = consent
        self._accept = accept or os.environ.get("REEVE_ACCEPT_HOOKS", "").strip() == "1"
        self._confirm = confirm
        self._interactive = interactive
        self._cwd = Path(cwd)
        self._warned: set[tuple[str, str]] = set()

    # ------------------------------------------------------------- presence

    def __bool__(self) -> bool:
        return any(self._by_event.values())

    def has_pre_llm(self) -> bool:
        return bool(self._by_event["pre_llm_call"])

    def has_pre_tool(self) -> bool:
        return bool(self._by_event["pre_tool_call"])

    # -------------------------------------------------------------- events

    def run_pre_llm(self, *, user_message: str, session_id: str | None, model: str, platform: str) -> HookLLMOutcome:
        blocked: str | None = None
        context: str = ""
        for spec in self._by_event["pre_llm_call"]:
            allowed, payload = self._permitted(spec)
            if not allowed:
                continue
            response = self._invoke(spec, {
                "hook_event_name": "pre_llm_call",
                "tool_name": None,
                "tool_input": None,
                "user_message": user_message[:8000],
                "session_id": session_id or "",
                "model": model,
                "platform": platform,
            })
            decision = _read_field(response, ("action", "decision"))
            if decision == "block":
                blocked = _read_field(response, ("message", "reason")) or "Ход остановлен хуком."
                break
            text = response.get("context")
            if isinstance(text, str) and text.strip():
                context += text.strip() + "\n"
        return HookLLMOutcome(blocked=bool(blocked), message=blocked or "", context=context.strip())

    def run_pre_tool(self, *, tool_name: str, args: dict[str, Any], session_id: str | None) -> HookToolOutcome:
        effective = dict(args)
        for spec in self._by_event["pre_tool_call"]:
            if spec.matcher is not None and spec.matcher.fullmatch(tool_name) is None:
                continue
            allowed, _payload = self._permitted(spec)
            if not allowed:
                continue
            response = self._invoke(spec, {
                "hook_event_name": "pre_tool_call",
                "tool_name": tool_name,
                "tool_input": effective,
                "session_id": session_id or "",
            })
            decision = _read_field(response, ("action", "decision"))
            if decision == "block":
                message = _read_field(response, ("message", "reason")) or "Действие заблокировано хуком."
                return HookToolOutcome(blocked=True, message=message)
            if decision == "modify":
                patch = response.get("args") or response.get("tool_input")
                if isinstance(patch, dict):
                    effective.update(patch)  # shallow merge, later hook wins
        return HookToolOutcome(args=effective if effective != args else None)

    def run_post_tool(
        self, *, tool_name: str, args: dict[str, Any], result: str, duration_ms: int, session_id: str | None
    ) -> None:
        for spec in self._by_event["post_tool_call"]:
            if spec.matcher is not None and spec.matcher.fullmatch(tool_name) is None:
                continue
            allowed, _payload = self._permitted(spec)
            if not allowed:
                continue
            self._invoke(spec, {
                "hook_event_name": "post_tool_call",
                "tool_name": tool_name,
                "tool_input": args,
                "result": result[:8000],
                "duration_ms": duration_ms,
                "session_id": session_id or "",
            })

    # ---------------------- informational events (responses are ignored)

    def run_post_llm(self, *, model: str, usage_total: int, duration_ms: int,
                     session_id: str | None, stop_reason: str) -> None:
        for spec in self._by_event["post_llm_call"]:
            allowed, _payload = self._permitted(spec)
            if not allowed:
                continue
            self._invoke(spec, {
                "hook_event_name": "post_llm_call",
                "model": model,
                "usage_total_tokens": usage_total,
                "duration_ms": duration_ms,
                "stop_reason": stop_reason,
                "session_id": session_id or "",
            })

    def run_session_start(self, *, session_id: str | None, model: str, platform: str) -> None:
        for spec in self._by_event["session_start"]:
            allowed, _payload = self._permitted(spec)
            if not allowed:
                continue
            self._invoke(spec, {
                "hook_event_name": "session_start",
                "session_id": session_id or "",
                "model": model,
                "platform": platform,
            })

    def run_session_end(self, *, session_id: str | None) -> None:
        for spec in self._by_event["session_end"]:
            allowed, _payload = self._permitted(spec)
            if not allowed:
                continue
            self._invoke(spec, {
                "hook_event_name": "session_end",
                "session_id": session_id or "",
            })

    # ------------------------------------------------------------ machinery

    def _permitted(self, spec: HookSpec) -> tuple[bool, str]:
        """Consent gate; returns (allowed, payload_note)."""
        if self._accept or self._consent.is_approved(spec.event, spec.raw_command):
            return True, ""
        if self._interactive and self._confirm is not None:
            if self._confirm(
                f"Разрешить shell-хук для «{spec.event}»?\n  команда: {spec.raw_command}\n"
                "(одобрение запоминается в allowlist)"
            ):
                self._consent.approve(spec.event, spec.raw_command)
                return True, ""
        if (spec.event, spec.raw_command) not in self._warned:
            self._warned.add((spec.event, spec.raw_command))
            print(f"[hooks] «{spec.raw_command}» не одобрен для {spec.event} — пропускаю", file=sys.stderr)
        return False, ""

    def _invoke(self, spec: HookSpec, payload: dict[str, Any]) -> dict[str, Any]:
        """Spawn the hook, feed it JSON, parse its answer. Never raises."""
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                spec.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=self._cwd,
                start_new_session=True,
            )
        except OSError as exc:
            return self._failure(spec, f"не удалось запустить ({exc.__class__.__name__})", started)
        try:
            stdout, stderr = proc.communicate(json.dumps(payload, ensure_ascii=False, default=str), timeout=spec.timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            return self._failure(spec, f"таймаут {spec.timeout} с", started)
        duration_ms = int((time.monotonic() - started) * 1000)
        _ = duration_ms  # available to callers via post_tool; hooks see their own clock

        if spec.event == "pre_tool_call" and proc.returncode == BLOCK_EXIT_CODE:
            message = _message_from_json(stdout) or (stderr or "").strip()[:_MAX_MESSAGE_CHARS]
            return {"action": "block", "message": message or "Заблокировано хуком (exit 2)."}
        response = _parse_json(stdout)
        if response is None:
            return self._failure(spec, f"exit {proc.returncode}, stdout не JSON", started)
        return response

    def _failure(self, spec: HookSpec, reason: str, started: float) -> dict[str, Any]:
        if spec.fail_closed and spec.event == "pre_tool_call":
            return {"action": "block", "message": f"хук {spec.raw_command} закрылся с ошибкой: {reason}"}
        print(f"[hooks] {spec.event}: «{spec.raw_command}» — {reason} (fail-open)", file=sys.stderr)
        return {}


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _parse_json(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _message_from_json(stdout: str | None) -> str | None:
    data = _parse_json(stdout)
    if data is None:
        return None
    return _read_field(data, ("message", "reason"))


def _read_field(data: dict[str, Any], names: tuple[str, ...]) -> str | None:
    for name in names:
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:_MAX_MESSAGE_CHARS]
    return None
