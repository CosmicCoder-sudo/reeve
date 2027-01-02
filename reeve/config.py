"""Reeve configuration loading: config.toml + .env.

Secrets and the model address (REEVE_API_KEY, REEVE_BASE_URL, REEVE_MODEL)
come only from the environment and the .env file — never from config.toml.
Variables already set in the environment take precedence over .env.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ConfigError(Exception):
    """Invalid configuration (bad file, explicit path not found)."""


class ProviderConfig(BaseModel):
    """Provider label and network parameters (no secrets)."""

    model_config = ConfigDict(extra="ignore")

    name: str = "openai-compatible"
    # Silence allowed after the answer has started: longer means the
    # stream is dead.
    timeout_seconds: float = Field(default=120.0, gt=0)
    # The first fragment may take longer: a reasoning model writes
    # nothing while it thinks. Never shorter than timeout_seconds.
    first_token_seconds: float = Field(default=300.0, gt=0)
    # No stream lives longer than this, however slowly it trickles; 0 — unbounded.
    stream_max_seconds: float = Field(default=3600.0, ge=0)
    # USD per 1M tokens; both must be set for cost estimation to kick in.
    input_price_per_mtokens: float | None = Field(default=None, ge=0)
    output_price_per_mtokens: float | None = Field(default=None, ge=0)
    # How long the backup endpoint (REEVE_FALLBACK_*) serves before the
    # primary gets a probation call again.
    fallback_cooldown_seconds: float = Field(default=600.0, ge=0)


class AgentConfig(BaseModel):
    """Agent loop parameters."""

    model_config = ConfigDict(extra="ignore")

    iterations_limit: int = Field(default=12, ge=1)
    # Iteration budget of a `delegate_task` subagent (depth 1).
    delegation_iterations_limit: int = Field(default=8, ge=1)
    # Opt-in: each delegate child works in its own git worktree
    # (.worktrees/subagent-<id>, branch reeve-subagent/<id>); merging
    # back stays the owner's decision. Outside git repos it downgrades
    # silently to the shared workdir.
    worktree_isolation: bool = False
    # Tool calls one execute_code cell may make.
    code_max_tool_calls: int = Field(default=50, ge=1, le=500)
    workdir: str = ""


class StorageConfig(BaseModel):
    """Where the SQLite database lives and how old history may get.

    `retention_days` > 0 enables the daemons' hourly housekeeping: unpinned
    sessions older than N days are pruned and the file is compacted when a
    quarter of it is free pages (0 = keep everything, manual `reeve prune`
    still works).
    """

    model_config = ConfigDict(extra="ignore")

    path: str = ""
    retention_days: int = Field(default=0, ge=0)


class MemoryConfig(BaseModel):
    """Curated agent memory (MEMORY.md / USER.md): location and nudging.

    `nudge_interval` injects a "save the durable facts" reminder into the
    transcript every N turns (reference-style nudge); 0 disables it.
    `self_review` adds a post-turn daemon pass: a cheaper-model call
    proposes durable facts and appends them to MEMORY.md through the
    same policy (budget, duplicates, injection scan). Opt-in — it
    spends tokens and writes memory without asking.
    """

    model_config = ConfigDict(extra="ignore")

    path: str = ""
    nudge_interval: int = Field(default=10, ge=0)
    self_review: bool = False


class PlatformToolsConfig(BaseModel):
    """One entry-point's tool override: `[tools.platforms.<name>].enabled`.

    A non-null `enabled` list replaces the global `[tools] enabled` for
    that platform (chat / run / server / telegram / scheduled); the
    runtime-added tools (memory, recall, todos, scheduling, skills,
    ask_owner) ride along in every platform, exactly as without the
    override. Emelya calls this `platform_toolsets`.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: list[str] | None = None


