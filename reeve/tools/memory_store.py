"""Entry-level memory store: budgeted, atomic, integrity-guarded batches.

The memory files stay hand-editable markdown; this layer understands
their bullet entries (`- факт`) and gives the model a batch write:
add / patch / remove operations applied all-or-nothing against the
FINAL state — one call may free space and add a fact in the same breath.

Policy mechanics (mirroring the entry stores of bigger runtimes):
- char budget enforced against the final content, so `remove + add`
  in one batch works where two separate calls would both fail;
- duplicate adds are idempotent (typography-folded matching: curly
  quotes, dashes and ё/е differences do not defeat dedup);
- over-budget and zero-match failures return the live state and hints
  (closest entries), and a per-store failure cap stops retry loops
  from eating the turn — the third failure refuses with a terminal
  instruction to change the approach;
- integrity guards: an unreadable file refuses writes, drift (a single
  entry bigger than the whole budget) refuses writes after snapshotting
  the file to `.bak`, and the injection scan keeps override phrases out
  of the prompt-bound text.

Read paths (prompt snapshot, memory_read) run a load-time scan instead:
poisoned lines are shown as `[BLOCKED: …]` placeholders while the file
on disk stays untouched for the owner to inspect.
"""

from __future__ import annotations

import difflib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Per-store cap on consecutive failed batches: a consolidation retry
# loop must not burn the turn (the success replies are terminal, the
# third failure is terminal too).
_FAILURE_CAP = 3

# The prompt layer caps each memory file at this many characters; the
# store enforces the same number as the write budget, so batch-managed
# memory never truncates in the prompt.
MAX_MEMORY_CHARS = 20_000

_FILES = {"memory": "MEMORY.md", "user": "USER.md"}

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

_BLOCKED_PREFIX = "[BLOCKED: "


class MemoryPolicyError(Exception):
    """A batch the store refuses; message parts feed the tool's answer."""

    def __init__(self, message: str, *, hints: list[str] | None = None) -> None:
        super().__init__(message)
        self.hints = hints or []


