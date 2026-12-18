"""Reeve tools: the registry and the built-in M1 set."""

from reeve.tools.files import list_files, read_file, search_files, write_file
from reeve.tools.registry import Tool, ToolRegistry
from reeve.tools.web import web_search

BUILTIN_TOOLS: tuple[Tool, ...] = (read_file, list_files, search_files, write_file, web_search)


def build_registry(enabled: list[str] | None = None) -> ToolRegistry:
    """Registry with the built-in tools (enabled filters the schemas for the model)."""
    registry = ToolRegistry()
    for tool in BUILTIN_TOOLS:
        registry.register(tool)
    return registry


__all__ = ["BUILTIN_TOOLS", "Tool", "ToolRegistry", "build_registry"]