class ToolsConfig(BaseModel):
    """Which tools are available to the model.

    `terminal` gates the `run_command` tool: it is registered only when
    true, and even then every command passes the guard (confirmation in
    a dialog, refusal in unattended modes).
    """

    model_config = ConfigDict(extra="ignore")

    enabled: list[str] = Field(
        default_factory=lambda: [
            "read_file",
            "list_files",
            "search_files",
            "write_file",
            "edit_file",
            "undo_edit",
            "web_search",
            "web_fetch",
        ]
    )
    terminal: bool = False
    # Sudo policy for run_command: "refuse" (default) turns every sudo
    # command away; "cached" runs sudo only against the owner's own sudo
    # timestamp cache (`sudo -v` typed by the owner — the agent never
    # sees a password). Piping passwords to `sudo -S` is refused under
    # every policy.
    sudo: str = "refuse"
    # execute_code (programmatic tool calling): off by default; when on,
    # every run is guard-confirmed and script tool calls pass the guard too.
    code_execution: bool = False
    # Background processes (start_process/poll_output/kill_process): off by
    # default; starts are guard-confirmed, output goes to files next to the DB.
    background: bool = False
    # Tool-search bridge: "auto" (default) hides the deferrable tools
    # (every mcp_* tool + this cold set) behind one `tool_search` tool;
    # "off" keeps the old always-full list. A defer name for a core or
    # unknown tool is ignored.
    tool_search: str = "auto"
    defer: list[str] = Field(
        default_factory=lambda: [
            "session_search",
            "session_read",
            "memory_read",
            "todo_read",
            "web_fetch",
            "skill_manage",
            "kanban_list",
            "kanban_show",
            "kanban_unblock",
            "poll_output",
        ]
    )
    platforms: dict[str, PlatformToolsConfig] = Field(default_factory=dict)


class ScriptsConfig(BaseModel):
    """The skill-script runner's environment contract.

    Scripts run with the host's environment MINUS every REEVE_* variable
    (provider keys are never the script's business). Connector scripts
    that need their own secrets get them only by the owner naming the
    variables here: each named key is read from the .env file and
    injected into the script's environment — nothing unnamed passes,
    and REEVE_* names are refused even if listed.
    """

    model_config = ConfigDict(extra="ignore")

    env: list[str] = Field(default_factory=list)


class SkillsConfig(BaseModel):
    """Extra skill folders (each holds SKILL.md subfolders).

    The trust scan runs at load; `dangerous` verdicts are not loaded and
    `caution` ones load marked. `allow` names skills the owner reviewed
    personally (an override for caution; a dangerous skill loads only
    when explicitly named here too). `block` refuses a skill by name.
    """

    model_config = ConfigDict(extra="ignore")

    paths: list[str] = Field(default_factory=list)
    allow: list[str] = Field(default_factory=list)
    block: list[str] = Field(default_factory=list)
    # The deterministic skills curator (off by default): long-unused
    # skills get marked stale and eventually archived (a move to
    # skills/.archive/, never a deletion). Days are floored at 1 — this
    # runs unconfirmed, a typo falls back to the default.
    curator: bool = False
    stale_days: int = Field(default=14, ge=1, le=365)
    archive_days: int = Field(default=30, ge=1, le=365)


class SchedulerConfig(BaseModel):
    """Where the scheduled-jobs JSON store lives."""

    model_config = ConfigDict(extra="ignore")

    path: str = ""


class WebConfig(BaseModel):
    """Web-search tool settings (no secrets; provider keys would go to .env).

    `provider` is a key from reeve.tools.web.PROVIDERS ("bing" or
    "duckduckgo" — both keyless); region uses the provider's own locale
    code (DuckDuckGo: kl "ru-ru"; Bing: mkt "ru-RU"; empty = world).
    """

    model_config = ConfigDict(extra="ignore")

    provider: str = "bing"
    max_results: int = Field(default=5, ge=1, le=10)
    region: str = "ru-ru"
    timeout_seconds: float = Field(default=15.0, gt=0)
    # web_fetch: cap on the page text handed to the model (chars).
    max_fetch_chars: int = Field(default=15000, ge=500, le=100000)


