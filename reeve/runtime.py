"""Runtime assembly shared by all entry points (CLI, scheduler, later gateways).

Everything that turns settings into a working agent loop lives here, so
the CLI, the scheduler and future entry points drive exactly one core.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.approval import ApprovalGate, Mode, UNATTENDED_MODES
from reeve.config import Config, Settings
from reeve.core.context import CompressionPolicy
from reeve.core.loop import AgentLoop
from reeve.core.prompt import build_system_prompt
from reeve.core.todos import TodoList, build_todo_tools
from reeve.pending import PendingStore
from reeve.providers.openai_compat import OpenAICompatProvider
from reeve.skills import build_load_skill_tool, load_skills
from reeve.tools import build_registry
from reeve.tools.memory import build_memory_tools, load_memory_snapshot
from reeve.tools.sessions import build_session_tools


def make_provider(settings: Settings, model: str | None = None) -> OpenAICompatProvider:
    """Provider factory (a separate function so tests can substitute it).

    `model` overrides settings.model — the desktop model menu switches
    between models of the same endpoint without a restart."""
    return OpenAICompatProvider(
        base_url=settings.base_url,
        api_key=settings.api_key,
        model=model or settings.model,
        provider_name=settings.config.provider.name,
        timeout_seconds=settings.config.provider.timeout_seconds,
    )


def make_aux_provider(settings: Settings) -> OpenAICompatProvider | None:
    """Cheaper auxiliary provider for compression/summarization.

    All three settings must be present (REEVE_AUX_API_KEY / _BASE_URL / _MODEL);
    otherwise compression stays on the main provider.
    """
    if not settings.has_aux_provider():
        return None
    return OpenAICompatProvider(
        base_url=settings.aux_base_url,
        api_key=settings.aux_api_key,
        model=settings.aux_model,
        provider_name=f"{settings.config.provider.name}-aux",
        timeout_seconds=settings.config.provider.timeout_seconds,
    )


def resolve_skill_paths(config: Config, workdir: Path) -> list[Path]:
    """Effective skill folders: workdir/skills (if present) + configured paths."""
    paths: list[Path] = []
    default_dir = workdir / "skills"
    if default_dir.is_dir():
        paths.append(default_dir)
    for raw in config.skills.paths:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = workdir / candidate
        paths.append(candidate)
    return paths


def resolve_pending_dir(settings: Settings) -> Path:
    """Folder for staged memory writes: next to the SQLite database."""
    return settings.resolve_storage_path().parent / "pending" / "memory"


def build_loop(
    settings: Settings,
    mode: Mode,
    *,
    confirm: Any = None,
    workdir: Path | None = None,
    on_tool_event: Any = None,
) -> AgentLoop:
    """Assemble the agent core for the chosen guard mode."""
    workdir = settings.resolve_workdir(workdir)
    registry = build_registry()
    skills = load_skills(resolve_skill_paths(settings.config, workdir))
    enabled = list(settings.config.tools.enabled)
    if skills.loaded:
        # Skills exist → the tool becomes available even if not listed in config.
        registry.register(build_load_skill_tool(skills))
        if "load_skill" not in enabled:
            enabled.append("load_skill")

    gate = ApprovalGate(mode, confirm=confirm)
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())

    # Curated memory: read/write tools + a snapshot frozen into the prompt.
    # Unattended modes stage writes for the owner's review instead of
    # refusing them — the memory file changes only by the owner's decision.
    memory_dir = settings.resolve_memory_dir()
    pending_store: PendingStore | None = None
    if mode in UNATTENDED_MODES:
        pending_store = PendingStore(memory_dir, base=resolve_pending_dir(settings))
    memory_read_tool, memory_write_tool = build_memory_tools(
        memory_dir, pending=pending_store, mode=mode.value
    )
    registry.register(memory_read_tool)
    registry.register(memory_write_tool)
    enabled += ["memory_read", "memory_write"]

    # Cross-session recall over the same SQLite the loop writes to.
    search_tool, read_tool = build_session_tools(storage)
    registry.register(search_tool)
    registry.register(read_tool)
    enabled += ["session_search", "session_read"]

    # The session todo plan (re-injected into context after compression).
    todo_list = TodoList()
    todo_read, todo_write = build_todo_tools(todo_list)
    registry.register(todo_read)
    registry.register(todo_write)
    enabled += ["todo_read", "todo_write"]

    context = settings.config.context
    context_policy = None
    if context.enabled:
        context_policy = CompressionPolicy(
            threshold_tokens=context.threshold_tokens,
            keep_recent=context.keep_recent,
            chars_per_token=context.chars_per_token,
        )
    provider_cfg = settings.config.provider
    prices = None
    if provider_cfg.input_price_per_mtokens is not None and provider_cfg.output_price_per_mtokens is not None:
        prices = (provider_cfg.input_price_per_mtokens, provider_cfg.output_price_per_mtokens)
    return AgentLoop(
        provider=make_provider(settings),
        registry=registry,
        gate=gate,
        storage=storage,
        system_prompt=build_system_prompt(
            workdir,
            registry,
            enabled,
            skills=skills if skills.loaded else None,
            memory=load_memory_snapshot(memory_dir),
        ),
        workdir=workdir,
        enabled_tools=enabled,
        iterations_limit=settings.config.agent.iterations_limit,
        on_tool_event=on_tool_event,
        context_policy=context_policy,
        compression_provider=make_aux_provider(settings),
        price_per_mtokens=prices,
        todo_list=todo_list,
    )
