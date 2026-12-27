"""Tool registry: JSON schemas, lookup by name, guarded execution.

A tool is a name, a description and a JSON parameter schema for the
provider, plus two functions: `approval` (does the owner need to confirm)
and `run` (the action itself, returns text for the model).

Arguments are read against the schema before anything else happens
(`prepare`/`coerce`): a value the model sent in the wrong JSON type is
converted when there is exactly one honest reading (`"30"` for an
integer, `"false"` for a boolean, a JSON-encoded string for a list), and
a key the tool does not know — or a value with no reading at all — comes
back as an error naming it. The guard and the tool then see the very
arguments that will run.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalNeed

# What a tool can do:
ApprovalFn = Callable[[dict[str, Any], Path], "ApprovalNeed | None"]
RunFn = Callable[[dict[str, Any], Path], str]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    approval: ApprovalFn
    run: RunFn
    # A closed schema (every built-in tool) lists all the arguments the
    # tool reads, so a key outside it is a mistake worth naming before
    # anything runs. Pass-through schemas of external servers may be
    # incomplete and stay open.
    closed_schema: bool = True


@dataclass
class ToolRegistry:
    _tools: dict[str, Tool] = field(default_factory=dict)

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Инструмент уже зарегистрирован: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def wire_schemas(self, enabled: list[str] | None = None) -> list[dict[str, Any]]:
        """Schemas for the tools field of a chat.completions request."""
        chosen = [self._tools[name] for name in enabled if name in self._tools] if enabled else list(self._tools.values())
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in chosen
        ]

    def execute(self, name: str, arguments: dict[str, Any], workdir: Path) -> str:
        """Run a tool and return its result as text for the model.

        Any error becomes text (the turn does not crash) — the model can
        adjust the call or explain to the owner what went wrong.
        """
        tool = self._tools.get(name)
        if tool is None:
            known = ", ".join(self.names()) or "нет"
            return f"Ошибка: неизвестный инструмент «{name}». Доступны: {known}."
        if not isinstance(arguments, dict):
            return f"Ошибка: аргументы инструмента «{name}» должны быть объектом JSON."
        arguments, problem = self.coerce(name, arguments)
        if problem is not None:
            return problem
        missing = [
            key
            for key in tool.parameters.get("required", [])
            if key not in arguments or arguments[key] in (None, "")
        ]
        if missing:
            return f"Ошибка: не заданы обязательные аргументы «{name}»: {', '.join(missing)}."
        try:
            return tool.run(arguments, workdir)
        except Exception as exc:  # noqa: BLE001 — the error is handed to the model as text
            return f"Ошибка исполнения «{name}»: {exc}"

    def prepare(self, name: str, arguments: Any) -> tuple[dict[str, Any] | None, str | None]:
        """Arguments as the tool will read them, or the error naming what is wrong.

        Runs before hooks and the guard: an unknown key or an unreadable
        value never reaches the owner's confirmation dialog. Returns
        `(arguments, None)` or `(None, error_text)`.
        """
        tool = self._tools.get(name)
        if tool is None:
            known = ", ".join(self.names()) or "нет"
            return None, f"Ошибка: неизвестный инструмент «{name}». Доступны: {known}."
        if not isinstance(arguments, dict):
            return None, f"Ошибка: аргументы инструмента «{name}» должны быть объектом JSON."
        properties = tool.parameters.get("properties")
        if tool.closed_schema and isinstance(properties, dict):
            unknown = [key for key in arguments if key not in properties]
            if unknown:
                listed = ", ".join(f"«{key}»" for key in unknown)
                known = ", ".join(properties) or "инструмент не принимает аргументов"
                noun = "аргумента" if len(unknown) == 1 else "аргументов"
                return None, (
                    f"Ошибка: у инструмента «{name}» нет {noun} {listed}. "
                    f"Доступные аргументы: {known}."
                )
        return coerce_arguments(name, tool.parameters, arguments)

    def coerce(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Types only (a hook may reshape the keys freely); the same contract otherwise."""
        tool = self._tools.get(name)
        if tool is None:
            return arguments, None
        return coerce_arguments(name, tool.parameters, arguments)


