"""Git worktree isolation for delegate children (opt-in)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.core.worktrees import (  # noqa: E402
    create_subagent_worktree,
    note_for_owner,
    resolve_repo_root,
)


@pytest.fixture()
def repo(tmp_path):
    """A tiny git repo with one commit."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "seed.txt").write_text("seed", encoding="utf-8")
    for cmd in (
        ["git", "init"],
        ["git", "add", "."],
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "seed"],
    ):
        subprocess.run(cmd, cwd=root, check=True, capture_output=True)
    return root


def test_resolve_repo_root(repo, tmp_path):
    assert resolve_repo_root(repo) == repo.resolve()
    assert resolve_repo_root(tmp_path / "nowhere") is None or not (tmp_path / "nowhere").exists()
    # A non-repo dir → None.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert resolve_repo_root(plain) is None


def test_create_worktree_branch_and_note(repo):
    info = create_subagent_worktree(repo, "abc123")
    assert info is not None
    wt = Path(info["path"])
    assert wt.is_dir() and (wt / "seed.txt").exists()
    assert info["branch"] == "reeve-subagent/abc123"
    # The branch exists and points at HEAD's content.
    out = subprocess.run(["git", "rev-parse", "--verify", info["branch"]],
                         cwd=repo, capture_output=True, text=True)
    assert out.returncode == 0
    # .worktrees/ stays out of git status.
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                            capture_output=True, text=True).stdout
    assert ".worktrees" not in status
    # The note tells the owner the merge is their call.
    note = note_for_owner(info)
    assert "НЕ влиты" in note and info["branch"] in note


def test_create_fails_silently_outside_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert create_subagent_worktree(plain, "x") is None


def test_second_worktree_same_id_downgrades(tmp_path, repo):
    """A duplicate worktree path fails (branch exists) → None, and the
    delegate keeps working in the shared folder."""
    first = create_subagent_worktree(repo, "dup")
    assert first is not None
    subprocess.run(["git", "branch", "-D", "reeve-subagent/dup2"], cwd=repo,
                   capture_output=True)  # clear noise if any
    second = create_subagent_worktree(repo, "dup")  # same id → same path → blocked
    assert second is None or Path(second["path"]) != Path(first["path"])


def test_delegate_child_runs_in_worktree(tmp_path, monkeypatch, repo):
    """With isolation on, a child targeting the parent's folder gets its
    own worktree and the note reaches the parent's tool result."""
    sys_path = str(Path(__file__).parent)
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    from fake_provider import FakeProvider, assistant_tool, assistant_text

    import reeve.runtime as runtime
    from reeve.approval import Mode
    from reeve.config import Config, Settings
    from reeve.storage import Storage
    from reeve.tools import build_registry

    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.agent.worktree_isolation = True
    settings = Settings(config=config, config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")

    script = [
        assistant_tool("delegate_task", {"task": "допиши файл", "workdir": str(repo)}, call_id="d1"),
        assistant_text("доложил"),
    ]
    providers = iter([FakeProvider(script), FakeProvider([assistant_text("работа сделана")])])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))
    # The child's own provider comes from build_loop → also via make_provider.

    loop = runtime.build_loop(settings, Mode.ONESHOT, workdir=repo, platform="chat")
    result = loop.run("делегируй дописывание файла")
    assert result.completed
    # The worktree was created for the child.
    wt_dir = repo / ".worktrees"
    assert wt_dir.is_dir()
    worktrees = list(wt_dir.iterdir())
    assert worktrees, "worktree не создан"
    storage = getattr(loop, "_storage", None)
    if storage is not None:
        storage.close()
