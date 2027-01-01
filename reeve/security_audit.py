"""The security audit: the owner sees the posture, nothing changes.

`reeve audit` (read-only) and the `--fix` of doctor/audit share this
module. The findings are plain facts — permissions, a missing ignore,
key-shaped values in config — and --fix applies only what the owner
would do identically by hand (chmod, a commented .env template, a
.gitignore line). The audit never edits a skill, a config value or
anything ambiguous.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from reeve.config import Settings

# Values that look like live credentials if they sit in config.toml.
_SECRET_SHAPES = (
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"(?i)\b(token|secret)\s*[:=]\s*[\"'][A-Za-z0-9_\-./+=]{16,}[\"']"),
    re.compile(r"(?i)\bapi[_-]?key\s*[:=]\s*[\"'][A-Za-z0-9_\-./+=]{20,}[\"']"),
)

_OK = "ok"
_INFO = "info"
_WARN = "warn"
_FAIL = "fail"


@dataclass
class AuditFinding:
    level: str  # ok | info | warn | fail
    title: str
    detail: str = ""
    fix_id: str = ""  # machine name; empty = not fixable

    @property
    def fixable(self) -> bool:
        return bool(self.fix_id)


def _perm(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _too_open(mode: int) -> bool:
    return bool(mode & 0o077)  # group/other have any rights


def run_audit(settings: Settings) -> list[AuditFinding]:
    """The whole posture as findings; nothing is changed here."""
    findings: list[AuditFinding] = []
    env_path = settings.env_path
    posix = os.name == "posix"

    # --- .env ------------------------------------------------------------
    if env_path is None or not env_path.is_file():
        findings.append(AuditFinding(
            _INFO, ".env отсутствует",
            "создайте его (--fix сделает шаблон) — ключи и токены живут только здесь",
            fix_id="env-template",
        ))
    else:
        mode = _perm(env_path)
        if posix and _too_open(mode):
            findings.append(AuditFinding(
                _WARN, ".env читается чужими",
                f"права {oct(mode)} — группа и остальные видят ключи (--fix закроет до 0600)",
                fix_id="env-perms",
            ))
        else:
            findings.append(AuditFinding(_OK, ".env", "права закрыты" if posix else "права не проверяются на этой платформе"))
        keys = [
            line.split("=", 1)[0].strip()
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip() and not line.strip().startswith("#") and "=" in line
        ]
        findings.append(AuditFinding(_OK, ".env ключи", f"задано {len(keys)}: {', '.join(sorted(keys))}" if keys else "пусто"))

        # A git repo around .env: the ignore must cover it.
        git_dir = env_path.parent / ".git"
        if git_dir.exists():
            gitignore = env_path.parent / ".gitignore"
            ignored = gitignore.is_file() and any(
                line.strip().lstrip("/") == ".env" or line.strip() == ".env"
                for line in gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
            )
            if ignored:
                findings.append(AuditFinding(_OK, ".gitignore", ".env не попадёт в git"))
            else:
                findings.append(AuditFinding(
                    _FAIL, ".env не в .gitignore",
                    "репозиторий рядом — ключи уйдут в коммит (--fix добавит строку)",
                    fix_id="gitignore-env",
                ))

    # --- state home --------------------------------------------------------
    state_home = Path(settings.resolve_storage_path()).parent
    if posix and state_home.is_dir() and _too_open(_perm(state_home)):
        findings.append(AuditFinding(
            _WARN, "Папка состояния читается чужими",
            f"{state_home}: права {oct(_perm(state_home))} — сессии и память видны группе (--fix закроет до 0700)",
            fix_id="state-perms",
        ))
    else:
        findings.append(AuditFinding(_OK, "Папка состояния", "права закрыты" if posix else "права не проверяются на этой платформе"))

    # --- config.toml holding secrets ---------------------------------------
    if settings.config_path and settings.config_path.is_file():
        text = settings.config_path.read_text(encoding="utf-8", errors="replace")
        hits = [shape.pattern for shape in _SECRET_SHAPES if shape.search(text)]
        if hits:
            findings.append(AuditFinding(
                _WARN, "Похоже на секрет в config.toml",
                "конфиг читается всеми и часто попадает в бэкапы — держите значения в .env или [[secrets.entries]]",
            ))
        else:
            findings.append(AuditFinding(_OK, "config.toml", "секретных значений в конфиге нет"))

    # --- secret sources ----------------------------------------------------
    entries = settings.config.secrets.entries
    if entries:
        findings.append(AuditFinding(
            _OK, "Секретные источники",
            f"{len(entries)} шт. — значения приходят из ваших инструментов, в .env не копируются",
        ))

    # --- the guard ----------------------------------------------------------
    allow = list(settings.config.security.allow)
    allow_note = f"исключений владельца: {len(allow)}" + (f" ({', '.join(allow[:5])})" if allow else "")
    findings.append(AuditFinding(_OK, "Страж подтверждений", f"неотключаем; {allow_note}"))

    # --- installed skills ----------------------------------------------------
    dangerous: list[str] = []
    verdicts: dict[str, int] = {}
    try:
        from reeve.skills.loader import load_skills
        from reeve.runtime import resolve_skill_paths

        index = load_skills(resolve_skill_paths(settings.config, Path(settings.resolve_storage_path()).parent))
        for skill in index.loaded:
            verdicts[skill.trust] = verdicts.get(skill.trust, 0) + 1
            if skill.trust == "dangerous":
                dangerous.append(skill.name)
        summary = ", ".join(f"{kind}: {count}" for kind, count in sorted(verdicts.items())) or "не установлено"
        if dangerous:
            findings.append(AuditFinding(_WARN, "Навыки класса dangerous", f"{', '.join(dangerous)} — они не грузятся без явного allow владельца"))
        else:
            findings.append(AuditFinding(_OK, "Навыки", summary))
    except Exception as exc:  # noqa: BLE001 — the audit reports, never crashes
        findings.append(AuditFinding(_INFO, "Навыки", f"не проверены: {exc}"))

    return findings


_ENV_TEMPLATE = """\
# Reeve secrets — never commit this file (REEVE_API_KEY, REEVE_BASE_URL,
# REEVE_MODEL; extra tokens for scripts/MCP live here too).
REEVE_API_KEY=
REEVE_BASE_URL=
REEVE_MODEL=
"""


def apply_fixes(settings: Settings, fix_ids: list[str]) -> list[str]:
    """The narrow fixes; each returns its own honest line."""
    applied: list[str] = []
    wanted = set(fix_ids)
    posix = os.name == "posix"

    if "env-template" in wanted:
        env_path = settings.env_path or _guess_env_path(settings)
        if env_path is not None and not env_path.exists():
            env_path.write_text(_ENV_TEMPLATE, encoding="utf-8")
            applied.append(f".env создан по шаблону: {env_path}")
            if posix:
                _set_private_perms(env_path)

    if "env-perms" in wanted and settings.env_path and settings.env_path.is_file() and posix:
        if _set_private_perms(settings.env_path):
            applied.append(f".env: права закрыты до {oct(0o600)}")

    if "state-perms" in wanted and posix:
        state_home = Path(settings.resolve_storage_path()).parent
        if state_home.is_dir() and _set_private_perms(state_home):
            applied.append(f"папка состояния: права закрыты до {oct(0o700)}")

    if "gitignore-env" in wanted and settings.env_path and settings.env_path.is_file():
        gitignore = settings.env_path.parent / ".gitignore"
        line = ".env\n"
        if gitignore.is_file():
            existing = gitignore.read_text(encoding="utf-8", errors="replace")
            if not existing.endswith("\n") and existing:
                existing += "\n"
            gitignore.write_text(existing + line, encoding="utf-8")
        else:
            gitignore.write_text(line, encoding="utf-8")
        applied.append(".gitignore: добавлена строка «.env»")

    return applied


def _guess_env_path(settings: Settings) -> Path | None:
    if settings.config_path:
        return settings.config_path.parent / ".env"
    cwd = Path.cwd() / ".env"
    return cwd


def _set_private_perms(path: Path) -> bool:
    """0600 for files, 0700 for dirs; False on failure or non-posix."""
    if os.name != "posix":
        return False
    target = 0o700 if path.is_dir() else 0o600
    try:
        if _perm(path) == target:
            return False  # nothing to do — not a fix, silence is honest
        os.chmod(path, target)
        return True
    except OSError:
        return False
