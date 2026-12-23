"""Browser tools: read JS-rendered pages over CDP, behind the guard.

Two tools, both confirmed by the owner like any action:
- `browser_read url` — navigate and return title + visible text
  (web_fetch for pages that need JavaScript);
- `browser_eval expr` — the escape hatch: one JS expression in the
  current tab, returnByValue.

The browser session is lazy: the first call launches headless Chrome
(the system binary) with an ephemeral profile, reaped on process exit.
The owner's real profile is never touched. URLs pointing at private/
loopback addresses are refused — the agent has no business crawling
the owner's own network (SSRF floor, reference-style).
"""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from urllib.parse import urlsplit

from reeve.approval import ApprovalNeed
from reeve.tools.registry import Tool, json_object_schema

session_box: dict = {"session": None, "executable": ""}  # reaped at exit

import atexit as _atexit

_atexit.register(lambda: _close_session())


def _private_host(url: str) -> str | None:
    host = urlsplit(url).hostname or ""
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None  # a name — DNS is the resolver's business; the floors below hold for literals
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return host
    return None


def _check_url(url: str) -> str | None:
    """The SSRF floor: metadata/loopback/private literals are refused."""
    split = urlsplit(url)
    if split.scheme not in ("http", "https"):
        return f"Схема «{split.scheme or '(пусто)'}» не годится — только http/https."
    private = _private_host(url)
    if private:
        return (
            f"Адрес {private} — частная/замыкающая сеть: браузер агента туда не ходит "
            "(это пол против SSRF, он не отключается)."
        )
    return None


def _session():
    if session_box.get("session") is None:
        from reeve.browser import BrowserSession

        session_box["session"] = BrowserSession(
            headless=True, executable=session_box.get("executable", "")
        )
    return session_box["session"]


def _close_session() -> None:
    session = session_box.get("session")
    if session is not None:
        session.close()
        session_box["session"] = None


def read_run(args: dict, workdir) -> str:
    del workdir
    url = str(args.get("url", "")).strip()
    problem = _check_url(url)
    if problem:
        return f"Ошибка: {problem}"
    try:
        page = _session().read_page(url)
    except Exception as exc:  # noqa: BLE001 — the error is handed to the model as text
        return f"Ошибка: страница не прочитана ({exc.__class__.__name__}: {exc})"
    title = page.get("title", "")
    body = (page.get("text") or "").strip()
    if not body:
        return f"Страница «{title or url}» открыта, но видимого текста нет (JS пуст или контент в iframe)."
    return f"«{title or url}»\n\n{body[:8000]}"


def eval_run(args: dict, workdir) -> str:
    del workdir
    expression = str(args.get("expression", "")).strip()
    if not expression:
        return "Ошибка: пустое выражение."
    try:
        return _session().eval_js(expression) or "(undefined)"
    except Exception as exc:  # noqa: BLE001 — handed to the model as text
        return f"Ошибка: {exc}"


def _read_approval(args: dict, workdir) -> ApprovalNeed | None:
    url = str(args.get("url", "")).strip()
    return ApprovalNeed(title="браузер: переход", description=f"открыть страницу {url[:200]}")


def _eval_approval(args: dict, workdir) -> ApprovalNeed | None:
    expression = str(args.get("expression", "")).strip()
    return ApprovalNeed(
        title="браузер: JS в текущей вкладке",
        description=f"выполнить: {expression[:300]}",
    )


def build_browser_tools() -> tuple[Tool, Tool]:
    reader = Tool(
        name="browser_read",
        description=(
            "Открыть страницу в настоящем браузере (headless Chrome) и вернуть "
            "заголовок и видимый текст — работает и там, где web_fetch бессилен "
            "(страницы на JavaScript). URL обязан быть публичным http(s)."
        ),
        parameters=json_object_schema(
            {"url": {"type": "string", "description": "Полный http(s)-адрес страницы"}},
            ["url"],
        ),
        approval=_read_approval,
        run=read_run,
    )
    evaluator = Tool(
        name="browser_eval",
        description=(
            "Выполнить одно JS-выражение в текущей вкладке браузера "
            "(document.* доступны; значение вернётся как есть). Крайняя мера "
            "после browser_read: клики/формы лучше не эмулировать, а сообщить "
            "владельцу."
        ),
        parameters=json_object_schema(
            {"expression": {"type": "string", "description": "JS-выражение"}},
            ["expression"],
        ),
        approval=_eval_approval,
        run=eval_run,
    )
    return reader, evaluator


def shutdown_browser() -> None:
    """Reap the browser process (atexit)."""
    _close_session()
