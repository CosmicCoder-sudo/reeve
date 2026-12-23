"""Tool-search bridge: rare tools stay out of the prompt until searched.

When the effective toolset is wide (external MCP servers, cold utilities),
sending every schema on every request bloats the prompt and slows small
models. The bridge hides the deferrable tools and exposes one `tool_search`
tool instead: a keyword search that returns matches WITH their full JSON
schemas and unlocks them for the remaining iterations of the turn —
unlocked names are appended to the live enabled list, and the loop re-wires
its request tool array each iteration. Because the model sees the real
schema before calling, no blind-call validation is needed, and the guard
sees the underlying tool directly (there is no wrapper call to unwrap).

The catalog is stateless — rebuilt from the live registry on every search;
a session-keyed one would drift and silently drop tools.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from reeve.tools.registry import Tool, ToolRegistry, json_object_schema

BRIDGE_TOOL_NAME = "tool_search"
# Core surface: interactive work happens through these — they never defer
# even when named in `[tools] defer` (a defer entry for an unknown or core
# name is simply ignored).
CORE_TOOLS = frozenset(
    {
        "read_file", "list_files", "search_files", "write_file", "edit_file",
        "undo_edit", "web_search", "run_command", "execute_code",
        "memory_write", "ask_owner", "delegate_task", "load_skill",
        "schedule_job", "kanban_create", "kanban_complete", "kanban_block",
        "kanban_heartbeat", "start_process", "kill_process", BRIDGE_TOOL_NAME,
    }
)
MAX_QUERIES_PER_CALL = 7
DEFAULT_LIMIT = 5
MAX_LIMIT = 10
MAX_DESCRIPTION_CHARS = 200
# Anti-loop ledger: repeated searches that unlock nothing are steered back
# to the tools already found — a cheap model can otherwise rephrase forever.
EMPTY_NOTICE_AT = 3
EMPTY_REFUSE_AT = 6
_TOKEN_SPLIT = re.compile(r"[^0-9a-zа-яё_]+", re.IGNORECASE)
_STOPWORDS = frozenset(
    "a an the and or of for to in on with by from as is are be this that "
    "и в во на с со по для как что или же не ни у о об от до за из при "
    "нужно нужно надо сделай найди вызови инструмент инструменты".split()
)


def classify_tools(
    registry: ToolRegistry,
    enabled: list[str],
    defer_cfg: list[str],
) -> tuple[list[str], list[str]]:
    """Split the enabled list into (visible, deferred), order preserved."""
    defer_wanted = {name.strip() for name in defer_cfg if name.strip()}
    visible: list[str] = []
    deferred: list[str] = []
    for name in enabled:
        if name in CORE_TOOLS or name not in defer_wanted and not name.startswith("mcp_"):
            visible.append(name)
        else:
            deferred.append(name)
    return visible, deferred


def should_activate(mode: str, deferred: list[str]) -> bool:
    """'off' never activates; 'auto' and 'on' activate when anything defers."""
    if mode == "off":
        return False
    return bool(deferred)


def _tokens(text: str) -> set[str]:
    return {
        token.lower()
        for token in _TOKEN_SPLIT.split(text)
        if token and token.lower() not in _STOPWORDS
    }


def _score(query: str, tool: Tool) -> float:
    """Keyword coverage 0..1: share of query terms found in the tool text."""
    terms = {t for t in _tokens(query)}
    if not terms:
        return 0.0
    text = " ".join([tool.name, tool.description, *tool.parameters.get("properties", {}).keys()]).lower()
    matched = sum(1 for term in terms if term in text)
    return matched / len(terms)


def build_tool_search_tool(
    registry: ToolRegistry,
    enabled_list: list[str],
    deferred_names: list[str],
) -> Tool:
    """The bridge tool bound to one loop's live enabled list.

    `enabled_list` must be the SAME list object the loop passes to
    `wire_schemas` — a search mutates it, the next iteration's request
    carries the unlocked schemas. Names append at the end so the request
    prefix (and its provider prompt cache) stays byte-stable.
    """

    def run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        queries_raw = args.get("queries")
        if not isinstance(queries_raw, list) or not queries_raw:
            return "Ошибка: queries — непустой список поисковых запросов."
        queries = [str(item).strip() for item in queries_raw[:MAX_QUERIES_PER_CALL] if str(item).strip()]
        if not queries:
            return "Ошибка: queries — непустой список поисковых запросов."
        limit_raw = args.get("limit", DEFAULT_LIMIT)
        try:
            limit = max(1, min(int(limit_raw), MAX_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT

        deferred = [registry.get(name) for name in deferred_names]
        tools = [tool for tool in deferred if tool is not None]
        unlocked_now: list[str] = []
        results: list[dict[str, Any]] = []
        for query in queries:
            hits = sorted(
                ((score, tool) for tool in tools if (score := _score(query, tool)) > 0.0),
                key=lambda pair: (-pair[0], len(pair[1].name), pair[1].name),
            )[:limit]
            matches = []
            for _score_value, tool in hits:
                is_new = tool.name not in enabled_list
                if is_new:
                    enabled_list.append(tool.name)  # unlock for the next iteration
                    unlocked_now.append(tool.name)
                matches.append(
                    {
                        "name": tool.name,
                        "description": tool.description[:MAX_DESCRIPTION_CHARS],
                        "required": tool.parameters.get("required", []),
                        "parameters": tool.parameters,
                    }
                )
            results.append({"query": query, "matches": matches})

        payload: dict[str, Any] = {"results": results}
        if unlocked_now:
            payload["note"] = (
                "Инструменты разблокированы и доступны для вызова по имени в следующих шагах."
            )
            ledger[0] = 0
        else:
            ledger[0] += 1
            if ledger[0] >= EMPTY_REFUSE_AT:
                return (
                    "Ошибка: несколько поисков подряд не дали новых инструментов. "
                    "Не переформулируйте запрос — используйте уже найденные инструменты "
                    "или работайте без них."
                )
            if ledger[0] >= EMPTY_NOTICE_AT:
                payload["note"] = (
                    "Новых инструментов не найдено — не переформулируйте запрос, "
                    "используйте найденное."
                )
        return json.dumps(payload, ensure_ascii=False)

    ledger = [0]  # consecutive searches without a new unlock
    return Tool(
        name=BRIDGE_TOOL_NAME,
        description=(
            "Поиск среди отложенных инструментов (внешние MCP-серверы и редкие "
            "утилиты), которых нет в списке доступных. queries — список запросов "
            "по смыслу («git log», «отправить письмо», имя сервера). Возвращает "
            "имена, описания и полные схемы; найденные инструменты сразу "
            "разблокируются — их можно вызывать в следующих шагах."
        ),
        parameters=json_object_schema(
            {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Поисковые запросы: по одному на нужную способность (до 7)",
                },
                "limit": {"type": "integer", "description": "Максимум совпадений на запрос (по умолчанию 5)"},
            },
            ["queries"],
        ),
        approval=None,  # a search is read-only; the unlocked tool's own approval still applies
        run=run,
    )


def apply_tool_search(
    registry: ToolRegistry,
    enabled: list[str],
    tools_cfg: Any,
) -> list[str]:
    """Assemble-time entry: hide deferrable tools behind the bridge.

    Returns the (possibly new) enabled list — visible tools + the bridge;
    deferred names are searchable and unlockable at run time. With the
    bridge off (`[tools] tool_search = "off"`) or nothing to defer, the
    list passes through unchanged.
    """
    visible, deferred = classify_tools(registry, enabled, list(getattr(tools_cfg, "defer", [])))
    if not should_activate(getattr(tools_cfg, "tool_search", "auto"), deferred):
        return enabled
    # The bridge must capture the SAME list object the loop will hold —
    # an unlock mutates it, the next iteration's request carries the schemas.
    new_enabled = visible + [BRIDGE_TOOL_NAME]
    registry.register(build_tool_search_tool(registry, new_enabled, deferred))
    return new_enabled
