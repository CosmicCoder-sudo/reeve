"""Process safety pack tests: pid identity, orphan supervisor, cgroup scope."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from reeve.core.cgroup_scope import scoped_command, systemd_scope_available
from reeve.core.process_id import identity, is_alive, pid_is_ours  # noqa: E402
from reeve.core.supervisor import ChildSupervisor  # noqa: E402


def test_kernel_start_field_roundtrip():
    """kernel_start_time returns field 22 verbatim (no parse corruption)."""
    from reeve.core.process_id import kernel_start_time

    stat = Path(f"/proc/{os.getpid()}/stat").read_bytes().decode()
    expected = stat.rpartition(")")[2].split()[19]
    assert kernel_start_time(os.getpid()) == expected


def test_identity_refuses_recycled_pid(tmp_path):
    """A dead process reports None; a live one reports a stable start time."""
    proc = subprocess.Popen(["sleep", "30"])
    ident = identity(proc.pid)
    assert ident is not None
    assert pid_is_ours(proc.pid, ident.start_time) is True
    proc.kill()
    proc.wait()
    # After death (or pid reuse) the recorded pair no longer validates.
    time.sleep(0.05)
    assert pid_is_ours(proc.pid, ident.start_time) is False or identity(proc.pid) is None
    assert identity(proc.pid) is None or is_alive(proc.pid) is False


def test_kernel_start_field_roundtrip():
    """kernel_start_time returns field 22 verbatim (no parse corruption)."""
    from reeve.core.process_id import kernel_start_time

    stat = Path(f"/proc/{os.getpid()}/stat").read_bytes().decode()
    expected = stat.rpartition(")")[2].split()[19]
    assert kernel_start_time(os.getpid()) == expected


def test_is_alive_excludes_zombies():
    assert is_alive(os.getpid()) is True
    proc = subprocess.Popen(["true"])
    proc.wait()
    deadline = time.monotonic() + 2
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert is_alive(proc.pid) is False


def test_supervisor_reaps_child_after_parent_death(tmp_path):
    """EOF on the supervisor's pipe (agent killed) reaps the registered child."""
    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    supervisor = ChildSupervisor()
    supervisor.register(child.pid)
    # The "agent" dies: the supervisor's stdin pipe closes.
    supervisor.dispose()
    # The supervisor gives the child 3 s of SIGTERM grace, then SIGKILL.
    # CI runners start interpreters slowly — 8 s was not enough there.
    deadline = time.monotonic() + 25
    reaped = False
    while time.monotonic() < deadline:
        if not is_alive(child.pid):
            reaped = True
            break
        time.sleep(0.2)
    assert reaped, "сирота пережила смерть родителя"


def test_supervisor_unregister_leaves_child_alive(tmp_path):
    child = subprocess.Popen(["sleep", "5"], start_new_session=True)
    supervisor = ChildSupervisor()
    supervisor.register(child.pid)
    supervisor.unregister(child.pid)
    supervisor.dispose()
    time.sleep(0.5)
    assert is_alive(child.pid) is True  # unregistered — not reaped
    child.kill()
    child.wait()


def test_scoped_command_and_probe():
    available = systemd_scope_available()
    line = scoped_command("echo привет")
    if available:
        assert line.startswith("systemd-run --user --scope --quiet ")
    else:
        assert line == "echo привет"
    # The probe is cached — repeated calls are stable.
    assert systemd_scope_available() is available
