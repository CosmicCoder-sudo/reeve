"""Reeve configuration loading: config.toml + .env.

Secrets and the model address (REEVE_API_KEY, REEVE_BASE_URL, REEVE_MODEL)
come only from the environment and the .env file — never from config.toml.
Variables already set in the environment take precedence over .env.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ConfigError(Exception):
    """Invalid configuration (bad file, explicit path not found)."""


class ProviderConfig(BaseModel):
    """Provider label and network parameters (no secrets)."""

    model_config = ConfigDict(extra="ignore")

    name: str = "openai-compatible"
    timeout_seconds: float = Field(default=120.0, gt=0)
    # USD per 1M tokens; both must be set for cost estimation to kick in.
    input_price_per_mtokens: float | None = Field(default=None, ge=0)
    output_price_per_mtokens: float | None = Field(default=None, ge=0)


class AgentConfig(BaseModel):
    """Agent loop parameters."""

    model_config = ConfigDict(extra="ignore")

    iterations_limit: int = Field(default=12, ge=1)
    workdir: str = ""


class StorageConfig(BaseModel):
    """Where the SQLite database lives."""

    model_config = ConfigDict(extra="ignore")

    path: str = ""


class MemoryConfig(BaseModel):
    """Where the curated agent memory (MEMORY.md / USER.md) lives."""

    model_config = ConfigDict(extra="ignore")

    path: str = ""


class ToolsConfig(BaseModel):
    """Which tools are available to the model."""

    model_config = ConfigDict(extra="ignore")

    enabled: list[str] = Field(
        default_factory=lambda: [
            "read_file",
            "list_files",
            "search_files",
            "write_file",
            "web_search",
        ]
    )


class SkillsConfig(BaseModel):
    """Extra skill folders (each holds SKILL.md subfolders)."""

    model_config = ConfigDict(extra="ignore")

    paths: list[str] = Field(default_factory=list)


class SchedulerConfig(BaseModel):
    """Where the scheduled-jobs JSON store lives."""

    model_config = ConfigDict(extra="ignore")

    path: str = ""


class ContextConfig(BaseModel):
    """Long-dialog compression (see reeve/core/context.py)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    threshold_tokens: int = Field(default=6000, ge=500)
    keep_recent: int = Field(default=8, ge=2)
    chars_per_token: int = Field(default=4, ge=1)


class ServerConfig(BaseModel):
    """Local JSON-RPC server for desktop clients."""

    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    token: str = ""


class ModelsConfig(BaseModel):
    """Models offered in the desktop model menu (model names of the same
    provider endpoint; switching needs no server restart)."""

    model_config = ConfigDict(extra="ignore")

    available: list[str] = Field(default_factory=list)


class TelegramConfig(BaseModel):
    """Telegram gateway (reeve telegram). The bot token is a secret and
    lives only in .env (REEVE_TELEGRAM_BOT_TOKEN); here — the non-secret
    binding and timeouts."""

    model_config = ConfigDict(extra="ignore")

    # Numeric Telegram id of the owner: the only user the bot obeys.
    owner_id: str = ""
    # Long-polling wait per request, seconds (Telegram allows up to 50).
    poll_timeout_seconds: int = Field(default=30, ge=1, le=50)
    # How long the guard waits for the owner's button press before denying.
    approval_timeout_seconds: int = Field(default=300, ge=5)


class Config(BaseModel):
    """Contents of config.toml. There are no secrets here — and must not be."""

    model_config = ConfigDict(extra="ignore")

    provider: ProviderConfig = Field(default_factory=ProviderConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)


