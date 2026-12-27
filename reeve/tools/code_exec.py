"""The `execute_code` tool: the model writes Python that calls tools itself.

Programmatic tool calling — a chain of N tool calls collapses into one
model call. The hard rule for Reeve: **every tool call made by the
script goes through the same registry and the same approval gate** as a
plain call — the script gets no power the model would not have. The
`execute_code` call itself is guard-gated every time (the run_command
class: confirmation in a dialog, refusal in unattended modes), the tool
is registered only with `[tools] code_execution = true`, and
`delegate_task` children never see it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalNeed
from reeve.core.kernel import DEFAULT_ALLOWED_TOOLS, DEFAULT_MAX_TOOL_CALLS, DEFAULT_TIMEOUT_SECONDS, ToolKernel
from reeve.tools.registry import Tool, ToolRegistry, json_object_schema

_KERNEL_TOOLS = list(DEFAULT_ALLOWED_TOOLS)


def build_execute_code_tool(
    *,
    registry: ToolRegistry,
    gate: Any,
    storage: Any,
    workdir: Path,
    kernel_box: dict,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
) -> Tool:
    """A tool bound to one loop's registry, gate and persistent kernel box.

    `kernel_box` is a shared mutable dict: {"kernel": ToolKernel | None,
    "session": str | None}; the loop updates "session" per turn and kills
    the kernel on close.
    """

    def guarded_tool_call(name: str, args: dict[str, Any]) -> str:
        """The script's tool calls: the same guard path as the model's own."""
        tool = registry.get(name)
        if tool is None:
            return f"Ошибка: неизвестный инструмент «{name}»."
        # Same reading of the arguments as the model's own calls get: the
        # guard judges what will really run.
        args, problem = registry.prepare(name, args)
        if problem is not None:
            return problem
        need = tool.approval(args, workdir)
        verdict = gate.check(need)
        if not verdict.allowed:
            return f"ЗАПРЕЩЕНО стражем: {verdict.explanation or 'действие отклонено'}"
        result = registry.execute(name, args, workdir)
        session_id = kernel_box.get("session")
        if session_id:
            try:
                from reeve.storage import ToolEventRecord

                storage.add_tool_event(
                    session_id,
                    ToolEventRecord(
                        tool_name=f"{name} (execute_code)",
                        arguments=args,
                        result=result[:2000],
                        status="error" if result.startswith("Ошибка") else "executed",
                    ),
                )
            except Exception:  # noqa: BLE001 — audit must not break the script
                pass
        return result

    def run(args: dict[str, Any], tool_workdir: Path) -> str:
        code = str(args.get("code", "")).strip()
        if not code:
            return "Ошибка: пустой код — напишите Python, который решает задачу."
        kernel: ToolKernel = kernel_box.get("kernel") or ToolKernel(
            tool_call=guarded_tool_call,
            allowed_tools=_KERNEL_TOOLS,
            workdir=tool_workdir,
            timeout_seconds=timeout_seconds,
            max_tool_calls=max_tool_calls,
        )
        kernel_box["kernel"] = kernel
        cell = kernel.run_cell(code)
        lines = [f"[{cell.get('status', 'error')}]"]
        if cell.get("kernel_reused"):
            lines.append("Кернел: состояние предыдущих ячеек сохранено.")
        else:
            lines.append("Кернел: свежий (предыдущее состояние недоступно).")
        output = (cell.get("output") or "").strip()
        if output:
            lines.append("stdout:")
            lines.append(output)
        stderr = (cell.get("stderr") or "").strip()
        if stderr:
            lines.append("--- stderr ---")
            lines.append(stderr[:2000])
        if cell.get("error"):
            lines.append("--- ошибка ---")
            lines.append(str(cell["error"]))
        lines.append(f"Вызовов инструментов из кода: {cell.get('tool_calls_made', 0)}.")
        if not output and not cell.get("error"):
            lines.append("Печать результата через print() — без вывода модель его не видит.")
        return "\n".join(lines)

    def approval(args: dict[str, Any], tool_workdir: Path) -> ApprovalNeed | None:
        del tool_workdir
        code = str(args.get("code", "")).strip()
        return ApprovalNeed(
            title="запуск Python-кода (execute_code)",
            description=f"исполнить код ({len(code)} знаков), вызовы инструментов — через стража",
        )

    return Tool(
        name="execute_code",
        description=(
            "Исполнить Python-код в персистентном кернеле: переменные и импорты "
            "сохраняются между вызовами. Доступные инструменты импортируются как "
            f"модуль reeve_tools ({', '.join(_KERNEL_TOOLS)}) — каждый вызов проходит "
            "через стража, как обычный вызов инструмента. Печать результата — "
            "print(): без вывода модель его не видит. Каждый запуск требует "
            "подтверждения владельца. Для одного-двух вызовов инструмента "
            "предпочтительны прямые вызовы — этот инструмент для цепочек."
        ),
        parameters=json_object_schema(
            {"code": {"type": "string", "description": "Python-код ячейки (как в интерактивной сессии)"}},
            ["code"],
        ),
        approval=approval,
        run=run,
    )
