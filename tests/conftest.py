"""Shared pytest setup: layer markers assigned per test module.

Explicit markers on a test always win — the automatic file mapping is
only applied to tests without any layer marker. Layer rules are
documented in TESTING.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest

LAYERS = {"unit", "integration", "e2e", "acceptance", "property"}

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