class ContextConfig(BaseModel):
    """Long-dialog compression (see reeve/core/context.py).

    The threshold is the absolute token count that triggers compression.
    Set `window_tokens` to the model's context window to derive it from a
    share of the window instead (50%) — the share wins over the absolute
    threshold when larger, so small models compress earlier than 6000.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    threshold_tokens: int = Field(default=6000, ge=500)
    window_tokens: int = Field(default=0, ge=0)
    keep_recent: int = Field(default=8, ge=2)
    chars_per_token: int = Field(default=4, ge=1)
    # Deterministic pre-turn pruning (no LLM): when the transcript estimate
    # exceeds `prune_tokens`, old/duplicate tool results become stubs with
    # the originals archived next to the database. 0 = off.
    prune_tokens: int = Field(default=0, ge=0)
    prune_min_result_chars: int = Field(default=8000, ge=200)
    prune_min_reclaim: int = Field(default=300, ge=1)


class SecurityConfig(BaseModel):
    """Secret-hygiene knobs: [security] in config.toml.

    `allow` lists strings that must never be masked even when they look
    like secrets (test fixtures, documentation samples). Redaction runs
    on every persistence seam: transcripts, tool-event audit, delivery
    texts, memory writes.
    """

    model_config = ConfigDict(extra="ignore")

    allow: list[str] = Field(default_factory=list)


class McpServerConfig(BaseModel):
    """One MCP server: [mcp.servers.<name>] in config.toml.

    A `command` means the stdio transport (a child process); a `url`
    means Streamable HTTP (no child process). Both present → HTTP wins
    with a warning. `headers` attach to HTTP requests; `${VAR}` values
    interpolate from the environment, and an unresolved variable fails
    closed before any request (missing credentials never masquerade as
    a server error).

    `confirm = true` (default) — every tool call of this server asks the
    owner; `confirm = false` marks the server trusted by configuration —
    its tools run free (the gate still runs and logs).
    `lazy = true` (default, stdio only) — tools register from the on-disk
    schema snapshot and the server spawns on the first actual call; a
    missing or stale snapshot falls back to the ordinary eager connect.
    """

    model_config = ConfigDict(extra="ignore")

    command: str = ""
    args: list[str] = Field(default_factory=list)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    # OAuth device flow (RFC 8628): a non-empty client_id turns `reeve
    # mcp login <name>` on; the token lands in a 0600 file next to the
    # database and rides as a Bearer header until it expires (refreshed
    # in place while a refresh token is served).
    oauth_client_id: str = ""
    oauth_scope: str = ""
    confirm: bool = True
    lazy: bool = True


class McpConfig(BaseModel):
    """External tool servers over the MCP stdio transport (reeve/mcp)."""

    model_config = ConfigDict(extra="ignore")

    servers: dict[str, McpServerConfig] = Field(default_factory=dict)


class BrowserConfig(BaseModel):
    """The browser tools: off by default; when on, `browser_read` /
    `browser_eval` launch headless Chrome (the system binary, ephemeral
    profile, reaped at exit). Private/loopback URLs are refused — the
    SSRF floor never turns off. `executable_path` pins a binary; without
    it a system Chrome/Chromium is looked up."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    executable_path: str = ""


