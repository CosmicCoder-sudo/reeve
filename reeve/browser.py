"""The browser: JS-rendered pages over CDP, no Playwright.

The reference's own browser stack is CDP over a raw websocket —
Playwright buys nothing that a few hundred lines don't. The session:

- `[browser] enabled = true` + an executable (system Chrome is fine);
  the first call launches it headless with `--remote-debugging-port=0`
  and reads `DevToolsActivePort` from the ephemeral user-data-dir (no
  port race), which yields the browser-level websocket endpoint.
- `browser_read url`: navigate a tab and return `document.title` +
  `document.body.innerText` — web_fetch, but with JS executed.
- `browser_eval expr`: the escape hatch — one JS expression,
  returnByValue. Both pass the same guard as any tool.
- Lifecycle: the browser process outlives calls and is reaped on exit
  (atexit); the tab is the agent's own (created via Target.createTarget).

Interaction (clicks, typing) is intentionally deferred — reading
JS-rendered text is the load-bearing part for a personal agent.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from reeve.ws import WsClient, WsError


class BrowserError(Exception):
    """The browser is unavailable or a CDP call failed."""


EXECUTABLE_CANDIDATES = ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "chrome")
_LAUNCH_WAIT_SECONDS = 15.0


def resolve_executable(configured: str = "") -> str:
    """The browser binary: the configured path, else a system Chrome."""
    if configured:
        found = shutil.which(configured)
        if not found:
            raise BrowserError(f"Заданный браузер не найден: {configured}")
        return found
    for candidate in EXECUTABLE_CANDIDATES:
        found = shutil.which(candidate)
        if found:
            return found
    raise BrowserError(
        "Браузер не найден: установите chromium/google-chrome или задайте "
        "[browser] executable_path в config.toml."
    )


def _read_devtools_port(user_data_dir: Path, deadline: float) -> int:
    """Chromium picks its own port and writes DevToolsActivePort — no
    race by construction; we just wait for the file."""
    marker = user_data_dir / "DevToolsActivePort"
    while time.time() < deadline:
        try:
            first, second = marker.read_text(encoding="utf-8").splitlines()[:2]
            return int(first.strip())
        except (OSError, ValueError):
            time.sleep(0.2)
    raise BrowserError(
        "Chromium не записал DevToolsActivePort за отведённое время — "
        "проверьте, что бинарник запускается."
    )


class BrowserSession:
    """One headless Chrome + one tab; lazy launch, reaped on exit."""

    def __init__(self, *, executable: str = "", headless: bool = True) -> None:
        self._executable_configured = executable
        self._headless = headless
        self._ws: WsClient | None = None
        self._proc = None
        self._user_data_dir: Path | None = None
        self._tab_id: str | None = None
        self._session_id: str | None = None
        self._msg_id = 0

    # ------------------------------------------------------------ lifecycle

    def _launch(self) -> None:
        import subprocess

        executable = resolve_executable(self._executable_configured)
        self._user_data_dir = Path(tempfile.mkdtemp(prefix="reeve-browser-"))
        argv = [
            executable,
            "--remote-debugging-port=0",
            f"--user-data-dir={self._user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-features=Translate",
        ]
        if self._headless:
            argv.append("--headless=new")
        argv.append("about:blank")
        try:
            self._proc = subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            raise BrowserError(f"Браузер не запустился: {exc.__class__.__name__}") from exc
        deadline = time.time() + _LAUNCH_WAIT_SECONDS
        port = _read_devtools_port(self._user_data_dir, deadline)
        ws_path = ""
        try:
            ws_path = (self._user_data_dir / "DevToolsActivePort").read_text(
                encoding="utf-8"
            ).splitlines()[1]
        except (OSError, IndexError):
            pass  # some builds omit the path line: the bare endpoint works
        browser_ws = f"ws://127.0.0.1:{port}{ws_path}"
        host, port_s, _path = ws_url_parts(browser_ws)
        self._ws = WsClient(host, port_s, ws_path or "/", timeout=30.0)

    def _ensure(self) -> WsClient:
        if self._ws is None:
            self._launch()
        if self._ws is None:  # pragma: no cover — _launch raises instead
            raise BrowserError("браузер не подключён")
        return self._ws

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except OSError:
                pass
            self._ws = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=10)
            except Exception:  # noqa: BLE001 — reaping is best-effort
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
        if self._user_data_dir is not None:
            shutil.rmtree(self._user_data_dir, ignore_errors=True)
            self._user_data_dir = None

    # ------------------------------------------------------------ CDP calls

    def _cdp(self, method: str, params: dict[str, Any] | None = None, *,
             timeout: float = 30.0, session_id: str | None = None) -> Any:
        ws = self._ensure()
        self._msg_id += 1
        request_id = self._msg_id
        message: dict[str, Any] = {"id": request_id, "method": method, "params": params or {}}
        if session_id:
            # Flatten mode: the page session routes the method — a sibling
            # of the id/method, never a params entry.
            message["sessionId"] = session_id
        ws.send_text(json.dumps(message))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserError(f"CDP {method} не ответил за {int(timeout)} с.")
            ws._sock.settimeout(max(remaining, 0.1))
            line = ws.recv_text()
            message = json.loads(line)
            if message.get("id") != request_id:
                continue  # an event — not ours
            if "error" in message:
                raise BrowserError(f"CDP {method}: {str(message['error'].get('message', ''))[:200]}")
            return message.get("result", {})

    def _ensure_tab(self) -> str:
        if self._session_id is not None:
            return self._session_id
        target = self._cdp("Target.createTarget", {"url": "about:blank"})
        self._tab_id = target["targetId"]
        attached = self._cdp(
            "Target.attachToTarget", {"targetId": self._tab_id, "flatten": True}
        )
        self._session_id = attached["sessionId"]
        return self._session_id

    def _page_call(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> Any:
        session_id = self._ensure_tab()
        return self._cdp(method, params, timeout=timeout, session_id=session_id)

    # ------------------------------------------------------------ actions

    def read_page(self, url: str) -> dict[str, str]:
        """Navigate and return title + visible text (JS executed)."""
        if not url.strip():
            raise BrowserError("пустой url.")
        self._page_call("Page.navigate", {"url": url})
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            ready = self._evaluate("document.readyState === 'complete'")
            if ready:
                break
            time.sleep(0.3)
        text = self._evaluate(
            "JSON.stringify({title: document.title, body: (document.body ? document.body.innerText : '')})"
        )
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = {"title": "", "body": ""}
        return {"url": url, "title": str(parsed.get("title", "")), "text": str(parsed.get("body", ""))[:50_000]}

    def eval_js(self, expression: str) -> str:
        """One JS expression, returnByValue; `return` snippets unwrapped."""
        expression = expression.strip()
        return self._evaluate(expression)

    def _evaluate(self, expression: str) -> str:
        expression = expression.strip()
        if expression.startswith("return "):
            expression = "(async () => { " + expression + " })()"
        result = self._page_call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        value = result.get("result", {})
        if value.get("subtype") == "error":
            raise BrowserError(str(value.get("description", "ошибка выполнения JS"))[:300])
        payload = value.get("value")
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


def ws_url_parts(browser_ws: str) -> tuple[str, int, str]:
    split = urlsplit(browser_ws)
    return split.hostname or "127.0.0.1", split.port or 9222, split.path or "/"
