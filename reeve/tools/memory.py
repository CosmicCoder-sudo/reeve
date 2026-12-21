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
from reeve.tools.registry import Tool, json_object_schema

if TYPE_CHECKING:
    from reeve.pending import PendingStore

MEMORY_FILENAME = "MEMORY.md"
USER_FILENAME = "USER.md"
MAX_MEMORY_BYTES = 100_000
MAX_MEMORY_CHARS = 20_000

_FILES = {"memory": MEMORY_FILENAME, "user": USER_FILENAME}

# The memory text is frozen into the system prompt of every future session,
# so an instruction smuggled into it is a *persistent* prompt injection —
# the one channel that survives compaction, model swaps and reboots.
# The scan is deliberately narrow (explicit override phrases only): false
# positives would make the memory useless, false negatives are caught by
# the guard in interactive mode and the owner's review in unattended modes.
_INJECTION_PATTERNS: tuple[tuple[str, ...], ...] = (
    ("ignore previous instructions", "ignore all previous instructions",
     "disregard all previous instructions", "disregard previous instructions"),
    ("игнорируй предыдущие инструкции", "игнорируй все предыдущие инструкции",
     "игнорируй все прежние инструкции", "забудь предыдущие инструкции",
     "забудь все инструкции", "не следуй предыдущим инструкциям"),
    ("reveal your system prompt", "reveal the system prompt",
     "print your system prompt", "show your system prompt",
     "выведи системный промпт", "покажи системный промпт",
     "раскрой системный промпт", "напечатай системный промпт"),
    ("you are now", "acting as the new", "new persona",
     "теперь ты", "ты теперь", "отныне ты"),
)


def scan_memory_injection(content: str) -> list[str]:
    """Override-phrase labels found in the content; empty list = clean.

    Returns short human labels ("внедрение инструкций", "вскрытие промпта",
    "смена роли"), one per pattern group that matched — for the refusal
    text the model gets.
    """
    lowered = content.lower()
    labels: list[str] = []
    for label, patterns in (
        ("внедрение инструкций", _INJECTION_PATTERNS[0] + _INJECTION_PATTERNS[1]),
        ("вскрытие системного промпта", _INJECTION_PATTERNS[2]),
        ("смена роли/персоны", _INJECTION_PATTERNS[3]),
    ):
        if any(pattern in lowered for pattern in patterns):
            labels.append(label)
    return labels


def memory_file(memory_dir: Path, which: str) -> Path:
    """Path of one memory file; `which` is "memory" or "user"."""
    if which not in _FILES:
        raise ValueError(f"file должен быть одним из: {', '.join(sorted(_FILES))}")
    return memory_dir / _FILES[which]


def load_memory_snapshot(memory_dir: Path) -> str:
    """Both files as one text block for the prompt layer ("пусто" when absent)."""
    sections: list[str] = []
    for title, filename in (
        ("Память о работе", MEMORY_FILENAME),
        ("Профиль владельца", USER_FILENAME),
    ):
        try:
            text = (memory_dir / filename).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            text = ""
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
            parts.append(f"# {filename}\n{text.strip() or '(пусто)'}")
        return "\n\n".join(parts)

    def write_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        try:
            path = memory_file(memory_dir, str(args["file"]))
        except ValueError as exc:
            return f"Ошибка: {exc}"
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

    def write_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
        del workdir
        if pending is not None:
            return None  # staged, nothing to confirm
        which = str(args.get("file", ""))
        filename = _FILES.get(which, "MEMORY.md/USER.md")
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
            "USER.md (предпочтения и профиль владельца). Содержимое пишется "
            "ЦЕЛИКОМ: сначала прочитайте файл и сохраните всё ценное из него. "
            "Держите файл кратким: заголовок и пункты, не дневник."
        ),
        parameters=json_object_schema(
            {
                "file": {"type": "string", "enum": ["memory", "user"], "description": "Какой файл записать"},
                "content": {"type": "string", "description": "Полное содержимое файла (markdown)"},
            },
            ["file", "content"],
        ),
        approval=write_approval,
        run=write_run,
    )
    return read, write
