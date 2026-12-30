"""Terminal continuity: shell snapshot (cd/export), spill tee, and the
background-process crash checkpoint."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.tools.processes import (  # noqa: E402
    build_process_tools,
    collect_notices,
)


@pytest.fixture()
def tools(tmp_path):
    box: dict = {"procs": {}}
    start, poll, kill = build_process_tools(tmp_path / "logs", box)
    return start, poll, kill, box, tmp_path / "logs"


# ------------------------------------------------------------ shell snapshot


def test_cwd_persists_across_calls(tmp_path):
    """cd in one call carries into the next (the session snapshot).

    Var names are ASCII: /bin/sh is dash on many systems — POSIX
    identifiers only (a cyrillic export is rejected by the shell)."""
    import reeve.tools.terminal as term

    workdir = tmp_path / "проект"
    (workdir / "подпапка").mkdir(parents=True)
    term._run_command_run({"command": "cd подпапка && export MARK=checkmark"}, workdir)
    result = term._run_command_run({"command": "pwd && echo $MARK"}, workdir)
    assert str(workdir / "подпапка") in result
    assert "checkmark" in result  # the export persisted too


def test_env_snapshot_excludes_secret_names(tmp_path):
    import reeve.tools.terminal as term

    workdir = tmp_path / "proj"
    workdir.mkdir()
    def fake_run(command, **kwargs):
        class R:
            returncode = 0
            stdout = (
                "export SAFE_VAR=1\n"
                "export MY_API_TOKEN=secret-value\n"
                "export DB_PASSWORD=hunter2\n"
            )
            stderr = ""
        return R()
    original = term.subprocess.run
    term.subprocess.run = fake_run
    try:
        term._update_env_snapshot(workdir)
    finally:
        term.subprocess.run = original
    text = term._env_snapshot_path(workdir).read_text(encoding="utf-8")
    assert "SAFE_VAR" in text
    assert "TOKEN" not in text and "PASSWORD" not in text  # secrets stay off disk


# ------------------------------------------------------------- spill tee


def test_truncated_output_spills_full_text(tmp_path):
    import reeve.tools.terminal as term

    workdir = tmp_path / "proj"
    workdir.mkdir()
    big = " строка вывода" * 2000  # ~28k chars > 4000 cap

    def fake_run(command, **kwargs):
        class R:
            returncode = 0
            stdout = big
            stderr = ""
        return R()

    original = term.subprocess.run
    term.subprocess.run = fake_run
    try:
        result = term._run_command_run({"command": "книга"}, workdir)
    finally:
        term.subprocess.run = original
    assert "полный вывод" in result
    spill_files = list((workdir / ".reeve-shell" / "spill").glob("out-*.txt"))
    assert spill_files and big.strip() in spill_files[0].read_text(encoding="utf-8")
    # The tool result shows head and tail, bounded:
    assert len(result) < len(big) // 2


# ------------------------------------------------- background checkpoint


def test_checkpoint_adopts_alive_process(tmp_path):
    """A process running when the agent died is adopted on the next boot."""
    import subprocess as sp

    box_old: dict = {"procs": {}}
    start_old, _poll_old, _kill_old, logs_dir_unused = None, None, None, None
    logs = tmp_path / "logs"
    logs.mkdir()
    child = sp.Popen(["sleep", "30"], start_new_session=True,
                     stdout=open(logs / "ff01.log", "w"))
    from reeve.core.process_id import identity

    ident = identity(child.pid)
    checkpoint = {"procs": [{"handle": "ff01", "pid": child.pid,
                             "start_time": ident.start_time,
                             "command": "sleep 30"}]}
    (logs / "checkpoint.json").write_text(json.dumps({"procs": checkpoint["procs"]}), encoding="utf-8")

    box: dict = {"procs": {}}
    build_process_tools(logs, box)  # boot adopts
    assert "ff01" in box["procs"], "живой процесс должен быть усыновлён"
    entry = box["procs"]["ff01"]
    assert entry["proc"].poll() is None  # alive via the identity probe
    child.kill(); child.wait()


def test_dead_checkpoint_process_leaves_receipt(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "ee02.log").write_text("логи умершего процесса\nстрока 2", encoding="utf-8")
    checkpoint = {"procs": [{"handle": "ee02", "pid": 999999999,
                             "start_time": "1", "command": "make build"}]}
    (logs / "checkpoint.json").write_text(json.dumps({"procs": checkpoint["procs"]}), encoding="utf-8")
    box: dict = {"procs": {}}
    build_process_tools(logs, box)
    assert "ee02" not in box["procs"]  # dead — no adoption
    receipt = (logs / "ee02.receipt.txt").read_text(encoding="utf-8")
    assert "завершился, пока агент был неактивен" in receipt
    assert "логи умершего процесса" in receipt


# ------------------------------------------------------------ approval text


def test_approval_carries_the_whole_command():
    """The owner approves the exact text that will run: no prefix."""
    from reeve.approval import ApprovalGate, Mode
    from reeve.tools.terminal import _run_command_approval

    command = "printf '%s' " + "x" * 700 + " ; echo хвост-команды"
    need = _run_command_approval({"command": command}, Path("."))
    assert need is not None and need.description == f"выполнить: {command}"

    seen: list[str] = []
    gate = ApprovalGate(Mode.INTERACTIVE, confirm=lambda question: seen.append(question) or False)
    gate.check(need)
    assert "хвост-команды" in seen[0] and len(seen[0]) > 700
