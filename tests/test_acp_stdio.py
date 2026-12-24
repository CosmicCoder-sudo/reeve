"""The stdio loop must process the editor's permission reply WHILE a
turn runs — a serial reader deadlocks on its own permission card."""

from __future__ import annotations

import json
import os
import select
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_tool, assistant_text  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.acp import run_acp_stdio  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402


def test_stdio_answers_permission_during_turn(tmp_path, monkeypatch):
    """session/prompt runs off the reader thread: the card reply arrives
    mid-turn, allow_once executes the tool, the turn completes.

    The card is a write OUTSIDE the workdir (inside is guard-free)."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    outside = tmp_path / "card-test.txt"
    script = [
        assistant_tool("write_file", {"path": str(outside), "content": "разрешено"},
                       call_id="w1"),
        assistant_text("готово"),
    ]
    providers = iter([FakeProvider(script), FakeProvider(script)])

    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    settings = Settings(config=config, config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))

    r1, w1 = os.pipe()  # we write; run_acp_stdio reads
    r2, w2 = os.pipe()  # run_acp_stdio writes; we read
    stdin_r = open(r1, "r", encoding="utf-8")
    stdin_w = open(w1, "w", encoding="utf-8", buffering=1)
    out_r = open(r2, "r", encoding="utf-8")
    out_w = open(w2, "w", encoding="utf-8", buffering=1)

    old_stdin, old_stdout = sys.stdin, sys.stdout

    class _Stdout:
        """Forward the worker's prints into the pipe we read."""

        def write(self, text):
            out_w.write(text)
            out_w.flush()
            return len(text)

        def flush(self):
            out_w.flush()

    def send(msg: dict) -> None:
        stdin_w.write(json.dumps(msg) + "\n")
        stdin_w.flush()

    def read_until(pred, deadline_s=30):
        """Non-blocking read loop: never blocks past the deadline."""
        end = time.time() + deadline_s
        lines: list[dict] = []
        while time.time() < end:
            ready, _, _ = select.select([out_r], [], [], 0.5)
            if not ready:
                continue
            line = out_r.readline()
            if not line:
                break
            m = json.loads(line.strip())
            lines.append(m)
            if pred(m):
                return m, lines
        return None, lines

    def run_worker():
        sys.stdin = stdin_r
        sys.stdout = _Stdout()
        try:
            run_acp_stdio(settings)
        finally:
            sys.stdin, sys.stdout = old_stdin, old_stdout

    worker = threading.Thread(target=run_worker, daemon=True)
    worker.start()
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        init, _ = read_until(lambda m: m.get("id") == 1)
        assert init is not None, "no initialize reply"

        send({"jsonrpc": "2.0", "id": 2, "method": "session/new",
              "params": {"cwd": str(workdir)}})
        new, _ = read_until(lambda m: m.get("id") == 2)
        sid = new["result"]["sessionId"]

        # The turn starts and must open a permission card.
        send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
              "params": {"sessionId": sid,
                         "prompt": [{"type": "text", "text": "запиши файл"}]}})
        card, lines = read_until(lambda m: m.get("method") == "session/request_permission", 30)
        assert card is not None, f"no card; tail={lines[-3:]}"
        assert card["id"] != 3  # a distinct outgoing request

        # The editor answers WHILE the turn is blocked on the card —
        # only a worker-thread prompt makes this reachable.
        send({"jsonrpc": "2.0", "id": card["id"],
              "result": {"outcome": {"outcome": "selection", "optionId": "allow_once"}}})

        final, lines2 = read_until(lambda m: m.get("id") == 3, 30)
        assert final is not None, f"prompt never finished; tail={lines2[-3:]}"
        assert final["result"]["stopReason"] == "end_turn", final
        # allow_once really executed the tool.
        assert outside.read_text(encoding="utf-8") == "разрешено"
    finally:
        stdin_w.close()
        worker.join(timeout=35)
