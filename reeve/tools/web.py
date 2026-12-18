"""Веб-поиск — заглушка этапа M1: честно отвечает, что не реализовано."""

from __future__ import annotations

from typing import Any

from reeve.tools.registry import Tool, json_object_schema


def _web_search_run(args: dict[str, Any], workdir) -> str:
    query = str(args.get("query", ""))
    return (
        "Веб-поиск не реализован в этой версии Reeve (этап M1). "
        "Не выдумывайте результаты поиска. Если без интернета не обойтись, "
        f"скажите об этом в ответе и предложите владельцу поискать «{query}» самому."
    )


web_search = Tool(
    name="web_search",
    description="Поиск в интернете. В этой версии не подключён и честно отвечает об этом.",
    parameters=json_object_schema(
        {
            "query": {"type": "string", "description": "Поисковый запрос"},
            "max_results": {"type": "integer", "description": "Сколько результатов нужно"},
        },
        ["query"],
    ),
    approval=lambda args, workdir: None,  # веб-поиск свободен по таблице классов
    run=_web_search_run,
)
