"""Persistent Python kernel for programmatic tool calling (execute_code).

One child interpreter per loop, created lazily and kept alive: cells run
via `exec()` into a persistent globals dict, so variables and imports
survive between calls — the whole economy of PTC. Tool access goes over
two dedicated pipes (requests out, results in); **every request is
executed by the parent through the same registry and approval gate as a
normal tool call**, so the script cannot smuggle an action past the
guard. The child's environment is scrubbed of anything that smells like
a secret; the whitelist of callable tools is fixed at spawn.

Protocol: the parent writes one JSON line `{"id", "code", "cwd"}` to the
child's stdin; the child prints a framed reply `REEVE_RES <len>\\n<payload>`
on stdout. Between the two, tool requests arrive as JSON lines on the
RPC pipe, and the parent's select loop serves them inline — single
threaded, no locks. A cell that overruns its timeout loses the kernel
deliberately: the process tree is killed and the model is told so.
"""

from __future__ import annotations

import atexit
import json
import os
import selectors
import signal
import subprocess
import sys
import time


def _selected_fileobjs(events: list) -> list:
    """Registered file objects from a selectors.select() result.

    Python versions disagree on the element shape: 3.12 returns
    SelectorKey objects, newer builds return (key, events) tuples —
    accept both so the fd ceiling bug stays fixed everywhere.
    """
    result = []
    for item in events:
        key = item[0] if isinstance(item, tuple) else item
        result.append(key.fileobj)
    return result
from pathlib import Path
from typing import Any, Callable

_FRAME_PREFIX = b"REEVE_RES "
DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_MAX_TOOL_CALLS = 50
STDOUT_LIMIT = 50_000

# Tools a script may call; everything else the registry has stays
# parent-side. The stub module is generated from this list at spawn.
DEFAULT_ALLOWED_TOOLS = ("read_file", "list_files", "search_files", "web_search", "web_fetch")

_BOOTSTRAP = r'''
import contextlib, io, json, os, sys, types

_globals = {"__name__": "kernel_cell", "__builtins__": __builtins__}

_read_fd = int(os.environ["REEVE_RPC_READ"])
_write_fd = int(os.environ["REEVE_RPC_WRITE"])
_rpc_out = os.fdopen(_write_fd, "w", encoding="utf-8", buffering=1)
_rpc_in = os.fdopen(_read_fd, "r", encoding="utf-8")


def _rpc_call(tool, args):
    _rpc_out.write(json.dumps({"tool": tool, "args": args}, ensure_ascii=False) + "\n")
    line = _rpc_in.readline()
    if not line:
        raise RuntimeError("RPC-канал закрыт родителем")
    data = json.loads(line)
    if data.get("ok"):
        return data.get("result")
    raise RuntimeError(data.get("error") or "инструмент не выполнен")


_mod = types.ModuleType("reeve_tools")


def _make(name):
    def fn(**kwargs):
        return _rpc_call(name, kwargs)
    fn.__name__ = name
    fn.__doc__ = "Инструмент Reeve: проходит через страж, как обычный вызов."
    return fn


for _name in json.loads(os.environ.get("REEVE_KERNEL_TOOLS", "[]")):
    setattr(_mod, _name, _make(_name))
_mod._call = _rpc_call
sys.modules["reeve_tools"] = _mod
_globals["reeve_tools"] = _mod

while True:
    line = sys.stdin.readline()
    if not line:
        break
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        continue
    code = request.get("code", "")
    cwd = request.get("cwd")
    if cwd:
        try:
            os.chdir(cwd)
        except OSError:
            pass
    out, err = io.StringIO(), io.StringIO()
    status, error = "ok", None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(compile(code, "<cell>", "exec"), _globals)
    except BaseException as exc:  # an error in user code is data, not a crash
        status = "error"
        error = f"{type(exc).__name__}: {exc}"
    payload = json.dumps(
        {"status": status, "output": out.getvalue(), "stderr": err.getvalue(), "error": error},
        ensure_ascii=False, default=str,
    ).encode("utf-8")
    sys.stdout.buffer.write(b"REEVE_RES %d\n" % len(payload))
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()
'''


