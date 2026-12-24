"""Shared pytest setup: layer markers assigned per test module.

Explicit markers on a test always win — the automatic file mapping is
only applied to tests without any layer marker. Layer rules are
documented in TESTING.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest

LAYERS = {"unit", "integration", "e2e", "acceptance", "property"}


@pytest.fixture(autouse=True)
def _isolated_state_home(tmp_path, monkeypatch):
    """Tests never touch the real state home.

    Any Settings built with a bare Config() resolves its storage to
    XDG_STATE_HOME — without this fixture a loop run inside a test
    would create sessions in the owner's real database.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))

# Default layer per test module; mixed modules mark exceptions explicitly.
_FILE_MARKERS = {
    "test_loop.py": "integration",
    "test_cli.py": "e2e",
    "test_properties.py": "property",
}


def pytest_collection_modifyitems(config, items):
    for item in items:
        if any(marker.name in LAYERS for marker in item.iter_markers()):
            continue
        filename = Path(item.path).name
        item.add_marker(getattr(pytest.mark, _FILE_MARKERS.get(filename, "unit")))
