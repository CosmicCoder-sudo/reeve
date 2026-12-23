"""Profiles: «работа» and «дом» as two isolated state homes.

A profile is a whole state home: `<root>/profiles/<id>/` holding its own
config.toml, .env, SOUL.md, skills/ and every state-scoped thing
(sessions, memories, jobs — they all derive from the storage path,
which re-roots into the profile). The default profile stays exactly
where it is today; a named profile changes the anchor, nothing else.

Selection (one mechanism — one process, one profile, the reference's
own semantics): `--profile <id>` / `REEVE_PROFILE` for the process, a
sticky `active_profile` file (`reeve profile use`) for everything
launched after. Switching never mutates a running process.

Name grammar `^[a-z0-9][a-z0-9_-]{0,63}$`; `default` is reserved (it IS
the un-profiled home). Secrets stay per-home by construction: each home
reads its own `.env` first.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED = {"default"}
PROFILE_ENV = "REEVE_PROFILE"


class ProfileError(ValueError):
    """Invalid profile name or missing profile."""


def state_root() -> Path:
    """The un-profiled state base dir (the default home's parent)."""
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "reeve"
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "reeve"


def validate_name(name: str) -> str:
    name = name.strip().lower()
    if not PROFILE_ID_RE.match(name):
        raise ProfileError(
            f"Имя профиля «{name}» не годится: строчная латиница, цифры, «-» и «_» "
            "(2–64 знака, начинается с буквы или цифры)."
        )
    if name in RESERVED:
        raise ProfileError("«default» — это обычный режим без профиля, такое имя зарезервировано.")
    return name


def profile_home(name: str) -> Path:
    return state_root() / "profiles" / validate_name(name)


def active_profile() -> str | None:
    """The profile for this process: explicit env → the sticky file."""
    from_env = os.environ.get(PROFILE_ENV, "").strip()
    if from_env:
        return from_env
    sticky = state_root() / "active_profile"
    try:
        name = sticky.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return name or None


def set_active(name: str | None) -> None:
    """The sticky default: `profile use <id>` (None clears it)."""
    sticky = state_root() / "active_profile"
    sticky.parent.mkdir(parents=True, exist_ok=True)
    if name is None:
        sticky.unlink(missing_ok=True)
        return
    validate_name(name)
    tmp = sticky.with_suffix(".tmp")
    tmp.write_text(name + "\n", encoding="utf-8")
    tmp.replace(sticky)


def apply_profile(name: str | None = None) -> str | None:
    """Re-root the process into a profile: validate, stamp REEVE_PROFILE.

    Must run before any path resolution happens (the CLI does it right
    after parsing). Returns the effective profile id (None = default).
    """
    chosen = name or os.environ.get(PROFILE_ENV, "").strip() or active_profile()
    if not chosen:
        return None
    chosen = validate_name(chosen)
    home = profile_home(chosen)
    for sub in ("skills", "memory"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    # The one overlay the whole path machinery reads: every state-scoped
    # path (sessions, memories, jobs, skills defaults) re-roots into the
    # profile home from here on.
    os.environ["REEVE_STATE_BASE"] = str(home)
    return chosen


def list_profiles() -> list[dict[str, str]]:
    """Every profile with an identity marker (config.toml / .env / SOUL.md)."""
    markers = ("config.toml", ".env", "SOUL.md")
    root = state_root() / "profiles"
    profiles: list[dict[str, str]] = []
    if not root.is_dir():
        return profiles
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        if not any((folder / marker).is_file() for marker in markers):
            continue
        profiles.append({"name": folder.name, "path": str(folder)})
    return profiles


def create_profile(name: str, *, description: str = "") -> Path:
    """Seed a minimal home: config.toml, .env placeholder, SOUL.md, skills/."""
    home = profile_home(name)
    if home.exists():
        raise ProfileError(f"Профиль «{name}» уже существует: {home}")
    (home / "skills").mkdir(parents=True)
    config = home / "config.toml"
    if not config.exists():
        config.write_text(
            "# Профиль «" + name + ("»: " + description if description else "") + "\n"
            "# Скопируйте нужные секции из основного config.toml\n",
            encoding="utf-8",
        )
    env = home / ".env"
    if not env.exists():
        env.write_text(
            "# Секреты этого профиля (не коммитить)\n"
            "# REEVE_API_KEY=\n# REEVE_BASE_URL=\n# REEVE_MODEL=\n",
            encoding="utf-8",
        )
    soul = home / "SOUL.md"
    if not soul.exists():
        soul.write_text(
            "# Личность профиля «" + name + "»\n\nОпишите характер и правила поведения этого контекста.\n",
            encoding="utf-8",
        )
    return home


def find_profile_config(name: str) -> Path | None:
    """The profile's own config.toml, when present."""
    candidate = profile_home(name) / "config.toml"
    return candidate if candidate.is_file() else None