def scrubbed_env(allowed_tools: list[str]) -> dict[str, str]:
    """Child environment without anything that smells like a secret."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(mark in upper for mark in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PASSWD")):
            continue
        if upper.startswith("REEVE_"):
            continue
        env[key] = value
    env["REEVE_KERNEL_TOOLS"] = json.dumps(allowed_tools)
    return env


class ToolKernel:
    """One persistent interpreter; cells share globals, tools share the guard."""

    def __init__(
        self,
        *,
        tool_call: Callable[[str, dict[str, Any]], str],
        allowed_tools: list[str],
        workdir: Path,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
    ) -> None:
        self._tool_call = tool_call
        self._allowed = list(allowed_tools)
        self._workdir = Path(workdir)
        self._timeout = float(timeout_seconds)
        self._max_tool_calls = int(max_tool_calls)
        self._proc: subprocess.Popen | None = None
        self._req_r = self._req_w = self._res_r = self._res_w = -1
        self._cell_calls = 0
        self._cell_deadline = time.monotonic() + self._timeout
        atexit.register(self.close)

    # ------------------------------------------------------------------ API

    def run_cell(self, code: str) -> dict[str, Any]:
        """Run one cell; returns {status, output, stderr, error, tool_calls_made, kernel_reused}."""
        reused = self._proc is not None
        self._cell_calls = 0
        self._ensure_process()
        if self._proc is None:
            return {
                "status": "error", "output": "", "stderr": "",
                "error": "не удалось запустить кернел", "tool_calls_made": 0,
                "kernel_reused": False,
            }
        request = json.dumps({"id": 1, "code": code, "cwd": str(self._workdir)}, ensure_ascii=False)
        self._proc.stdin.write(request + "\n")
        self._proc.stdin.flush()

        deadline = time.monotonic() + self._timeout
        self._cell_deadline = deadline
        try:
            frame = self._wait_frame(deadline)
        except _CellTimeout:
            self.close()
            return {
                "status": "error", "output": "", "stderr": "",
                "error": f"ячейка не уложилась в {int(self._timeout)} с — кернел остановлен, состояние потеряно",
                "tool_calls_made": self._cell_calls, "kernel_reused": reused,
            }
        except _KernelDied:
            self.close()
            return {
                "status": "error", "output": "", "stderr": "",
                "error": "кернел завершился неожиданно — состояние потеряно",
                "tool_calls_made": self._cell_calls, "kernel_reused": reused,
            }
        frame["tool_calls_made"] = self._cell_calls
        frame["kernel_reused"] = reused
        frame["output"] = _cap_output(frame.get("output", ""))
        return frame

    def close(self) -> None:
        """Kill the interpreter and its children (state is gone — by design)."""
        proc, self._proc = self._proc, None
        if proc is not None:
            _kill_tree(proc)
        for fd in (self._req_w, self._res_r):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._req_r = self._req_w = self._res_r = self._res_w = -1

    # ------------------------------------------------------------ internals

    def _bump(self) -> bool:
        """Count one tool call; False when the per-cell budget is exhausted."""
        self._cell_calls += 1
        return self._cell_calls <= self._max_tool_calls

    def _ensure_process(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self.close()  # drop leftovers of a dead process
        req_r, req_w = os.pipe()
        res_r, res_w = os.pipe()
        env = scrubbed_env(self._allowed)
        env["REEVE_RPC_READ"] = str(req_r)
        env["REEVE_RPC_WRITE"] = str(res_w)
        self._proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _BOOTSTRAP],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=(req_r, res_w),
            cwd=str(self._workdir),
            start_new_session=True,
            text=True,
        )
        os.close(req_r)
        os.close(res_w)
        self._req_r, self._req_w = req_r, req_w
        self._res_r, self._res_w = res_r, res_w

    def _wait_frame(self, deadline: float) -> dict[str, Any]:
        """Select over stdout (frame) and the RPC pipe until the cell ends.

        Everything is select-guarded: no read can block past the deadline.
        """
        buffer = b""
        # DefaultSelector (epoll/kqueue) has no FD_SETSIZE ceiling: a plain
        # select() raises "filedescriptor out of range" in a long-lived
        # server once any fd reaches 1024 — silently discarding all output.
        selector = selectors.DefaultSelector()
        selector.register(self._proc.stdout, selectors.EVENT_READ)
        selector.register(self._res_r, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _CellTimeout()
                readable = _selected_fileobjs(selector.select(remaining))
                if self._proc.stdout in readable:
                    chunk = os.read(self._proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise _KernelDied()
                    buffer += chunk
                    if _FRAME_PREFIX in buffer:
                        _head, _, rest = buffer.partition(_FRAME_PREFIX)
                        line_end = rest.find(b"\n")
                        if line_end == -1:
                            continue
                        try:
                            length = int(rest[:line_end])
                        except ValueError:
                            raise _KernelDied() from None
                        if len(rest) - (line_end + 1) < length:
                            continue
                        payload = json.loads(rest[line_end + 1:line_end + 1 + length].decode("utf-8"))
                        return payload
                if self._res_r in readable:
                    self._serve_tools()
        finally:
            selector.close()

    def _serve_tools(self) -> None:
        """Serve one tool request from the script through the guarded callback."""
        data = b""
        selector = selectors.DefaultSelector()
        selector.register(self._res_r, selectors.EVENT_READ)
        try:
            while not data.endswith(b"\n"):
                remaining = self._cell_deadline - time.monotonic()
                if remaining <= 0:
                    raise _CellTimeout()
                if not _selected_fileobjs(selector.select(remaining)):
                    raise _CellTimeout()
                chunk = os.read(self._res_r, 65536)
                if not chunk:
                    return
                data += chunk
        finally:
            selector.close()
        try:
            request = json.loads(data.decode("utf-8"))
        except json.JSONDecodeError:
            return
        tool = str(request.get("tool", ""))
        args = request.get("args") if isinstance(request.get("args"), dict) else {}
        if not self._bump():
            self._reply({"ok": False, "error": f"лимит {self._max_tool_calls} вызовов инструментов на ячейку исчерпан"})
            return
        try:
            result = self._tool_call(tool, args)
            self._reply({"ok": True, "result": result})
        except Exception as exc:  # noqa: BLE001 — the script sees an error string
            self._reply({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _reply(self, payload: dict[str, Any]) -> None:
        os.write(self._req_w, json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n")


class _CellTimeout(Exception):
    pass


class _KernelDied(Exception):
    pass


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _cap_output(text: str, limit: int = STDOUT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.4)
    return (
        text[:head]
        + f"\n…(вывод обрезан: {len(text)} знаков, середина пропущена)…\n"
        + text[-(limit - head):]
    )