@dataclass
class Settings:
    """Resolved configuration: config.toml + secrets from environment/.env."""

    config: Config
    config_path: Path | None
    env_path: Path | None
    api_key: str
    base_url: str
    model: str
    # Telegram gateway: the bot token is a secret, the owner id is not.
    telegram_bot_token: str = ""
    # Optional cheaper auxiliary provider for compression/summarization.
    # All three must be set for it to be used; otherwise the main one serves.
    aux_api_key: str = ""
    aux_base_url: str = ""
    aux_model: str = ""

    def missing_env(self) -> list[str]:
        """Names of the required environment variables that are not set."""
        missing = []
        if not self.api_key:
            missing.append("REEVE_API_KEY")
        if not self.base_url:
            missing.append("REEVE_BASE_URL")
        if not self.model:
            missing.append("REEVE_MODEL")
        return missing

    def has_aux_provider(self) -> bool:
        """Is the auxiliary compression provider fully configured?"""
        return bool(self.aux_api_key and self.aux_base_url and self.aux_model)

    def resolve_workdir(self, explicit: str | Path | None = None) -> Path:
        """Working folder: explicit argument → config.toml → current directory."""
        if explicit:
            return Path(explicit).expanduser().resolve()
        if self.config.agent.workdir:
            return Path(self.config.agent.workdir).expanduser().resolve()
        return Path.cwd().resolve()

    def resolve_storage_path(self, explicit: str | Path | None = None) -> Path:
        """SQLite path: explicit argument → config.toml → the default one."""
        if explicit:
            return Path(explicit).expanduser().resolve()
        if self.config.storage.path:
            return Path(self.config.storage.path).expanduser().resolve()
        return default_storage_path()

    def resolve_memory_dir(self, explicit: str | Path | None = None) -> Path:
        """Memory folder: explicit argument → config.toml → the default one."""
        if explicit:
            return Path(explicit).expanduser().resolve()
        if self.config.memory.path:
            return Path(self.config.memory.path).expanduser().resolve()
        return default_memory_dir()


def _xdg_state_base() -> Path:
    """State base dir: XDG state home (Linux/macOS) or AppData (Windows)."""
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "reeve"
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "reeve"


def default_storage_path() -> Path:
    """Default database path inside the state base dir."""
    return _xdg_state_base() / "reeve.sqlite3"


def default_memory_dir() -> Path:
    """Default memory folder inside the state base dir."""
    return _xdg_state_base() / "memory"


def parse_env_file(text: str) -> dict[str, str]:
    """Minimal .env parsing: KEY=VALUE, # is a comment, quotes are stripped."""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export ") and "=" in line[7:]:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def find_config_path(explicit: str | Path | None = None) -> Path | None:
    """config.toml path: explicit → $REEVE_CONFIG → ./config.toml → ~/.config/reeve."""
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Файл конфигурации не найден: {path}")
        return path
    for candidate in (
        os.environ.get("REEVE_CONFIG"),
        "config.toml",
        str(Path.home() / ".config" / "reeve" / "config.toml"),
    ):
        if candidate and Path(candidate).expanduser().is_file():
            return Path(candidate).expanduser().resolve()
    return None


def find_env_path(explicit: str | Path | None = None, config_dir: Path | None = None) -> Path | None:
    """A .env path: explicit → $REEVE_ENV_FILE → ./.env → next to config.toml → ~/.config/reeve."""
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Файл .env не найден: {path}")
        return path
    candidates = [os.environ.get("REEVE_ENV_FILE"), ".env"]
    if config_dir is not None:
        candidates.append(str(config_dir / ".env"))
    candidates.append(str(Path.home() / ".config" / "reeve" / ".env"))
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            return Path(candidate).expanduser().resolve()
    return None


def _read_config_file(path: Path) -> Config:
    try:
        data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc
    try:
        return Config.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"Некорректный config.toml ({path}): {exc}") from exc


def load_settings(
    config_path: str | Path | None = None,
    env_path: str | Path | None = None,
) -> Settings:
    """Assemble the resolved configuration. Does not check that the keys are set —
    that is done by `reeve doctor` and the commands before launching the agent."""
    cfg_path = find_config_path(config_path)
    config = _read_config_file(cfg_path) if cfg_path else Config()
    real_env_path = find_env_path(env_path, cfg_path.parent if cfg_path else None)
    env_vars = parse_env_file(real_env_path.read_text(encoding="utf-8")) if real_env_path else {}

    def take(name: str) -> str:
        # A value set in the environment takes precedence over the .env file.
        value = os.environ.get(name) or env_vars.get(name) or ""
        return value.strip()

    return Settings(
        config=config,
        config_path=cfg_path,
        env_path=real_env_path,
        api_key=take("REEVE_API_KEY"),
        base_url=take("REEVE_BASE_URL").rstrip("/"),
        model=take("REEVE_MODEL"),
        telegram_bot_token=take("REEVE_TELEGRAM_BOT_TOKEN"),
        aux_api_key=take("REEVE_AUX_API_KEY"),
        aux_base_url=take("REEVE_AUX_BASE_URL").rstrip("/"),
        aux_model=take("REEVE_AUX_MODEL"),
    )