class EmailConfig(BaseModel):
    """The owner's email channel: IMAP poll + SMTP replies.

    The password never sits in config: `password_env` names the
    environment variable holding it (an app password from the mail
    provider). `allowed` is the owner allowlist — exact addresses;
    strangers, self-mail and automated senders are dropped silently.
    Sessions run behind the unattended guard: dangerous actions are
    refused with an honest pointer to Telegram/desktop for approvals.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    address: str = ""
    password_env: str = "REEVE_EMAIL_PASSWORD"
    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    poll_seconds: int = Field(default=60, ge=10, le=3600)
    allowed: list[str] = Field(default_factory=list)


class ServerConfig(BaseModel):
    """Local JSON-RPC server for desktop clients."""

    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    token: str = ""
    # The agent serves only after the device is authorized through
    # reeve-cloud (`reeve cloud login` + a passing platform check).
    # Denied calls answer with data.authRequired; ping/setup/cloud.*
    # stay reachable so the login flow itself works. When the platform
    # is unreachable, a linked device keeps serving for up to
    # cloud_grace_hours since its last successful check.
    require_cloud: bool = True
    cloud_grace_hours: int = Field(default=72, ge=0, le=24 * 30)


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
    # Voice-note transcription: a shell-free argv template («{}» is the
    # downloaded voice file) or the provider's /audio/transcriptions
    # endpoint. Empty and false = voice notes are refused honestly.
    stt_command: str = ""
    stt_provider: bool = False
    stt_model: str = "whisper-1"
    stt_timeout_seconds: int = Field(default=120, ge=5, le=600)
    # Voice notes longer than this are refused before any download.
    stt_max_duration_seconds: int = Field(default=180, ge=1, le=3000)
    # Stream the answer into one Telegram message as it arrives (the
    # reference's stream-is-the-message): prefix-stable drafts, a tool
    # call seals the segment, the final text reconciles into the draft.
    stream: bool = True
    # A voice note answered with a voice note («off» | «auto»). «auto»:
    # a turn that started as a voice note gets its answer synthesized
    # ([tts] must be configured) and sent as a voice message with the
    # full text as the caption; long answers stay text.
    voice_replies: str = "off"


class HookEntry(BaseModel):
    """One shell hook: [[hooks.<event>]] table in config.toml.

    `command` is split argv-style (no shell); `matcher` (regex fullmatch
    on the tool name) only applies to tool events; `fail_closed` (only
    honored on pre_tool_call) turns hook failures into blocks instead of
    the default fail-open pass.
    """

    model_config = ConfigDict(extra="ignore")

    command: str
    matcher: str = ""
    timeout: int = Field(default=60, ge=1, le=300)
    fail_closed: bool = False


class HooksConfig(BaseModel):
    """Shell hooks around the agent's actions (reeve/core/hooks.py).

    Consent: the first use of an (event, command) pair is approved
    interactively and remembered; `auto_accept = true` skips the prompt
    (same as --accept-hooks / REEVE_ACCEPT_HOOKS=1).
    """

    model_config = ConfigDict(extra="ignore")

    pre_llm_call: list[HookEntry] = Field(default_factory=list)
    pre_tool_call: list[HookEntry] = Field(default_factory=list)
    post_tool_call: list[HookEntry] = Field(default_factory=list)
    post_llm_call: list[HookEntry] = Field(default_factory=list)
    session_start: list[HookEntry] = Field(default_factory=list)
    session_end: list[HookEntry] = Field(default_factory=list)
    auto_accept: bool = False


class WebhookEntry(BaseModel):
    """One outbound webhook: [[webhooks.entries]] in config.toml.

    Every lifecycle event POSTs a signed JSON body; `events` (empty =
    all) filters; `secret_env` names the env variable holding the
    HMAC-SHA256 secret (unset → the signature header is omitted).
    """

    model_config = ConfigDict(extra="ignore")

    url: str
    events: list[str] = Field(default_factory=list)
    secret_env: str = ""
    timeout_seconds: int = Field(default=5, ge=1, le=60)


class WebhooksConfig(BaseModel):
    """Outbound lifecycle webhooks (reeve/core/webhooks.py). Fire-and-
    forget from a bounded queue — a webhook never blocks a turn."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    entries: list[WebhookEntry] = Field(default_factory=list)


class ImagesConfig(BaseModel):
    """Image generation ([images]): the provider's OpenAI-compatible
    /images/generations or the owner's own argv tool. Nothing set = the
    tool does not exist and every caller refuses honestly."""

    model_config = ConfigDict(extra="ignore")

    command: str = ""  # argv template: {prompt_file} and {out_file}
    provider: bool = False
    model: str = ""  # required for the provider mode (dall-e-3, flux, …)
    size: str = "1024x1024"
    api_key_var: str = "REEVE_API_KEY"  # the env var holding the provider key
    timeout_seconds: int = Field(default=120, ge=5, le=600)
    # A longer prompt is refused: the caller reports it, the model rethinks.
    max_prompt_chars: int = Field(default=4000, ge=100, le=20000)


class SecretEntry(BaseModel):
    """One secret source: [[secrets.entries]] in config.toml.

    The value comes from an owner-configured argv command (1Password,
    pass, Bitwarden) instead of living in .env. Explicit wins: a var
    already set in the environment or .env keeps the source idle; a
    failed source warns and leaves the variable unset."""

    model_config = ConfigDict(extra="ignore")

    name: str  # the env var this source fills (REEVE_API_KEY, DADATA_API_TOKEN, …)
    command: str  # argv template: «op read "op://…"», «pass show …»
    timeout_seconds: int = Field(default=10, ge=1, le=60)


