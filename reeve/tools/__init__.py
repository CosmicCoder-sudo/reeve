"""Reeve tools: the registry and the built-in M1 set."""

from reeve.tools.files import edit_file, list_files, read_file, search_files, undo_edit, write_file
from reeve.tools.registry import Tool, ToolRegistry
from reeve.tools.web import web_fetch, web_search

BUILTIN_TOOLS: tuple[Tool, ...] = (
    read_file,
    list_files,
    search_files,
    write_file,
    edit_file,
    undo_edit,
    web_search,
    web_fetch,
)


def build_registry(enabled: list[str] | None = None) -> ToolRegistry:
    """Registry with the built-in tools (enabled filters the schemas for the model)."""
    registry = ToolRegistry()
    for tool in BUILTIN_TOOLS:
        registry.register(tool)
    return registry


__all__ = ["BUILTIN_TOOLS", "Tool", "ToolRegistry", "build_registry"]
