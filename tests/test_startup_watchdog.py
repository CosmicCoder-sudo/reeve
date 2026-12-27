"""Startup watchdog: a serve that wedges before its loop runs says where,
dumps the threads and exits for a respawn; honest progress moves the
deadline, and a live startup disarms it."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.core import startup_watchdog as sw  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("REEVE_STARTUP_WATCHDOG", raising=False)
    monkeypatch.delenv("REEVE_STARTUP_WATCHDOG_TIMEOUT_S", raising=False)
    sw.disarm()
    yield
    sw.disarm()


def test_arm_with_a_deadline_fires_when_nothing_moves():
    monkey_budget = 0.3
    monkeypatch_budget(monkey_budget)
    fired: list[str] = []
    sw.arm("запуск", on_fire=fired.append)
    time.sleep(0.7)
    assert fired == ["запуск"]


def monkeypatch_budget(seconds: float):
    import os

    os.environ["REEVE_STARTUP_WATCHDOG_TIMEOUT_S"] = str(seconds)


def test_progress_moves_the_deadline(monkeypatch):
    monkeypatch_budget(0.5)
    fired: list[str] = []
    sw.arm("фаза один", on_fire=fired.append)
    deadline = time.monotonic() + 0.4
    while time.monotonic() < deadline:
        sw.progress("фаза два")
        time.sleep(0.1)
    sw.disarm()
    assert fired == []  # a startup that reports honestly is not killed


def test_disarm_stops_the_watch(monkeypatch):
    monkeypatch_budget(0.2)
    fired: list[str] = []
    sw.arm("старт", on_fire=fired.append)
    sw.disarm()
    time.sleep(0.5)
    assert fired == []


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG", "0")
    monkeypatch_budget(0.2)
    fired: list[str] = []
    sw.arm("старт", on_fire=fired.append)
    time.sleep(0.4)
    assert fired == []


def test_extensions_are_capped(monkeypatch):
    monkeypatch_budget(0.3)
    fired: list[str] = []
    sw.arm("старт", on_fire=fired.append)
    # Past the cap the deadline stops moving: a forever-progressing start is a wedge.
    for _ in range(sw._MAX_EXTENSIONS + 5):
        sw.progress("вечная фаза")
        time.sleep(0.005)
    time.sleep(0.5)
    sw.disarm()
    assert fired == ["вечная фаза"]


def test_the_default_budget_reads_from_env(monkeypatch):
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG_TIMEOUT_S", "300")
    assert sw.budget() == 300.0
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG_TIMEOUT_S", "мусор")
    assert sw.budget() == sw.DEFAULT_TIMEOUT_SECONDS


@pytest.fixture()
def configured(tmp_path, monkeypatch):
    """A folder with config.toml + .env; the environment is clean."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=test-key\nREEVE_BASE_URL=https://api.test/v1\nREEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    return tmp_path


def test_serve_arms_early_and_disarms_before_the_loop(configured, monkeypatch):
    """The wiring: arm precedes everything, disarm precedes serve_forever."""
    import reeve.cli as cli
    import reeve.server as server_mod
    from typer.testing import CliRunner

    calls: list[str] = []
    monkeypatch.setattr(sw, "arm", lambda phase="start", **k: calls.append("arm"))
    monkeypatch.setattr(sw, "progress", lambda phase: calls.append(f"progress:{phase}"))
    monkeypatch.setattr(sw, "disarm", lambda: calls.append("disarm"))
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG", "0")  # the real thread stays off

    class StubServer:
        server_address = ("127.0.0.1", 59999)

        def serve_forever(self):
            calls.append("loop")

        def server_close(self):
            pass

    monkeypatch.setattr(server_mod, "serve", lambda settings, host=None, port=None: StubServer())
    # The port probe must see the port as free regardless of a real serve running here.
    import socket as _socket

    real_connect = _socket.socket.connect
    monkeypatch.setattr(
        _socket.socket, "connect",
        lambda self, addr: (_ for _ in ()).throw(ConnectionRefusedError("тест")),
    )
    del real_connect
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, result.output
    assert calls[0] == "arm"
    assert calls.index("disarm") < calls.index("loop")
    assert any(name.startswith("progress:") for name in calls)


def test_schedule_arms_and_disarms_before_the_tick_loop(tmp_path, monkeypatch):
    """The scheduler daemon gets the same window: arm first, disarm before the loop."""
    import reeve.cli as cli
    from typer.testing import CliRunner

    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=test-key\nREEVE_BASE_URL=https://api.test/v1\nREEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    calls: list[str] = []
    monkeypatch.setattr(sw, "arm", lambda phase="start", **k: calls.append("arm"))
    monkeypatch.setattr(sw, "progress", lambda phase: calls.append(f"progress:{phase}"))
    monkeypatch.setattr(sw, "disarm", lambda: calls.append("disarm"))
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG", "0")  # no real thread
    result = CliRunner().invoke(cli.app, ["schedule", "--once"])
    assert result.exit_code == 0, result.output
    assert calls[0] == "arm"
    assert calls[-1] == "disarm"  # released before the tick loop; the tick itself ran (exit 0)


def test_telegram_arms_first_even_when_not_configured(tmp_path, monkeypatch):
    import reeve.cli as cli
    from typer.testing import CliRunner

    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL",
                 "REEVE_TELEGRAM_BOT_TOKEN", "REEVE_FALLBACK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=test-key\nREEVE_BASE_URL=https://api.test/v1\nREEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    calls: list[str] = []
    monkeypatch.setattr(sw, "arm", lambda phase="start", **k: calls.append("arm"))
    monkeypatch.setattr(sw, "disarm", lambda: calls.append("disarm"))
    monkeypatch.setenv("REEVE_STARTUP_WATCHDOG", "0")
    result = CliRunner().invoke(cli.app, ["telegram"])
    assert result.exit_code != 0  # honestly not configured
    assert calls == ["arm", "disarm"]  # armed first; the honest exit releases the window
