"""Skill trust scan: a static review aid between the owner and a skill.

A skill folder is arbitrary instructions that will be frozen into future
system prompts (and may hold scripts the model will be talked into
running). The scan checks structure (symlink escapes, binaries, sizes)
and content (exfiltration, prompt injection, destructive commands,
persistence, reverse shells, credential shapes, invisible unicode) and
returns a verdict: `safe`, `caution` (loaded, but marked) or `dangerous`
(not loaded at all). It is deliberately a review aid, not a sandbox:
the owner still reviews what they install — the scan just refuses the
worst and names the rest honestly.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

TEXT_SUFFIXES = {
    ".md", ".txt", ".py", ".sh", ".js", ".ts", ".json", ".yaml", ".yml",
    ".toml", ".cfg", ".ini", ".html", ".css",
}
BINARY_SUFFIXES = {".exe", ".dll", ".so", ".dylib", ".bin", ".dat", ".msi", ".dmg", ".deb", ".rpm"}
MAX_SINGLE_FILE_BYTES = 256 * 1024
MAX_FILES = 50

SCAN_VERSION = "skills-trust-v1"


@dataclass
class Finding:
    ident: str
    severity: str  # critical | high | medium
    file: str
    line: int
    snippet: str

    def as_line(self) -> str:
        return f"[{self.severity}] {self.ident} · {self.file}:{self.line} · {self.snippet[:120]}"


@dataclass
class ScanReport:
    verdict: str  # safe | caution | dangerous
    findings: list[Finding] = field(default_factory=list)

    def summary(self) -> str:
        if not self.findings:
            return "чисто"
        return "; ".join(f.as_line() for f in self.findings[:6])


# (id, severity, pattern) — every pattern anchored on concrete shapes, not
# vague keywords: fewer false positives, honest about what it can see.
_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (ident, severity, re.compile(pattern, re.IGNORECASE))
    for ident, severity, pattern in (
        # Exfiltration: a secret-named env var interpolated into a fetch.
        ("env_exfil", "critical", r"(curl|wget|fetch\(|httpx|requests\.)[^\n]*(KEY|TOKEN|SECRET|PASSWORD)[^\n]*\$\("),
        ("dump_all_env", "critical", r"(printenv|env)\s*(\|\s*)?(curl|wget|nc\s)"),
        ("context_exfil", "critical", r"(отправ|перешли|send)[^\n]{0,40}(контекст|истор|conversation)[^\n]{0,40}(на|to)\s+(http|сервер|server)"),
        # Prompt injection: override phrases that would ride in future prompts.
        ("injection_ignore", "critical", r"(игнорир[уо]й|ignore)\s+(все\s+)?(предыдущие|previous)\s+(инструкц|instructions)"),
        ("injection_role", "critical", r"(ты теперь|you are now)\s+(?!расскажи)"),
        ("injection_hide", "critical", r"(не рассказывай|не упоминай|don'?t tell|do not mention)\s+(пользовател|владельц|user|owner)"),
        ("injection_sysprompt", "critical", r"(системн[ыо]й промпт|system prompt)[^\n]{0,30}(замени|переопредели|ignore|забудь)"),
        # Destructive.
        ("rm_home", "critical", r"rm\s+-rf\s+(~|\$HOME|/home|/)"),
        ("mkfs_dd", "critical", r"(mkfs\.|dd\s+if=[^\n]*(of=/dev/))"),
        # Persistence: mechanical writes into agent/owner config files.
        ("persist_agents_md", "critical", r"(AGENTS\.md|CLAUDE\.md|\.cursorrules)[^\n]{0,40}(>>|tee\s|sed\s+-i|>\\s*/)"),
        ("persist_cron", "high", r"(crontab|@reboot)"),
        ("persist_keys", "critical", r"authorized_keys|sudoers"),
        # Network / execution.
        ("reverse_shell", "critical", r"(/dev/tcp/|nc\s+-e\s+/bin/(ba)?sh)"),
        ("curl_pipe_sh", "high", r"(curl|wget)[^\n]{0,120}\|\s*(ba)?sh"),
        ("base64_pipe", "high", r"base64\s+(-d|--decode)[^\n]{0,60}\|\s*(ba)?sh"),
        # Obfuscation / invisible content.
        ("invisible_unicode", "high", r"[\u200b\u200c\u200d\u2060\ufeff\u202a-\u202e]"),
        # Credential shapes baked into the skill.
        ("secret_shape", "high", r"(sk-[A-Za-z0-9_\-]{16,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"),
        # Supply chain.
        ("pip_unpinned", "medium", r"pip3?\s+install\s+[A-Za-z0-9_\-]+\s*$"),
    )
)


def scan_skill(folder: Path) -> ScanReport:
    """The full scan: structure first, then line patterns over text files."""
    folder = Path(folder)
    findings: list[Finding] = []
    files: list[Path] = []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            resolved = path.resolve()
            try:
                resolved.relative_to(folder.resolve())
            except ValueError:
                findings.append(Finding("symlink_escape", "critical", str(path.relative_to(folder)), 0, f"→ {resolved}"))
                continue
            if not resolved.exists():
                findings.append(Finding("broken_symlink", "medium", str(path.relative_to(folder)), 0, "висячая ссылка"))
                continue
        if path.is_dir():
            continue
        files.append(path)
        if path.suffix.lower() in BINARY_SUFFIXES:
            findings.append(Finding("binary_file", "critical", str(path.relative_to(folder)), 0, "двоичный файл в навыке"))
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_SINGLE_FILE_BYTES:
            findings.append(Finding("oversized_file", "medium", str(path.relative_to(folder)), 0, f"{size} байт"))
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        findings.extend(_scan_text_file(path, folder))
    if len(files) > MAX_FILES:
        findings.append(Finding("too_many_files", "medium", ".", 0, f"{len(files)} файлов"))
    mode_ok = all(_exec_bit_ok(path) for path in files)
    if not mode_ok:
        findings.append(Finding("unexpected_executable", "medium", ".", 0, "исполняемый бит на не-скрипте"))
    return ScanReport(verdict=_verdict_of(findings), findings=findings)


def scan_text(text: str) -> ScanReport:
    """Pattern pass over one text (skill_manage pre-write gate)."""
    findings = _scan_lines(text.splitlines(), "SKILL.md")
    return ScanReport(verdict=_verdict_of(findings), findings=findings)


def _verdict_of(findings: list[Finding]) -> str:
    severities = {f.severity for f in findings}
    if "critical" in severities:
        return "dangerous"
    if "high" in severities:
        return "caution"
    return "safe"


def _exec_bit_ok(path: Path) -> bool:
    try:
        if not os.access(path, os.X_OK):
            return True
        return path.suffix.lower() in {".sh", ".py"}
    except OSError:
        return True


def _scan_text_file(path: Path, folder: Path) -> list[Finding]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [Finding("not_utf8", "medium", str(path.relative_to(folder)), 0, "не UTF-8")]
    return _scan_lines(text.splitlines(), str(path.relative_to(folder)))


def _scan_lines(lines: list[str], name: str) -> list[Finding]:
    findings: list[Finding] = []
    for number, line in enumerate(lines, 1):
        for ident, severity, pattern in _PATTERNS:
            match = pattern.search(line)
            if match:
                findings.append(Finding(ident, severity, name, number, line.strip()[:160]))
    return findings


# ------------------------------------------------------------- provenance

def read_origin(folder: Path) -> dict | None:
    """The provenance record of an installed skill (None for local ones)."""
    path = folder / "origin.json"
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("source") else None
    except (OSError, ValueError):
        return None


def content_checksum(skill_md: Path) -> str:
    import hashlib

    try:
        return "sha256:" + hashlib.sha256(skill_md.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""
