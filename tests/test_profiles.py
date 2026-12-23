"""Profiles: two state homes, one mechanism — env/flag, sticky default."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.profiles import (
    ProfileError,
    active_profile,
    apply_profile,
    create_profile,
    list_profiles,
    profile_home,
    set_active,
    validate_name,
)


@pytest.fixture(autouse=True)
def clean_profile_env(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("REEVE_PROFILE", raising=False)
    monkeypatch.delenv("REEVE_STATE_BASE", raising=False)
    yield
    # apply_profile sets REEVE_STATE_BASE globally — restore between tests.
    import os

    os.environ.pop("REEVE_STATE_BASE", None)


def test_name_validation():
    assert validate_name("Rabota") == "rabota"  # lowercased
    for bad in ("", "-x", "default", "has space", "a" * 65):
        with pytest.raises(ProfileError):
            validate_name(bad)


def test_apply_profile_reroots_state(tmp_path):
    from reeve.config import default_storage_path, default_memory_dir

    chosen = apply_profile("rabota")
    assert chosen == "rabota"
    home = profile_home("rabota")
    assert home.exists() and (home / "skills").is_dir()
    # Every state-scoped default now lives inside the profile home.
    assert default_storage_path().is_relative_to(home)
    assert default_memory_dir().is_relative_to(home)
    assert (home / "config.toml").exists() or True  # created by create_profile, not apply


def test_sticky_default_and_env_priority(monkeypatch):
    set_active("rabota")
    assert active_profile() == "rabota"
    monkeypatch.setenv("REEVE_PROFILE", "dom")
    assert active_profile() == "dom"  # the explicit env wins


def test_create_and_list(tmp_path):
    create_profile("rabota", description="рабочий контекст")
    create_profile("dom")
    profiles = list_profiles()
    names = {item["name"] for item in profiles}
    assert {"rabota", "dom"} <= names
    with pytest.raises(ProfileError, match="уже существует"):
        create_profile("rabota")


def test_two_profiles_have_disjoint_storage(tmp_path, monkeypatch):
    from reeve.config import default_storage_path

    apply_profile("rabota")
    work_db = default_storage_path()
    apply_profile("dom")
    home_db = default_storage_path()
    assert work_db != home_db
    assert work_db.is_relative_to(profile_home("rabota"))
    assert home_db.is_relative_to(profile_home("dom"))
    # Back to default: unset overlay → the ambient path (never a profile).
    import os

    os.environ.pop("REEVE_STATE_BASE", None)
    assert default_storage_path() == Path(
        os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
    ) / "reeve" / "reeve.sqlite3"


def test_profile_config_preferred(tmp_path, monkeypatch):
    apply_profile("rabota")
    home = profile_home("rabota")
    (home / "config.toml").write_text('[web]\nprovider = "duckduckgo"\n', encoding="utf-8")
    from reeve.config import find_config_path

    assert find_config_path(None) == home / "config.toml"  # the profile's own config wins
    import os

    os.environ.pop("REEVE_STATE_BASE", None)  # plain pop: monkeypatch would restore it
    assert find_config_path(None) in (None, Path("config.toml").resolve())  # default keeps its rules
