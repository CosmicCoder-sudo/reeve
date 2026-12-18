"""Tool registry: JSON schemas, lookup by name, guarded execution.

A tool is a name, a description and a JSON parameter schema for the
provider, plus two functions: `approval` (does the owner need to confirm)
and `run` (the action itself, returns text for the model).
"""

from __future__ import annotations

import json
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


def json_object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


def safe_json_arguments(raw: str) -> tuple[dict[str, Any], bool]:
    """Parse an arguments string; on JSON failure return a flag instead of raising."""
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}, False
    return (parsed, True) if isinstance(parsed, dict) else ({}, False)
