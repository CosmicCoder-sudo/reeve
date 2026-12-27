"""Shadow checkpoints: snapshots, dedup, restore, prune, loop hooks, CLI."""

from __future__ import annotations

import subprocess
import os
from pathlib import Path

import pytest

from reeve.core.checkpoints import (
    CheckpointManager,
    build_checkpoints,
    is_destructive_command,
)

_GIT_ENV = {
    "GIT_DIR": None,  # filled per call
    "GIT_WORK_TREE": None,
    "PATH": os.environ["PATH"],
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}


def tree_files(store: Path, wd: Path, commit: str) -> list[str]:
    env = dict(_GIT_ENV)
    env["GIT_DIR"] = str(store)
    env["GIT_WORK_TREE"] = str(wd)
    out = subprocess.run(["git", "ls-tree", "-r", "--name-only", commit],
                         capture_output=True, text=True, env=env).stdout
    return [p for p in out.split() if p]


@pytest.fixture()
def proj(tmp_path):
    wd = tmp_path / "proj"
    wd.mkdir()
    (wd / "a.txt").write_text("v1", encoding="utf-8")
    return wd, tmp_path / "state" / "store"


def test_snapshot_dedup_and_change(proj):
    wd, store = proj
    m = CheckpointManager(store=store)
    assert m.ensure_checkpoint(wd, "первый") is True
    rows = m.list_checkpoints(wd)
    assert len(rows) == 1 and rows[0]["reason"] == "первый"

    # Same turn: the directory is deduped outright.
    assert m.ensure_checkpoint(wd, "снова") is False
    # No changes since the tip: honestly no snapshot.
    m.new_turn()
    assert m.ensure_checkpoint(wd, "ничего не менялось") is False
    # A change → a new snapshot.
    (wd / "a.txt").write_text("v2", encoding="utf-8")
    m.new_turn()
    assert m.ensure_checkpoint(wd, "правка") is True
    assert len(m.list_checkpoints(wd)) == 2


def test_excludes_and_oversize(proj):
    wd, store = proj
    (wd / ".venv").mkdir()
    (wd / ".venv" / "lib.py").write_text("x" * 50, encoding="utf-8")
    (wd / "big.bin").write_text("z" * (11 * 1024 * 1024), encoding="utf-8")
    m = CheckpointManager(store=store)  # default exclude + 10 MB cap
    assert m.ensure_checkpoint(wd, "снимок") is True
    tip = m.list_checkpoints(wd)[0]["hash"]
    files = tree_files(store, wd, tip)
    assert files == ["a.txt"], files  # noise and oversize are out


def test_restore_tree_and_single_file(proj):
    wd, store = proj
    m = CheckpointManager(store=store)
    m.ensure_checkpoint(wd, "до")  # a.txt = v1
    first = m.list_checkpoints(wd)[0]["hash"]
    (wd / "a.txt").write_text("v2", encoding="utf-8")
    (wd / "b.txt").write_text("b2", encoding="utf-8")
    m.new_turn()
    m.ensure_checkpoint(wd, "после")  # a.txt = v2
    tip = m.list_checkpoints(wd)[0]["hash"]

    # Spoil everything, then bring the single file back from `first`.
    (wd / "a.txt").write_text("испорчено", encoding="utf-8")
    res = m.restore(wd, first, path="a.txt")
    assert res["ok"] and (wd / "a.txt").read_text(encoding="utf-8") == "v1"
    # The later-created file stays (restore never deletes).
    assert (wd / "b.txt").read_text(encoding="utf-8") == "b2"

    # Whole tree from the tip: a.txt becomes v2 again.
    res = m.restore(wd, tip)
    assert res["ok"] and (wd / "a.txt").read_text(encoding="utf-8") == "v2"

    # Unknown commit and outside paths refuse.
    assert m.restore(wd, "deadbeef")["ok"] is False
    assert m.restore(wd, first, path="../escape")["ok"] is False


def test_prune_keeps_max_snapshots(proj):
    wd, store = proj
    m = CheckpointManager(store=store, max_snapshots=2)
    for i in range(5):
        (wd / f"f{i}.txt").write_text(str(i), encoding="utf-8")
        m.new_turn()
        assert m.ensure_checkpoint(wd, f"ход {i}") is True
    rows = m.list_checkpoints(wd)
    assert len(rows) == 2
    # The newest survives, the oldest are pruned.
    assert rows[0]["reason"] == "ход 4"