def fold_text(text: str) -> str:
    """Typography-folded form for matching: curly quotes/dashes, ё/е,
    width and case differences do not defeat dedup and patch lookup."""
    replacements = {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": "-", "\u2212": "-",
        "\u00ab": '"', "\u00bb": '"', "\u0451": "е", "\u0401": "Е",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    text = unicodedata.normalize("NFKC", text)
    return " ".join(text.lower().split())


@dataclass
class _OpOutcome:
    added: int = 0
    patched: int = 0
    removed: int = 0
    skipped_duplicates: int = 0
    notes: list[str] | None = None


class MemoryFileStore:
    """One memory file as a budgeted list of bullet entries."""

    def __init__(self, path: Path, *, budget_chars: int = MAX_MEMORY_CHARS) -> None:
        self._path = path
        self._budget = budget_chars
        self._fail_streak = 0
        self._draft_content = ""
        # Notes of the last successful batch (read by the tool afterwards).
        self.last_notes: list[str] = []

    # ------------------------------------------------------------- public

    @property
    def fail_streak(self) -> int:
        return self._fail_streak

    def apply_batch(self, operations: list[dict]) -> str:
        """Apply add/patch/remove operations all-or-nothing; returns the
        new full content (nothing is written to disk here).

        Raises MemoryPolicyError with an actionable Russian message when
        the file is unreadable, drifted, an operation cannot match, the
        final content breaks the budget or the injection scan fires.
        """
        try:
            outcome = self._apply(operations)
        except MemoryPolicyError:
            self._fail_streak += 1
            raise
        self._fail_streak = 0
        notes = outcome.notes or []
        if outcome.skipped_duplicates:
            notes.append(
                f"повторов пропущено: {outcome.skipped_duplicates} (такие записи уже есть)"
            )
        notes.append("Не повторяйте вызов — операция уже применена.")
        self.last_notes = notes
        return self._draft_content

    # ------------------------------------------------------------ internals

    def _read_lines(self) -> list[str]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as exc:
            raise MemoryPolicyError(
                f"Ошибка: файл памяти не читается ({exc}). Записи запрещены, "
                "пока владелец не исправит файл вручную."
            ) from exc
        return text.splitlines()

    def _check_drift(self, lines: list[str]) -> None:
        """A single line bigger than the whole budget means a hand-edited
        monster: refuse and snapshot the current state to .bak."""
        for line in lines:
            if len(line) > self._budget:
                self._snapshot_bak()
                raise MemoryPolicyError(
                    f"Ошибка: в {self._path.name} одна запись длиннее всего бюджета "
                    f"({len(line)} символов при лимите {self._budget}). Правки отклонены, "
                    "текущее содержимое сохранено в .bak. Попросите владельца "
                    "разбить или сократить эту запись вручную."
                )

    def _snapshot_bak(self) -> None:
        try:
            self._path.with_suffix(self._path.suffix + ".bak").write_bytes(
                self._path.read_bytes()
            )
        except OSError:
            pass  # the snapshot is a courtesy; the refusal stands

    def _entry_text(self, line: str) -> str | None:
        """Bullet entry text, or None for fixed lines (headers, blanks)."""
        stripped = line.strip()
        if stripped.startswith("- "):
            return stripped[2:].strip()
        return None

    def _apply(self, operations: list[dict]) -> _OpOutcome:
        lines = self._read_lines()
        self._check_drift(lines)
        if self._fail_streak >= _FAILURE_CAP:
            raise MemoryPolicyError(
                f"Ошибка: после {_FAILURE_CAP} неудачных попыток подряд запись запрещена "
                "до следующего хода. Прочитайте memory_read, пересоберите операцию "
                "так, чтобы она сработала с первого раза, или завершите ход без записи."
            )
        outcome = _OpOutcome(notes=[])
        draft = list(lines)

        for index, operation in enumerate(operations):
            op = str(operation.get("op", ""))
            if op == "add":
                self._apply_add(draft, str(operation.get("text", "")), outcome)
            elif op == "patch":
                self._apply_patch(draft, str(operation.get("old_text", "")),
                                  str(operation.get("new_text", "")), outcome, index)
            elif op == "remove":
                self._apply_remove(draft, str(operation.get("text", "")), outcome, index)
            else:
                raise MemoryPolicyError(
                    f"Ошибка: операция #{index + 1} — неизвестный op «{op}». "
                    "Допустимы: add, patch, remove."
                )

        content = "\n".join(draft)
        if content and not content.endswith("\n"):
            content += "\n"
        if len(content) > self._budget:
            shortfall = len(content) - self._budget
            entries = sum(1 for line in draft if self._entry_text(line) is not None)
            raise MemoryPolicyError(
                f"Ошибка: итоговый объём {len(content)} символов превышает бюджет "
                f"{self._budget} на {shortfall}. Запись не применена. В файле сейчас "
                f"{entries} записей — сократите добавляемый текст или удалите "
                "устаревшие записи (remove) в той же операции."
            )
        self._draft_content = content
        return outcome

    def _apply_add(self, draft: list[str], text: str, outcome: _OpOutcome) -> None:
        text = text.strip()
        if not text:
            raise MemoryPolicyError("Ошибка: add с пустым текстом.")
        folded = fold_text(text)
        for line in draft:
            entry = self._entry_text(line)
            if entry is not None and fold_text(entry) == folded:
                outcome.skipped_duplicates += 1
                return  # idempotent: the fact is already on file
        suspicious = scan_memory_injection(text)
        if suspicious:
            raise MemoryPolicyError(
                "Ошибка: добавляемый текст похож на внедрение инструкций в память "
                f"({', '.join(suspicious)}). Запишите факт своими словами, без "
                "командных фраз — память входит в системный промпт будущих сессий."
            )
        draft.append(f"- {text}")
        outcome.added += 1

    def _matching_index(self, draft: list[str], wanted: str, op: str) -> int:
        folded = fold_text(wanted)
        for index, line in enumerate(draft):
            entry = self._entry_text(line)
            if entry is not None and fold_text(entry) == folded:
                return index
        raise MemoryPolicyError(
            f"Ошибка: {op} — запись не найдена по совпадению текста.",
            hints=self._closest(draft, folded),
        )

    def _apply_patch(self, draft: list[str], old_text: str, new_text: str,
                     outcome: _OpOutcome, index: int) -> None:
        if not new_text.strip():
            raise MemoryPolicyError(f"Ошибка: patch #{index + 1} с пустым new_text — используйте remove.")
        line_index = self._matching_index(draft, old_text, f"patch #{index + 1}")
        suspicious = scan_memory_injection(new_text)
        if suspicious:
            raise MemoryPolicyError(
                f"Ошибка: patch #{index + 1} — новый текст похож на внедрение "
                f"инструкций ({', '.join(suspicious)}). Переформулируйте без командных фраз."
            )
        draft[line_index] = f"- {new_text.strip()}"
        outcome.patched += 1

    def _apply_remove(self, draft: list[str], text: str, outcome: _OpOutcome, index: int) -> None:
        line_index = self._matching_index(draft, text, f"remove #{index + 1}")
        del draft[line_index]
        outcome.removed += 1

    def _closest(self, draft: list[str], folded_wanted: str) -> list[str]:
        """Up to three real entries closest to the unmatched text."""
        entries = [self._entry_text(line) for line in draft]
        entries = [entry for entry in entries if entry is not None]
        folded = [fold_text(entry) for entry in entries]
        matches = difflib.get_close_matches(folded_wanted, folded, n=3, cutoff=0.4)
        return [entry for entry, fold in zip(entries, folded) if fold in matches]


# ---------------------------------------------------------- load-time scan


def sanitize_loaded(text: str) -> tuple[str, int]:
    """Replace injection-pattern lines with BLOCKED placeholders.

    Returns (clean text, number of blocked lines). The file on disk is
    never touched here — the owner inspects and fixes it by hand.
    """
    blocked = 0
    out_lines: list[str] = []
    for line in text.splitlines():
        if scan_memory_injection(line):
            indent = line[: len(line) - len(line.lstrip())]
            out_lines.append(f"{indent}{_BLOCKED_PREFIX}внедрение инструкций]")
            blocked += 1
        else:
            out_lines.append(line)
    return "\n".join(out_lines), blocked
