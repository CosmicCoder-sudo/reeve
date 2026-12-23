"""systemd transient cgroup scope for spawned children.

A memory-heavy child (a build, a runaway script) lives in the agent's
own cgroup by default: it can push the whole agent past MemoryMax and
systemd-oomd kills the entire agent mid-turn. Launching background
children under `systemd-run --user --scope` moves each into its own
cgroup — the child dies alone.

Availability is probed once and cached: the binary may exist while the
user D-Bus is absent (containers, some CI), so the probe runs a real
trivial scope and remembers the outcome.
"""

from __future__ import annotations

import shutil
import subprocess

_PROBE_COMMAND = ("systemd-run", "--user", "--scope", "--quiet", "true")
_probe_result: bool | None = None


def systemd_scope_available() -> bool:
    """Can this machine run children in a transient user scope?"""
    global _probe_result
    if _probe_result is None:
        if shutil.which("systemd-run") is None:
            _probe_result = False
        else:
            try:
                _probe_result = (
                    subprocess.run(
                        list(_PROBE_COMMAND),
                        capture_output=True,
                        timeout=5,
                        check=False,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.TimeoutExpired):
                _probe_result = False
    return _probe_result


def scoped_command(command: str) -> str:
    """Wrap a shell command line in a transient scope when available."""
    if systemd_scope_available():
        return f"systemd-run --user --scope --quiet {command}"
    return command
