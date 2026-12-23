"""Config migrations: the version stamp, the ladder, and honest reporting.

`config.toml` carries `_config_version` (an int). `CONFIG_VERSION` is the
schema this build understands. A file stamped BELOW current gets the due
migrations applied (in memory at load; with a backup + write-back from
`reeve doctor --fix`); an UNSTAMPED file reads as current — it was made
before stamping existed, and every rename it could need is done by
`unknown_config_keys` reporting instead of guessing. A stamp NEWER than
this build refuses migration (an old binary never rewrites a newer
config's settings) with a warning.

The ladder is a tuple of (target_version, step_fn): each step mutates a
private deepcopy, a failing step stamps at the last good version and
stops (partial progress persists — the tail re-runs next time). Steps
are registered with real renames when the schema changes; until then the
mechanism carries zero migrations and the value is the reporting:
unknown keys are named for the owner instead of being silently dropped
by the schema's `extra="ignore"`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

CONFIG_VERSION = 1

# (target_version, step(config: dict) -> None), strictly ascending.
MIGRATIONS: tuple[tuple[int, Callable[[dict], None]], ...] = ()


@dataclass
class MigrationResult:
    data: dict
    applied: list[str] = field(default_factory=list)  # human lines for the owner
    failed_step: int | None = None
    version_to: int = CONFIG_VERSION
    refused: str | None = None  # newer-stamp refusal text, if any


def read_version(data: dict) -> int | None:
    stamp = data.get("_config_version")
    return stamp if isinstance(stamp, int) else None


def run_migrations(
    data: dict,
    migrations: tuple[tuple[int, Callable[[dict], None]], ...] = MIGRATIONS,
) -> MigrationResult:
    """Apply due steps to a deepcopy; the input dict is never mutated."""
    import copy

    stamped = read_version(data)
    result = MigrationResult(data=copy.deepcopy(data))
    if stamped is not None and stamped > CONFIG_VERSION:
        result.refused = (
            f"config._config_version = {stamped} новее этой сборки ({CONFIG_VERSION}) — "
            "миграции не применяются: старая сборка не переписывает новую схему."
        )
        return result
    current = stamped if stamped is not None else CONFIG_VERSION
    for target, step in migrations:
        if target <= current:
            continue
        candidate = copy.deepcopy(result.data)
        try:
            step(candidate)
        except Exception as exc:  # noqa: BLE001 — a failed step stamps at the last good one
            result.failed_step = target
            result.applied.append(f"шаг до v{target} не удался ({exc}) — повторится при следующем запуске")
            result.version_to = target - 1
            return result
        result.data = candidate
        result.applied.append(f"применена миграция до v{target}")
        current = target
    result.version_to = max(current, stamped or 0) if stamped is not None else current
    return result


def unknown_config_keys(data: dict, schema: Any) -> list[str]:
    """Keys the schema would silently drop (every section is extra=ignore).

    Walks the raw dict against the model's field tree; dotted paths are
    reported («tools.not_a_tool»), so the owner can fix or remove them.
    """
    unknown: list[str] = []
    for dotted, _value in _walk(data, schema, ""):
        unknown.append(dotted)
    return unknown


def _walk(data: dict, schema: Any, prefix: str):
    """Yield (dotted_path, value) for keys absent from the schema level."""
    fields = getattr(schema, "model_fields", None)
    if fields is None:
        return
    aliases = {name for name in fields}
    from pydantic.fields import FieldInfo

    for key, value in data.items():
        if key.startswith("_"):
            continue  # service stamps
        path = f"{prefix}.{key}" if prefix else key
        info: FieldInfo | None = fields.get(key)
        if info is None:
            yield path, value
            continue
        annotation = info.annotation
        sub_model = annotation if hasattr(annotation, "model_fields") else None
        if sub_model is not None and isinstance(value, dict):
            yield from _walk(value, sub_model, path)
        elif sub_model is None and isinstance(value, dict):
            # dict[str, Model] sections (mcp.servers, tools.platforms):
            # validate each item against the inner model when known.
            inner = _dict_value_model(annotation)
            if inner is not None:
                for item_key, item_value in value.items():
                    if isinstance(item_value, dict):
                        yield from _walk(item_value, inner, f"{path}.{item_key}")


def _dict_value_model(annotation: Any) -> Any:
    """The inner model of a dict[str, Model] annotation, or None."""
    import typing

    origin = typing.get_origin(annotation)
    if origin is not dict:
        args = typing.get_args(annotation)
        return args[0] if args and hasattr(args[0], "model_fields") else None
    args = typing.get_args(annotation)
    if len(args) == 2 and hasattr(args[1], "model_fields"):
        return args[1]
    return None
