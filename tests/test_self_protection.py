"""Runtime self-protection: the environment the agent itself runs from
(interpreter, venv, secrets, storage) refuses writes and destructive
shell shapes — a floor under the guard that no confirmation lifts.
Other projects and environments stay freely manageable."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.core.self_protection import (  # noqa: E402
    command_refusal,
    is_protected,
    register_protected,
    write_refusal,
)
from reeve.tools import build_registry  # noqa: E402


def run_tool(name, args, workdir):
    return build_registry().execute(name, args, workdir)


@pytest.fixture()
def runtime_paths():
    """The real protection set of THIS test run (the .venv pytest lives in)."""
    return [Path(sys.executable).resolve(), Path(sys.prefix).resolve()]


def test_the_running_interpreter_and_venv_are_protected(runtime_paths):
    for path in runtime_paths:
        assert is_protected(path)
    assert is_protected(Path(sys.prefix) / "lib" / "anything.py")
    assert is_protected(str(Path(sys.prefix) / "bin" / "python"))


def test_the_outside_world_is_not_protected(tmp_path):
    assert not is_protected(tmp_path / "файл.txt")
    other_venv = tmp_path / "другой-проект" / ".venv"
    other_venv.mkdir(parents=True)
    assert not is_protected(other_venv / "bin" / "python")  # other environments are free


def test_registered_paths_are_protected(tmp_path):
    secrets = tmp_path / ".env"
    register_protected(secrets)
    assert is_protected(secrets)
    assert is_protected("~/несуществующее-место/.env") is False
    # Relative and symlinked spellings compare equal to the registered one.
    assert is_protected(tmp_path / "." / ".env")


def test_file_tools_refuse_protected_paths(tmp_path):
    inside = Path(sys.prefix) / "reeve-probe.txt"
    write_out = run_tool("write_file", {"path": str(inside), "content": "x"}, tmp_path)
    assert write_out.startswith("Ошибка: путь")
    assert "исполняющей среды" in write_out
    assert not inside.exists()  # nothing was written

    target = Path(sys.prefix) / "reeve-probe.py"
    target.write_text("value = 1\n", encoding="utf-8")
    edit_out = run_tool("edit_file", {"path": str(target), "old_string": "value", "new_string": "x = 1"}, tmp_path)
    assert edit_out.startswith("Ошибка: путь")
    assert target.read_text(encoding="utf-8") == "value = 1\n"  # untouched
    target.unlink()


def test_other_projects_stay_writable(tmp_path):
    out = run_tool("write_file", {"path": str(tmp_path / "заметка.txt"), "content": "ок"}, tmp_path)
    assert out.startswith("Записано")


def test_shell_deleting_the_venv_is_refused(tmp_path):
    venv = Path(sys.prefix).resolve()
    for command in (
        f"rm -rf {venv}",
        f"rm -rf '{venv}'",
        f"cd /tmp && rm -rf {venv}/bin && echo done",
        f"unlink {venv}/pyvenv.cfg",
        f"dd if=/dev/zero of={venv}/pyvenv.cfg bs=1 count=1",
        f"echo x > {venv}/pyvenv.cfg",
        "find . -name '*.pyc' -delete && rm -rf {venv}".format(venv=venv),
    ):
        refusal = command_refusal(command, tmp_path)
        assert refusal is not None, command
        assert "исполняющей среды" in refusal


def test_shell_deleting_the_venv_by_relative_spelling(tmp_path, monkeypatch):
    """Working on the reeve checkout itself: the venv is one dot away."""
    repo = Path(sys.prefix).parent  # .../reeve (the venv's parent, as a stand-in checkout)
    refusal = command_refusal("rm -rf .venv", repo)
    if (repo / ".venv").resolve() == Path(sys.prefix).resolve():
        assert refusal is not None
    else:  # the layout differs: nothing to assert beyond "no crash"
        assert refusal is None or "исполняющей среды" in refusal


def test_innocent_venv_usage_still_runs(tmp_path):
    venv = Path(sys.prefix).resolve()
    for command in (
        f"{venv}/bin/pip install requests",
        "source .venv/bin/activate && rm -rf build/",
        f"grep -r python {venv}/lib > /dev/null",
        "rm -rf build/ dist/",
        "git status",
    ):
        assert command_refusal(command, tmp_path) is None, command


def test_deletion_in_another_segment_does_not_condemn_venv_usage(tmp_path):
    venv = Path(sys.prefix).resolve()
    command = f"{venv}/bin/pip install requests && rm -rf build/"
    assert command_refusal(command, tmp_path) is None


def test_the_floor_has_no_off_switch(tmp_path):
    """A confirmed interactive action is refused the same way: the refusal
    lives in the tool, past any guard verdict."""
    from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

    from reeve.approval import ApprovalGate, Mode  # noqa: E402
    from reeve.core.loop import AgentLoop  # noqa: E402
    from reeve.core.prompt import build_system_prompt  # noqa: E402
    from reeve.storage import Storage  # noqa: E402

    target = Path(sys.prefix) / "reeve-probe.txt"
    registry = build_registry()
    provider = FakeProvider([
        assistant_tool("write_file", {"path": str(target), "content": "привет"}),
        assistant_text("готово"),
    ])
    loop = AgentLoop(
        provider=provider, registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),  # the owner confirms everything
        storage=Storage(tmp_path / "t.sqlite3"), system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    result = loop.run("запиши привет в файл")
    assert result.completed is True  # the turn finished — the tool answered, not crashed
    tool_messages = [m.content or "" for m in loop._transcript if m.role == "tool"]
    assert tool_messages and tool_messages[0].startswith("Ошибка: путь")
    assert not target.exists()


def test_registered_storage_side_files_are_protected(tmp_path):
    for suffix in ("-wal", "-shm"):
        register_protected(tmp_path / f"base.sqlite3{suffix}")
        assert is_protected(tmp_path / f"base.sqlite3{suffix}")


def test_the_venv_base_interpreter_is_protected():
    """pyvenv.cfg's home — the interpreter the venv was built on."""
    cfg = Path(sys.prefix) / "pyvenv.cfg"
    if not cfg.is_file():
        pytest.skip("не venv-окружение")
    home = ""
    for line in cfg.read_text(encoding="utf-8").splitlines():
        if line.lower().startswith("home"):
            home = line.split("=", 1)[1].strip()
            break
    assert home and is_protected(home)
