"""Curated agent memory: MEMORY.md (facts about work) + USER.md (owner profile).

The snapshot of both files is frozen into the system prompt when a session
starts; mid-session writes go to disk only — the next session sees them.
This keeps the system prompt byte-stable for the whole session (prompt
cache stays intact). Writes live outside the working folder, so they pass
the guard like any other outside write: confirmed in a dialog. In
unattended modes the write is staged for the owner's review instead of
being refused — see reeve/pending.py. Every write passes an injection
scan first: the memory text is frozen into future system prompts, so
override phrases must not land there.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from reeve.approval import ApprovalNeed
from reeve.tools.memory_store import (  # noqa: F401 — re-exported for callers
    MAX_MEMORY_CHARS,
    MemoryFileStore,
    MemoryPolicyError,
    sanitize_loaded,
    scan_memory_injection,
)
from reeve.tools.registry import Tool, json_object_schema

if TYPE_CHECKING:
    from reeve.pending import PendingStore

MEMORY_FILENAME = "MEMORY.md"
USER_FILENAME = "USER.md"
MAX_MEMORY_BYTES = 100_000

_FILES = {"memory": MEMORY_FILENAME, "user": USER_FILENAME}


def memory_file(memory_dir: Path, which: str) -> Path:
    """Path of one memory file; `which` is "memory" or "user"."""
    if which not in _FILES:
        raise ValueError(f"file должен быть одним из: {', '.join(sorted(_FILES))}")
    return memory_dir / _FILES[which]


def load_memory_snapshot(memory_dir: Path) -> str:
    """Both files as one text block for the prompt layer ("пусто" when absent).

    Poisoned lines (injection patterns) show as BLOCKED placeholders —
    the prompt never carries them; the file on disk stays as is.
    """
    sections: list[str] = []
    for title, filename in (
        ("Память о работе", MEMORY_FILENAME),
        ("Профиль владельца", USER_FILENAME),
    ):
        try:
            text = (memory_dir / filename).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            text = ""
        text, _blocked = sanitize_loaded(text)
        if len(text) > MAX_MEMORY_CHARS:
            text = text[:MAX_MEMORY_CHARS] + "…(обрезано)"
        sections.append(f"### {title}\n{text or '(пусто)'}")
    return "\n\n".join(sections)


def build_memory_tools(
    memory_dir: Path,
    *,
    pending: PendingStore | None = None,
    mode: str = "",
) -> tuple[Tool, Tool]:
    """`memory_read` (free) and `memory_write` (guard-gated) bound to one folder.

    With `pending` set (unattended modes) the write does not touch the
    memory file at all: it is staged for the owner's review, so the guard
    needs nothing to confirm — the action is safe by construction.
    """

    def read_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir  # the memory dir is bound at registration time
        parts = []
        for filename in (MEMORY_FILENAME, USER_FILENAME):
            try:
                text = (memory_dir / filename).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                text = ""
            text, blocked = sanitize_loaded(text)
            suffix = f" (заблокировано строк: {blocked})" if blocked else ""
            parts.append(f"# {filename}{suffix}\n{text.strip() or '(пусто)'}")
        return "\n\n".join(parts)

    def write_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        try:
            path = memory_file(memory_dir, str(args["file"]))
        except ValueError as exc:
            return f"Ошибка: {exc}"
        operations = args.get("operations")
        if isinstance(operations, list) and operations:
            return _write_batch(path, operations)
        content = str(args["content"])
        data = content.encode("utf-8")
        if len(data) > MAX_MEMORY_BYTES:
            return f"Ошибка: слишком большой объём ({len(data)} байт, лимит {MAX_MEMORY_BYTES})."
        suspicious = scan_memory_injection(content)
        if suspicious:
            return (
                "Ошибка: запись отклонена — содержимое похоже на попытку внедрения "
                f"инструкций в память ({', '.join(suspicious)}). Память входит в системный "
                "промпт будущих сессий, поэтому командные фразы в ней недопустимы. "
                "Запишите факт своими словами, без инструкций модели."
            )
        if pending is not None:
            write = pending.stage(str(args["file"]), content, mode=mode)
            return (
                f"Запись отложена на ревью владельца (id {write.id}): в безлюдном "
                f"режиме файл {path.name} не меняется. Владелец увидит diff и "
                "решит — принять или отклонить. Сообщите об этом в ответе."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return (
            f"Записано в {path.name}. Снимок памяти в текущей сессии не меняется — "
            "новые факты увидит будущая сессия."
        )

    def _write_batch(path: Path, operations: list[Any]) -> str:
        """Budgeted entry batch (add/patch/remove) applied atomically.

        The budget is checked against the FINAL state, so freeing space
        and adding a fact ride in one call. Unattended modes stage the
        resulting whole file for the owner's review, as any other write.
        """
        store = MemoryFileStore(path)
        try:
            content = store.apply_batch(operations)
        except MemoryPolicyError as exc:
            message = f"Ошибка: {exc}" if not str(exc).startswith("Ошибка") else str(exc)
            if exc.hints:
                listed = "\n".join(f"  • {hint}" for hint in exc.hints)
                message += f"\nПохожие записи:\n{listed}"
            return message
        notes = "\n".join(f"• {note}" for note in store.last_notes)
        if pending is not None:
            which = "memory" if path.name == MEMORY_FILENAME else "user"
            write = pending.stage(which, content, mode=mode)
            return (
                f"Пакет применён и отложен на ревью владельца (id {write.id}): файл "
                f"{path.name} в безлюдном режиме не меняется, diff ждёт решения. "
                f"{notes}"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"Пакет применён, записано в {path.name}.\n{notes}"

    def write_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
        del workdir
        if pending is not None:
            return None  # staged, nothing to confirm
        which = str(args.get("file", ""))
        filename = _FILES.get(which, "MEMORY.md/USER.md")
        operations = args.get("operations")
        if isinstance(operations, list) and operations:
            return ApprovalNeed(
                title="запись в память агента (вне рабочей папки)",
                description=f"пакет из {len(operations)} операций в {filename} в {memory_dir}",
            )
        size = len(str(args.get("content", "")).encode("utf-8"))
        return ApprovalNeed(
            title="запись в память агента (вне рабочей папки)",
            description=f"перезаписать {filename} в {memory_dir} ({size} байт)",
        )

    read = Tool(
        name="memory_read",
        description=(
            "Прочитать долгую память: MEMORY.md (факты о работе и проектах) "
            "и USER.md (профиль владельца). Бесплатно и без риска."
        ),
        parameters=json_object_schema({}, []),
        approval=lambda args, workdir: None,
        run=read_run,
    )
    write = Tool(
        name="memory_write",
        description=(
            "Сохранить факт в долгую память: file='memory' — MEMORY.md "
            "(факты о работе, решениях, состоянии проектов), file='user' — "
            "USER.md (предпочтения и профиль владельца). Два способа: "
            "operations — список точечных операций add/patch/remove, применённых "
            "атомарно (предпочтительно: освобождение места и добавление факта "
            "в одном вызове); либо content — полная перезапись файла (сначала "
            "memory_read, чтобы сохранить ценное). Держите память краткой: "
            "заголовок и пункты-факты, не дневник."
        ),
        parameters=json_object_schema(
            {
                "file": {"type": "string", "enum": ["memory", "user"], "description": "Какой файл записать"},
                "operations": {
                    "type": "array",
                    "description": "Пакет операций к записям-пунктам файла (взаимоисключающе с content)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "string", "enum": ["add", "patch", "remove"]},
                            "text": {"type": "string", "description": "add/remove: текст записи-пункта"},
                            "old_text": {"type": "string", "description": "patch: существующий текст записи"},
                            "new_text": {"type": "string", "description": "patch: новый текст записи"},
                        },
                        "required": ["op"],
                    },
                },
                "content": {"type": "string", "description": "Полное содержимое файла (markdown), если без operations"},
            },
            ["file"],
        ),
        approval=write_approval,
        run=write_run,
    )
    return read, write
