"""Owner-death supervisor: spawned children never outlive the agent.

Reeve spawns kanban workers, background commands and the code kernel
detached (`start_new_session=True`); if the agent process dies, nothing
reaps them — an orphaned kanban worker keeps burning API tokens for
hours. The mechanic (a bigger engine's layer-4 supervision): one tiny
`sh` per child holds a pipe. EOF on the pipe means the parent is dead —
ANY death, including SIGKILL and OOM — and the supervisor SIGTERMs the
registered process groups, waits 3 s, SIGKILLs whatever is left.

The parent registers the child's pgid over the same pipe (a line per
group). The supervisor is deliberately trivial shell: no runtime deps,
readable in a ps listing, and it exits by itself 30 s after the last
registration when the parent is healthy and gone quiet.
"""

from __future__ import annotations

import subprocess

SUPERVISOR_SH = r"""
# Owner-death supervisor: hold the pipe; EOF (parent dead) reaps children.
# Input lines: "reg <pgid>" | "unreg <pgid>". Idle exit after 30s of silence.
groups=""
last=$(date +%s)
while IFS= read -r -t 30 line; do
  case "$line" in
    reg\ *) groups="$groups ${line#reg }" ;;
    unreg\ *) groups="${groups// ${line#unreg }/}" ;;
  esac
  last=$(date +%s)
done
for g in $groups; do
  kill -TERM -- -"$g" 2>/dev/null
done
sleep 3
for g in $groups; do
  kill -KILL -- -"$g" 2>/dev/null
done
"""


class ChildSupervisor:
    """One supervisor process per supervised child.

    Usage: create before spawning the child, pass `preexec_register`
    nothing — instead spawn the child into its own session, then call
    `register(pgid)` with the child's process group. When the agent
    dies, the supervisor's stdin pipe closes and the group is reaped.
    `dispose()` unregisters when the child finished normally.
    """

    def __init__(self) -> None:
        # Скрипт на bash-диалекте (`read -t`, `${var//}`): под dash
        # (ubuntu /bin/sh) `read -t` не существует — супервизор умирал,
        # не прочитав ни одной регистрации.
        self._proc = subprocess.Popen(
            ["bash", "-c", SUPERVISOR_SH],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def register(self, pgid: int) -> None:
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.write(f"reg {pgid}\n".encode())
                self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass  # a dead supervisor cannot supervise — the child is on its own

    def unregister(self, pgid: int) -> None:
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.write(f"unreg {pgid}\n".encode())
                self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def dispose(self) -> None:
        """The child finished normally: close the pipe (supervisor exits
        after its idle timeout, having nothing registered)."""
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._proc.kill()
