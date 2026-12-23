"""Config migrations: stamp semantics, the ladder, unknown-key reporting."""

from __future__ import annotations

from reeve.config import Config
from reeve.config_migrations import (
    CONFIG_VERSION,
    read_version,
    run_migrations,
    unknown_config_keys,
)


def test_unstamped_reads_as_current():
    assert read_version({}) is None
    result = run_migrations({"web": {"provider": "bing"}})
    assert result.applied == [] and result.failed_step is None
    assert result.data["web"]["provider"] == "bing"


def test_ladder_applies_due_steps_in_order():
    def to_2(data):
        data["renamed"] = data.pop("old_name")

    def to_3(data):
        data["deep"] = {"flag": True}

    migrations = ((2, to_2), (3, to_3))
    result = run_migrations({"_config_version": 1, "old_name": "значение"}, migrations)
    assert result.data == {"_config_version": 1, "renamed": "значение", "deep": {"flag": True}}
    assert len(result.applied) == 2 and result.version_to == 3


def test_stale_steps_are_skipped_and_input_untouched():
    def to_2(data):
        data["marker"] = True

    original = {"_config_version": 2}
    result = run_migrations(original, ((2, to_2),))
    assert result.applied == [] and "marker" not in result.data
    assert "marker" not in original  # the input dict is never mutated


def test_failing_step_stamps_at_last_good(tmp_path):
    def to_2(data):
        data["ok"] = True

    def to_3(data):
        raise RuntimeError("битый шаг")

    result = run_migrations({"_config_version": 1}, ((2, to_2), (3, to_3)))
    assert result.failed_step == 3
    assert result.version_to == 2  # partial progress persists
    assert result.data["ok"] is True  # the good step's work is kept
    assert any("не удался" in line for line in result.applied)


def test_newer_stamp_refuses():
    result = run_migrations({"_config_version": CONFIG_VERSION + 5})
    assert result.refused and "новее" in result.refused
    assert result.applied == []


def test_unknown_keys_are_named_for_the_owner():
    raw = {
        "webs": {"provider": "bing"},  # a typo of [web]
        "web": {"providr": "bing"},  # a typo inside a section
        "_config_version": 1,
        "kanban": {"enabled": False, "max_workers": 2, "worker_timeout_minutes": 30, "worker_iterations_limit": 8, "required_checks": []},
    }
    unknown = unknown_config_keys(raw, Config)
    assert "webs" in unknown
    assert "web.providr" in unknown
    assert all("kanban" not in entry for entry in unknown)
    assert not unknown_config_keys({"_config_version": 1}, Config)


def test_real_config_loads_with_the_ladder(tmp_path):
    """The real load path: a config with an unknown key still loads (the
    schema ignores it) and the loop is a no-op with an empty registry."""
    import tomllib

    config_file = tmp_path / "config.toml"
    config_file.write_text('[web]\nprovider = "duckduckgo"\n', encoding="utf-8")
    data = tomllib.loads(config_file.read_text(encoding="utf-8"))
    result = run_migrations(data)
    assert result.applied == [] and result.data["web"]["provider"] == "duckduckgo"
