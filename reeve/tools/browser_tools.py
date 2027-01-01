"""Browser tools: read, screenshot and manage tabs over CDP, behind the guard.

Four tools, confirmed by the owner like any action:
- `browser_read url` — navigate and return title + visible text
  (web_fetch for pages that need JavaScript);
- `browser_eval expr` — the escape hatch: one JS expression in the
  current tab, returnByValue;
- `browser_screenshot url?` — a PNG of the current tab into the
  working folder; the agent pairs it with vision_analyze to SEE the
  page (vision model from [vision]);
- `browser_tabs list/new/switch/close` — the multi-tab surface; the
  last tab refuses to close (the browser would die with it).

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


def screenshot_run(args: dict, workdir) -> str:
    url = str(args.get("url", "")).strip()
    if url:
        problem = _check_url(url)
        if problem:
            return f"Ошибка: {problem}"
    import hashlib as _hashlib
    from pathlib import Path as _Path

    try:
        png = _session().screenshot(url=url)
    except Exception as exc:  # noqa: BLE001 — handed to the model as text
        return f"Ошибка: скриншот не снят ({exc.__class__.__name__}: {exc})"
    shots_dir = _Path(workdir) / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    digest = _hashlib.sha256(png).hexdigest()[:12]
    shot = shots_dir / f"shot-{digest}.png"
    shot.write_bytes(png)
    return (
        f"Скриншот: {shot} ({len(png)} байт). Чтобы понять, что на странице, "
        "вызовите vision_analyze по этому пути (модель зрения из [vision])."
    )


def tabs_run(args: dict, workdir) -> str:
    del workdir
    action = str(args.get("action", "")).strip().lower()
    session = _session()
    try:
        if action == "list":
            tabs = session.list_tabs()
            if not tabs:
                return "Вкладок нет (браузер ещё не открывал страницы)."
            lines = [
                f"{'→' if tab['current'] == 'yes' else ' '} {tab['target_id'][:12]}… · {tab['title'] or '(без названия)'} · {tab['url'][:80]}"
                for tab in tabs
            ]
            return "Вкладки:\n" + "\n".join(lines)
        if action == "new":
            url = str(args.get("url", "")).strip() or "about:blank"
            if url != "about:blank":
                problem = _check_url(url)
                if problem:
                    return f"Ошибка: {problem}"
            info = session.new_tab(url)
            return f"Открыта вкладка {info['target_id'][:12]}… ({info['url']}) — теперь она текущая."
        if action == "switch":
            target_id = str(args.get("target_id", "")).strip()
            if not target_id:
                return "Ошибка: для switch нужен target_id — посмотрите список (action=list)."
            info = session.switch_tab(target_id)
            return f"Текущая вкладка: {info['target_id'][:12]}… · {info['title'] or info['url'][:60]}"
        if action == "close":
            target_id = str(args.get("target_id", "")).strip()
            if not target_id:
                return "Ошибка: для close нужен target_id — посмотрите список (action=list)."
            info = session.close_tab(target_id)
            return f"Вкладка закрыта: {info['target_id'][:12]}… · {info['title'] or info['url'][:60]}"
        return "Ошибка: action — list, new, switch или close."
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


def _screenshot_approval(args: dict, workdir) -> ApprovalNeed | None:
    url = str(args.get("url", "")).strip()
    where = f"страницы {url[:200]}" if url else "текущей вкладки"
    return ApprovalNeed(title="браузер: скриншот", description=f"снять кадр {where}")


def _tabs_approval(args: dict, workdir) -> ApprovalNeed | None:
    action = str(args.get("action", "")).strip().lower()
    if action == "list":
        return None  # metadata only: no navigation, no side effects
    detail = {
        "new": f"открыть вкладку {str(args.get('url', '') or 'about:blank')[:200]}",
        "switch": f"переключиться на вкладку {str(args.get('target_id', ''))[:40]}",
        "close": f"закрыть вкладку {str(args.get('target_id', ''))[:40]}",
    }.get(action, action)
    return ApprovalNeed(title="браузер: вкладки", description=detail)


def build_browser_tools() -> tuple[Tool, ...]:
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
    screenshot = Tool(
        name="browser_screenshot",
        description=(
            "Снять PNG-кадр страницы в настоящем браузере: файл падает в "
            "рабочую папку (screenshots/). Чтобы ПОНЯТЬ содержимое кадра, "
            "вызовите vision_analyze по пути из результата. Без url — "
            "кадр текущей вкладки."
        ),
        parameters=json_object_schema(
            {"url": {"type": "string", "description": "http(s)-адрес страницы (пусто — снять текущую вкладку)"}},
            [],
        ),
        approval=_screenshot_approval,
        run=screenshot_run,
    )
    tabs = Tool(
        name="browser_tabs",
        description=(
            "Вкладки браузера: list — список (бесплатно), new — открыть "
            "(url), switch — сделать вкладку текущей (target_id), close — "
            "закрыть (target_id; последнюю закрыть нельзя — умрёт браузер)."
        ),
        parameters=json_object_schema(
            {
                "action": {"type": "string", "description": "list | new | switch | close"},
                "url": {"type": "string", "description": "Для new: адрес страницы"},
                "target_id": {"type": "string", "description": "Для switch/close: id из списка"},
            },
            ["action"],
        ),
        approval=_tabs_approval,
        run=tabs_run,
    )
    return reader, evaluator, screenshot, tabs


def shutdown_browser() -> None:
    """Reap the browser process (atexit)."""
    _close_session()