def test_destructive_detection():
    assert is_destructive_command("rm -rf build/")
    assert is_destructive_command("cd x && mv a b")
    assert is_destructive_command("truncate -s 0 log")
    assert is_destructive_command("git reset --hard")
    assert is_destructive_command("echo hi > file.txt")
    assert not is_destructive_command("ls -la")
    assert not is_destructive_command("echo a >> log")
    assert not is_destructive_command("git status")


def test_build_checkpoints_wiring(tmp_path):
    from reeve.config import Config, Settings

    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    settings = Settings(config=config, config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    manager = build_checkpoints(settings)
    assert manager is not None and manager.enabled()
    config.checkpoints.enabled = False
    assert build_checkpoints(settings) is None


def test_loop_takes_checkpoint_before_write(tmp_path, monkeypatch):
    """The loop snapshots the workdir before an executed write_file."""
    sys_paths = str(Path(__file__).parent)
    import sys

    if sys_paths not in sys.path:
        sys.path.insert(0, sys_paths)
    from fake_provider import FakeProvider, assistant_tool, assistant_text

    from reeve.approval import ApprovalGate, Mode
    from reeve.core.checkpoints import CheckpointManager
    from reeve.core.loop import AgentLoop
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage
    from reeve.tools import build_registry

    wd = tmp_path / "work"
    wd.mkdir()
    (wd / "seed.txt").write_text("было", encoding="utf-8")  # the snapshot needs content
    settings_store = tmp_path / "state" / "reeve.sqlite3"
    storage = Storage(settings_store)
    registry = build_registry()
    script = [
        assistant_tool("write_file", {"path": "inside.txt", "content": "новое"},
                       call_id="w1"),
        assistant_text("готово"),
    ]
    manager = CheckpointManager(store=tmp_path / "state" / "ckpt-store")
    loop = AgentLoop(
        provider=FakeProvider(script),
        registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt="Ты — Рив.",
        workdir=wd,
        checkpoints=manager,
    )
    result = loop.run("запиши файл")
    assert result.completed
    assert (wd / "inside.txt").read_text(encoding="utf-8") == "новое"
    rows = manager.list_checkpoints(wd)
    assert len(rows) == 1 and rows[0]["reason"].startswith("before write_file")
    # The write ledger names the agent's file: a later rollback tells it
    # from the owner's own hand edits.
    assert manager.agent_written(wd) == {"inside.txt"}
    storage.close()


def test_loop_no_checkpoint_for_reads(tmp_path, monkeypatch):
    """A read-only turn takes no snapshot."""
    import sys

    sys_path = str(Path(__file__).parent)
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    from fake_provider import FakeProvider, assistant_tool, assistant_text

    from reeve.approval import ApprovalGate, Mode
    from reeve.core.checkpoints import CheckpointManager
    from reeve.core.loop import AgentLoop
    from reeve.storage import Storage
    from reeve.tools import build_registry

    wd = tmp_path / "work"
    wd.mkdir()
    (wd / "exists.txt").write_text("есть", encoding="utf-8")
    storage = Storage(tmp_path / "state" / "reeve.sqlite3")
    registry = build_registry()
    script = [
        assistant_tool("read_file", {"path": "exists.txt"}, call_id="r1"),
        assistant_text("прочитал"),
    ]
    manager = CheckpointManager(store=tmp_path / "state" / "ckpt-store")
    loop = AgentLoop(
        provider=FakeProvider(script),
        registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt="Ты — Рив.",
        workdir=wd,
        checkpoints=manager,
    )
    assert loop.run("прочитай").completed
    assert manager.list_checkpoints(wd) == []
    storage.close()


def test_cli_list_and_rollback(tmp_path, monkeypatch):
    import reeve.cli as cli_mod
    from typer.testing import CliRunner

    wd = tmp_path / "proj"
    wd.mkdir()
    (wd / "a.txt").write_text("v1", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8"
    )
    cli_mod._resolve_skills_roots = lambda settings: [tmp_path / "skills"]
    runner = CliRunner()
    args = ["--config", str(config), "--workdir", str(wd)]

    r = runner.invoke(cli_mod.app, ["checkpoints", "list"] + args)
    assert r.exit_code == 0 and "Снимков" in r.output

    from reeve.core.checkpoints import CheckpointManager

    m = CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store")
    assert m.ensure_checkpoint(wd, "тест-снимок")
    (wd / "a.txt").write_text("испорчено", encoding="utf-8")

    r = runner.invoke(cli_mod.app, ["checkpoints", "list"] + args)
    assert "тест-снимок" in r.output
    h = m.list_checkpoints(wd)[0]["hash"]

    # Rollback without confirmation aborts.
    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", h] + args, input="n\n")
    assert r.exit_code != 0
    assert (wd / "a.txt").read_text(encoding="utf-8") == "испорчено"

    # With confirmation the content comes back.
    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", h] + args, input="y\n")
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"


# ------------------------------------------------------- rollback safety net


def test_pending_overwrite_names_only_what_changes(proj):
    """Changed and deleted files are listed; untouched and later ones are not."""
    wd, store = proj
    (wd / "b.txt").write_text("b1", encoding="utf-8")
    m = CheckpointManager(store=store)
    assert m.ensure_checkpoint(wd, "до")
    tip = m.list_checkpoints(wd)[0]["hash"]
    (wd / "a.txt").write_text("правка владельца", encoding="utf-8")  # changed
    (wd / "b.txt").unlink()                                           # deleted
    (wd / "later.txt").write_text("позже", encoding="utf-8")          # created after
    assert m.pending_overwrite(wd, tip) == ["a.txt", "b.txt"]
    assert m.pending_overwrite(wd, "deadbeef") is None  # git could not tell


def test_snapshot_before_restore_makes_the_rollback_undoable(proj):
    wd, store = proj
    m = CheckpointManager(store=store)
    m.ensure_checkpoint(wd, "до")
    first = m.list_checkpoints(wd)[0]["hash"]
    (wd / "a.txt").write_text("правка владельца", encoding="utf-8")

    back_to = m.snapshot_before_restore(wd, first)
    assert back_to and back_to != first
    assert m.restore(wd, first)["ok"]
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"
    # The way back: the owner's edit was never lost.
    assert m.restore(wd, back_to)["ok"]
    assert (wd / "a.txt").read_text(encoding="utf-8") == "правка владельца"


def test_agent_ledger_separates_agent_writes_from_the_owners(proj):
    wd, store = proj
    (wd / "notes.txt").write_text("v1", encoding="utf-8")
    m = CheckpointManager(store=store)
    assert m.ensure_checkpoint(wd, "до")
    first = m.list_checkpoints(wd)[0]["hash"]
    m.note_agent_write(wd, "a.txt")            # the agent wrote this one
    m.note_agent_write(wd, wd / "a.txt")       # absolute form: the same file
    m.note_agent_write(wd, "../outside.txt")   # not this project's: ignored
    assert m.agent_written(wd) == {"a.txt"}
    assert CheckpointManager(store=store).agent_written(wd) == {"a.txt"}  # durable

    (wd / "a.txt").write_text("агент", encoding="utf-8")
    (wd / "notes.txt").write_text("правка владельца", encoding="utf-8")
    pending = m.pending_overwrite(wd, first)
    assert pending == ["a.txt", "notes.txt"]
    only = [name for name in pending if name in m.agent_written(wd)]
    assert m.restore(wd, first, only=only)["ok"]
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"  # the agent's file: back
    assert (wd / "notes.txt").read_text(encoding="utf-8") == "правка владельца"  # kept


def _cli_project(tmp_path):
    import reeve.cli as cli_mod
    from typer.testing import CliRunner

    wd = tmp_path / "proj"
    wd.mkdir()
    (wd / "a.txt").write_text("v1", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8"
    )
    cli_mod._resolve_skills_roots = lambda settings: [tmp_path / "skills"]
    return wd, ["--config", str(config), "--workdir", str(wd)], CliRunner()


def test_cli_rollback_names_the_owners_edits_and_the_way_back(tmp_path):
    """Before the question the owner reads which files the agent never
    wrote; after it the rollback itself has a way back."""
    import reeve.cli as cli_mod
    from reeve.core.checkpoints import CheckpointManager

    wd, args, runner = _cli_project(tmp_path)
    m = CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store")
    assert m.ensure_checkpoint(wd, "тест-снимок")
    first = m.list_checkpoints(wd)[0]["hash"]
    (wd / "a.txt").write_text("правка владельца", encoding="utf-8")  # not in the ledger

    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", first] + args, input="n\n")
    assert "агент не писал" in r.output and "a.txt" in r.output
    assert "Будет перезаписано или возвращено файлов: 1." in r.output

    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", first] + args, input="y\n")
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"
    assert "Откат обратим" in r.output
    back = m.list_checkpoints(wd)[0]["hash"]  # the safety snapshot is the newest
    assert back[:12] in r.output

    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", back] + args, input="y\n")
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "правка владельца"


def test_cli_rollback_agent_only_keeps_the_owners_edits(tmp_path):
    import reeve.cli as cli_mod
    from reeve.core.checkpoints import CheckpointManager

    wd, args, runner = _cli_project(tmp_path)
    (wd / "notes.txt").write_text("v1", encoding="utf-8")
    m = CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store")
    assert m.ensure_checkpoint(wd, "до")
    first = m.list_checkpoints(wd)[0]["hash"]
    m.note_agent_write(wd, "a.txt")
    (wd / "a.txt").write_text("агент", encoding="utf-8")
    (wd / "notes.txt").write_text("правка владельца", encoding="utf-8")

    r = runner.invoke(
        cli_mod.app, ["checkpoints", "rollback", "--hash", first, "--agent-only"] + args, input="y\n"
    )
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"
    assert (wd / "notes.txt").read_text(encoding="utf-8") == "правка владельца"


def test_cli_rollback_accepts_a_list_number(tmp_path, monkeypatch):
    """A number is a position in the CURRENT list (the order `list` prints,
    newest first; a rollback prepends its safety snapshot and the numbers
    shift). A hash keeps naming the same snapshot forever."""
    import reeve.cli as cli_mod
    from typer.testing import CliRunner

    wd = tmp_path / "proj"
    wd.mkdir()
    (wd / "a.txt").write_text("v1", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8"
    )
    cli_mod._resolve_skills_roots = lambda settings: [tmp_path / "skills"]
    runner = CliRunner()
    args = ["--config", str(config), "--workdir", str(wd)]

    from reeve.core.checkpoints import CheckpointManager

    m = CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store")
    m.ensure_checkpoint(wd, "старый")
    (wd / "a.txt").write_text("v2", encoding="utf-8")
    # A fresh manager: one snapshots once per instance per workdir — the
    # loop builds a new one each turn, the test mirrors that.
    CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store").ensure_checkpoint(
        wd, "новый"
    )

    def number_of(reason: str) -> str:
        rows = m.list_checkpoints(wd)
        return str([r["reason"] for r in rows].index(reason) + 1)

    rows = m.list_checkpoints(wd)
    assert [r["reason"] for r in rows] == ["новый", "старый"]  # newest first

    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", number_of("новый")] + args, input="y\n")
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v2"

    (wd / "a.txt").write_text("v3", encoding="utf-8")
    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", number_of("старый")] + args, input="y\n")
    assert r.exit_code == 0, r.output
    assert (wd / "a.txt").read_text(encoding="utf-8") == "v1"

    r = runner.invoke(cli_mod.app, ["checkpoints", "rollback", "--hash", "99"] + args)
    assert r.exit_code != 0
    assert "Номера 99 нет" in r.output


def test_single_file_restore_keeps_binary_bytes(tmp_path):
    """A blob is written back as bytes: a PNG-ish file survives the round trip
    with CRLF and NUL intact (text mode mangled both)."""
    import reeve.cli as cli_mod  # noqa: F401 — same config dance as the CLI tests

    wd = tmp_path / "proj"
    wd.mkdir()
    payload = b"\x89PNG\r\n\x1a\n\x00\x00 binary tail"
    (wd / "картинка.bin").write_bytes(payload)
    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8"
    )
    from reeve.core.checkpoints import CheckpointManager

    m = CheckpointManager(store=tmp_path / "state" / "checkpoints" / "store")
    m.ensure_checkpoint(wd, "до порчи")
    (wd / "картинка.bin").write_bytes("\u0438\u0441\u043f\u043e\u0440\u0447\u0435\u043d\u043e".encode("utf-8"))
    result = m.restore(wd, m.list_checkpoints(wd)[0]["hash"], path="картинка.bin")
    assert result["ok"] is True, result
    assert (wd / "картинка.bin").read_bytes() == payload