class SecretsConfig(BaseModel):
    """Secret sources ([secrets]): keys resolved from the owner's tools
    at settings load, once per process."""

    model_config = ConfigDict(extra="ignore")

    entries: list[SecretEntry] = Field(default_factory=list)


class DocumentsConfig(BaseModel):
    """Legacy document reading ([documents]): an optional converter the
    owner configures — an argv template with {in_file} and {out_dir}
    (e.g. libreoffice --headless --convert-to docx --outdir {out_dir}
    {in_file}). Empty = .doc/.xls/.ppt refuse with the re-save hint."""

    model_config = ConfigDict(extra="ignore")

    convert_command: str = ""
    convert_timeout_seconds: int = Field(default=120, ge=5, le=600)


class TtsConfig(BaseModel):
    """Text-to-speech (reeve/gateways/tts.py): the agent speaks back.

    The engine is whatever the owner configures — a shell-free argv
    command (piper, silero; «{text_file}» and «{out_file}» placeholders)
    or the provider's OpenAI-compatible /audio/speech. Nothing set =
    TTS is off and every caller refuses honestly."""

    model_config = ConfigDict(extra="ignore")

    command: str = ""
    provider: bool = False
    model: str = "tts-1"
    voice: str = "alloy"
    response_format: str = "opus"  # opus → OGG → Telegram plays it as a voice
    timeout_seconds: int = Field(default=60, ge=5, le=600)
    # A longer text is not spoken: the caller falls back to plain text.
    max_chars: int = Field(default=4000, ge=100, le=20000)


class WebhookInEntry(BaseModel):
    """One incoming webhook: [[webhooks_in.entries]] in config.toml.

    An external service POSTs JSON to `path`; the HMAC-SHA256 secret
    lives in the env variable `secret_env` names. A verified payload
    becomes a notification to the owner's chat (action «notify») or an
    unattended agent turn (action «turn»; `{payload}` inside `task`
    is replaced with the JSON body).
    """

    model_config = ConfigDict(extra="ignore")

    path: str
    secret_env: str
    action: str = "notify"  # notify | turn
    task: str = ""
    notify_result: bool = False  # turn action: also deliver the answer to the owner's chat


class WebhooksInConfig(BaseModel):
    """Incoming webhooks (reeve/gateways/webhook_in.py) — the listener
    `reeve webhooks serve`. Localhost by default; nothing listens
    until the owner starts it."""

    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8090, ge=1, le=65535)
    entries: list[WebhookInEntry] = Field(default_factory=list)


class KanbanConfig(BaseModel):
    """Task board for multi-worker execution (reeve/kanban). Off by default.

    When enabled, the `reeve schedule` daemon dispatches ready cards to up
    to `max_workers` parallel worker processes (`reeve worker --task …`),
    each running one unattended agent turn.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    max_workers: int = Field(default=2, ge=1, le=8)
    worker_timeout_minutes: int = Field(default=30, ge=1, le=240)
    worker_iterations_limit: int = Field(default=8, ge=1)
    # PR acceptance: the CI check names a `ACCEPT=…` card requires green
    # on its PR's current head (gh CLI with a GitHub login must be set up).
    required_checks: list[str] = Field(default_factory=list)


class CheckpointsConfig(BaseModel):
    """Shadow git snapshots before file-mutating actions (see
    reeve/core/checkpoints.py)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    max_snapshots: int = Field(default=20, ge=1)
    max_total_size_mb: int = Field(default=500, ge=1)
    max_file_size_mb: int = Field(default=10, ge=0)  # 0 = no per-file cap
    max_files: int = Field(default=50000, ge=100)
    exclude: list[str] = Field(default_factory=lambda: [".venv", "node_modules", "__pycache__"])


class VisionConfig(BaseModel):
    """A vision-capable model for image understanding (see
    reeve/core/vision.py). Set `model` to enable: attached images a
    text-only main model refuses get described by this one instead."""

    model_config = ConfigDict(extra="ignore")

    model: str = ""
    base_url: str = ""  # empty → the main provider's base URL
    api_key_var: str = ""  # env var name; empty → REEVE_API_KEY


