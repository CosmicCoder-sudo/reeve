"""Git worktree isolation for delegated subagents (opt-in).

One worktree per child under ``<repo>/.worktrees/subagent-<id>`` on
branch ``reeve-subagent/<id>``: a child's file edits never collide with
the parent's tree, and merging back stays the OWNER's decision — the
parent's report carries the path and the branch, nothing is merged
automatically. Outside a git repo (or on any git trouble) it downgrades
silently to the shared workdir: isolation is a convenience net, not a
dependency. ``.worktrees/`` is kept out of ``git status`` via .gitignore.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

_GIT_TIMEOUT = 30


def _run_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, timeout=_GIT_TIMEOUT)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, "", "git недоступен"


def resolve_repo_root(path: Path) -> Path | None:
    """The enclosing repo's root, or None outside git / without git."""
    code, out, _err = _run_git(["rev-parse", "--show-toplevel"], Path(path))
    if code != 0 or not out:
        return None
    return Path(out)


def _ensure_gitignore_entry(repo_root: Path) -> None:
    """Best-effort: keep .worktrees/ out of git status."""
    gitignore = repo_root / ".gitignore"
    try:
        existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
        if ".worktrees/" in existing.splitlines():
            return
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        gitignore.write_text(existing + sep + ".worktrees/\n", encoding="utf-8")
    except OSError:
        pass


def create_subagent_worktree(parent_cwd: Path, subagent_id: str) -> dict[str, str] | None:
    """One isolated worktree for one child: {path, branch} — or None
    (silent downgrade) outside git / on any failure."""
    root = resolve_repo_root(Path(parent_cwd))
    if root is None:
        return None
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in subagent_id)[:16] or "child"
    name = f"subagent-{safe_id}"
    branch = f"reeve-subagent/{safe_id}"
    wt_path = root / ".worktrees" / name
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    code, _out, _err = _run_git(["worktree", "add", str(wt_path), "-b", branch, "HEAD"], root)
    if code != 0:
        return None
    _ensure_gitignore_entry(root)
    return {"path": str(wt_path), "branch": branch}


def note_for_owner(info: dict[str, str]) -> str:
    """The parent-facing note: where the work landed, how to take it."""
    return (
        f"Подзадача работала в отдельном worktree: {info['path']} "
        f"(ветка {info['branch']}). Изменения НЕ влиты — посмотрите diff и "
        f"влейте сами: git merge {info['branch']} (или cherry-pick), либо "
        f"уберите: git worktree remove {info['path']}."
    )


def build_worktree_factory(enabled: bool) -> Any:
    """The delegate tool's isolation entry (None when the feature is off)."""
    if not enabled:
        return None

    def factory(parent_cwd: Path, subagent_id: str) -> dict[str, str] | None:
        return create_subagent_worktree(parent_cwd, subagent_id)

    return factory