# Reading rules per declared type. Nothing here guesses beyond the one
# evident meaning of a value: a list stays a list, a broken JSON string is
# not "repaired", a boolean is never built from truthiness.
_DIGITS_RE = re.compile(r"[+-]?\d+")
_TRUE_WORDS = frozenset({"true", "1", "yes", "on", "да"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off", "нет"})
# declared type → «должен быть …»; JSON kind → «получен/получена …»
_DECLARED = {
    "string": "строкой",
    "integer": "целым числом",
    "number": "числом",
    "boolean": "логическим значением (true/false)",
    "array": "списком",
    "object": "объектом",
}
_RECEIVE_VERB = {"строка": "получена", "список": "получен", "объект": "получен"}


def _declared_type(parameters: dict[str, Any], key: str) -> str | None:
    properties = parameters.get("properties")
    if not isinstance(properties, dict):
        return None
    schema = properties.get(key)
    if not isinstance(schema, dict):
        return None
    declared = schema.get("type")
    return declared if isinstance(declared, str) else None


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "логическое значение"
    if isinstance(value, int):
        return "целое число"
    if isinstance(value, float):
        return "число"
    if isinstance(value, str):
        return "строка"
    if isinstance(value, list):
        return "список"
    if isinstance(value, dict):
        return "объект"
    return type(value).__name__


def _problem(name: str, key: str, declared: str, value: Any) -> str:
    kind = _kind(value)
    shown = ""
    if isinstance(value, str):
        shown = f" «{value[:60]}{'…' if len(value) > 60 else ''}»"
    return (
        f"Ошибка: аргумент «{key}» инструмента «{name}» должен быть "
        f"{_DECLARED.get(declared, declared)}; {_RECEIVE_VERB.get(kind, 'получено')} {kind}{shown}."
    )


def coerce_value(value: Any, declared: str) -> tuple[Any, bool]:
    """One value read as its declared type.

    `(value, True)` — it fits, as is or in its one evident reading;
    `(value, False)` — it does not. `None` and blank strings pass through
    untouched: the required check is what words them.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return value, True
    if declared == "string":
        if isinstance(value, str):
            return value, True
        if isinstance(value, bool):
            return ("true" if value else "false"), True
        if isinstance(value, (int, float)):
            return json.dumps(value), True
    elif declared in ("integer", "number"):
        if isinstance(value, bool):
            return value, False
        if isinstance(value, (int, float)):
            if declared == "integer" and isinstance(value, float):
                return (int(value), True) if value.is_integer() else (value, False)
            return value, True
        if isinstance(value, str):
            text = value.strip()
            try:
                if _DIGITS_RE.fullmatch(text):
                    return int(text), True
                number = float(text)
            except ValueError:
                return value, False
            if not math.isfinite(number):
                return value, False
            if declared == "integer":
                return (int(number), True) if number.is_integer() else (value, False)
            return number, True
    elif declared == "boolean":
        if isinstance(value, bool):
            return value, True
        if isinstance(value, int) and value in (0, 1):
            return bool(value), True
        if isinstance(value, str):
            word = value.strip().lower()
            if word in _TRUE_WORDS:
                return True, True
            if word in _FALSE_WORDS:
                return False, True
    elif declared == "array":
        if isinstance(value, list):
            return value, True
        if isinstance(value, str):
            text = value.strip()
            if not text.startswith("["):
                return [value], True  # one item sent as a bare string
            try:
                parsed = json.loads(text)
            except ValueError:
                return value, False
            if isinstance(parsed, list):
                return parsed, True
    elif declared == "object":
        if isinstance(value, dict):
            return value, True
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return value, False
            if isinstance(parsed, dict):
                return parsed, True
    return value, False


def coerce_arguments(
    tool_name: str, parameters: dict[str, Any], arguments: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """A new dict with every declared argument read as its type — or `(arguments, error)`."""
    result: dict[str, Any] = {}
    for key, value in arguments.items():
        declared = _declared_type(parameters, key)
        if declared not in _DECLARED:
            result[key] = value
            continue
        read, ok = coerce_value(value, declared)
        if not ok:
            return arguments, _problem(tool_name, key, declared, value)
        result[key] = read
    return result, None


# Declared action classes: the guard is mode+need based, but the classification
# travels with every tool event (audit, reports) — the same idea as the
# reference cores' tool registries. Unknown tools default to side_effect.
READ_ONLY_TOOLS = {
    "read_file", "list_files", "search_files", "web_search", "web_fetch",
    "memory_read", "session_search", "session_read", "todo_read",
    "load_skill", "ask_owner", "kanban_list", "kanban_show", "kanban_heartbeat",
    "poll_output", "notify_subscribe", "notify_list", "tool_search",
}
DESTRUCTIVE_TOOLS = {
    "write_file", "edit_file", "undo_edit", "run_command", "execute_code",
    "memory_write",
}


def action_class(tool_name: str) -> str:
    if tool_name in READ_ONLY_TOOLS:
        return "read_only"
    if tool_name in DESTRUCTIVE_TOOLS:
        return "destructive"
    return "side_effect"


def json_object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}