class CloudConfig(BaseModel):
    """reeve-cloud web platform: device linking and push-only sync
    (see reeve/cloud/). The cloud is a mirror — the local database
    stays authoritative. The device token is a secret and lives in a
    0600 cloud.json next to the database; never here."""

    model_config = ConfigDict(extra="ignore")

    # Platform base URL; empty → not linked (`reeve cloud login` sets it).
    url: str = ""
    # Periodic background sync while `reeve serve` runs.
    auto_sync: bool = False
    sync_interval_minutes: int = Field(default=15, ge=1, le=1440)


class Config(BaseModel):
    """Contents of config.toml. There are no secrets here — and must not be."""

    model_config = ConfigDict(extra="ignore")

    provider: ProviderConfig = Field(default_factory=ProviderConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    scripts: ScriptsConfig = Field(default_factory=ScriptsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    hooks: HooksConfig = Field(default_factory=HooksConfig)
    kanban: "KanbanConfig" = Field(default_factory=lambda: KanbanConfig())
    mcp: McpConfig = Field(default_factory=McpConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    browser: "BrowserConfig" = Field(default_factory=lambda: BrowserConfig())
    email: EmailConfig = Field(default_factory=EmailConfig)
    checkpoints: CheckpointsConfig = Field(default_factory=CheckpointsConfig)
    vision: VisionConfig = Field(default_factory=VisionConfig)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    webhooks: WebhooksConfig = Field(default_factory=WebhooksConfig)
    webhooks_in: WebhooksInConfig = Field(default_factory=WebhooksInConfig)
    tts: TtsConfig = Field(default_factory=TtsConfig)
    documents: DocumentsConfig = Field(default_factory=DocumentsConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)
    images: ImagesConfig = Field(default_factory=ImagesConfig)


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
    # Optional backup endpoint: serves when the primary fails, returns to
    # the primary after the cooldown. Same "all three or nothing" rule.
    fallback_api_key: str = ""
    fallback_base_url: str = ""
    fallback_model: str = ""
    # Vision model for image understanding ([vision]; resolved at load).
    vision_api_key: str = ""
    # Secret sources ([secrets]): name → value resolved from the owner's
    # tools at load; memory-only, the values ride redaction boundaries.
    secret_sources: dict[str, str] = field(default_factory=dict)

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

    def has_fallback_provider(self) -> bool:
        """Is the backup endpoint fully configured?"""
        return bool(self.fallback_api_key and self.fallback_base_url and self.fallback_model)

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
    """State base dir: a profile overlay (REEVE_STATE_BASE, set by
    `reeve --profile`) → XDG state home (Linux/macOS) or AppData."""
    override = os.environ.get("REEVE_STATE_BASE")
    if override:
        return Path(override).expanduser()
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


def update_env_file(path: Path, values: dict[str, str]) -> None:
    """Set KEY=VALUE lines in an .env file, keeping everything else verbatim.

    The onboarding wizard's writer: comments, unrelated keys and their
    order survive untouched; a listed key updates in place or appends at
    the end. Atomic replace; the file lands owner-only (0600) — it holds
    the provider key, like any .env should.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(values)
    updated: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = ""
        if stripped and not stripped.startswith("#") and "=" in stripped:
            candidate = stripped[7:] if stripped.lower().startswith("export ") else stripped
            key = candidate.partition("=")[0].strip()
        if key in remaining:
            updated.append(f"{key}={remaining.pop(key)}")
        else:
            updated.append(line)
    for key, value in remaining.items():
        updated.append(f"{key}={value}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(updated) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)  # atomic on POSIX and Windows


def find_config_path(explicit: str | Path | None = None) -> Path | None:
    """config.toml path: explicit → $REEVE_CONFIG → ./config.toml → ~/.config/reeve."""
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Файл конфигурации не найден: {path}")
        return path
    candidates = [os.environ.get("REEVE_CONFIG")]
    profile_base = os.environ.get("REEVE_STATE_BASE")
    if profile_base:
        candidates.append(str(Path(profile_base) / "config.toml"))  # the profile's own config first
    candidates += ["config.toml", str(Path.home() / ".config" / "reeve" / "config.toml")]
    for candidate in candidates:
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


def _state_model_override(config: Config) -> str:
    """Model override from state.json (empty when unset or unreadable).

    Import inside the function: state.py needs default_storage_path from
    this module, so a module-level import would be circular.
    """
    try:
        from reeve.state import StateStore

        path = (
            Path(config.storage.path).expanduser().parent / "state.json"
            if config.storage.path
            else default_storage_path().parent / "state.json"
        )
        return StateStore(path).model_override()
    except (OSError, ValueError):
        return ""


def _read_config_file(path: Path) -> Config:
    try:
        data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc
    # The migration ladder runs in memory at every load (a write-back
    # happens only from `reeve doctor --fix`): due renames apply, a
    # newer-stamp refusal warns, and the result validates as usual.
    from reeve.config_migrations import run_migrations

    migrated = run_migrations(data)
    if migrated.refused:
        print(f"[config] {migrated.refused}", flush=True)
    for line in migrated.applied:
        print(f"[config] {line}", flush=True)
    try:
        return Config.model_validate(migrated.data)
    except ValueError as exc:
        raise ConfigError(f"Некорректный config.toml ({path}): {exc}") from exc


def resolve_secret_sources(config: Config, env_vars: dict[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Run the configured secret sources; fill os.environ for vars that
    are NOT already set (explicit environment/.env wins — the source
    fills gaps, never overrides).

    Returns (values, problems): values lands in Settings.secret_sources
    (memory-only, redaction sees them), problems are honest strings for
    stderr and doctor. The value must come from stdout, stripped.
    """
    values: dict[str, str] = {}
    problems: list[str] = []
    env_vars = env_vars or {}
    for entry in config.secrets.entries:
        name = entry.name.strip()
        command = entry.command.strip()
        if not name or not command:
            problems.append(f"секрет «{entry.name or entry.command}»: нужны и name, и command")
            continue
        if os.environ.get(name, "").strip() or env_vars.get(name, "").strip():
            continue  # explicit wins: the source stays idle
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            problems.append(f"{name}: команда не разбирается: {exc}")
            continue
        if not argv:
            problems.append(f"{name}: команда пуста")
            continue
        try:
            result = subprocess.run(argv, capture_output=True, timeout=entry.timeout_seconds, check=False)
        except FileNotFoundError:
            problems.append(f"{name}: инструмент не найден: {argv[0]}")
            continue
        except subprocess.TimeoutExpired:
            problems.append(f"{name}: таймаут {entry.timeout_seconds} с")
            continue
        if result.returncode != 0:
            detail = (result.stderr or b"").decode("utf-8", "replace").strip()
            problems.append(f"{name}: код выхода {result.returncode}" + (f": {detail[-200:]}" if detail else ""))
            continue
        value = result.stdout.decode("utf-8", "replace").strip()
        if not value:
            problems.append(f"{name}: команда напечатала пустую строку")
            continue
        if len(value) > 65536:
            problems.append(f"{name}: вывод слишком большой ({len(value)} знаков) — это не похоже на ключ")
            continue
        values[name] = value
        os.environ[name] = value  # subprocesses — [scripts] env, MCP ${VAR} — see it too
    return values, problems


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

    # Secret sources fill the gaps the environment/.env leave; a failed
    # source warns — the existing missing-key behavior handles the rest.
    secret_values, secret_problems = resolve_secret_sources(config, env_vars)
    for problem in secret_problems:
        sys.stderr.write(f"⚠ Секреты: {problem}\n")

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
        # REEVE_MODEL (env/.env) wins; `reeve model` writes its override to
        # state.json, which applies when the env leaves the model unset.
        model=take("REEVE_MODEL") or _state_model_override(config),
        telegram_bot_token=take("REEVE_TELEGRAM_BOT_TOKEN"),
        aux_api_key=take("REEVE_AUX_API_KEY"),
        aux_base_url=take("REEVE_AUX_BASE_URL").rstrip("/"),
        aux_model=take("REEVE_AUX_MODEL"),
        fallback_api_key=take("REEVE_FALLBACK_API_KEY"),
        fallback_base_url=take("REEVE_FALLBACK_BASE_URL").rstrip("/"),
        fallback_model=take("REEVE_FALLBACK_MODEL"),
        vision_api_key=(
            take(config.vision.api_key_var) if config.vision.api_key_var
            else take("REEVE_API_KEY")
        ),
        secret_sources=secret_values,
    )
