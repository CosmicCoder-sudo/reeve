"""Runtime assembly shared by all entry points (CLI, scheduler, gateways).

Everything that turns settings into a working agent loop lives here, so
the CLI, the scheduler and the gateways drive exactly one core.
`assemble_tools` builds the registry + effective tool list for one entry
point (platform filters included); `build_loop` adds the guard, storage,
context policy and provider.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalGate, Mode, UNATTENDED_MODES
from reeve.config import Config, Settings
from reeve.core.checkpoints import build_checkpoints
from reeve.core.context import CompressionPolicy
from reeve.core.review import spawn_review
from reeve.core.vision import vision_describer
from reeve.core.webhooks import build_webhooks
from reeve.core.loop import AgentLoop
from reeve.core.prompt import build_system_prompt
from reeve.core.todos import TodoList, build_todo_tools
from reeve.pending import PendingStore
from reeve.providers.fallback import FallbackProvider
from reeve.providers.openai_compat import OpenAICompatProvider
from reeve.scheduler.store import JobStore
from reeve.scheduler.tool import build_schedule_tool
from reeve.skills import SkillsIndex, build_load_skill_tool, build_skill_manage_tool, load_skills
from reeve.tools import ToolRegistry, build_registry
from reeve.tools.ask import build_ask_owner_tool
from reeve.tools.delegate import build_delegate_task_tool
from reeve.tools.memory import build_memory_tools, load_memory_snapshot
from reeve.tools.sessions import build_session_tools
from reeve.tools.terminal import run_command
from reeve.tools.web import WebSearchConfig, configure_web_search

# Platforms that can benefit from delegation; `scheduled`/`run` cannot —
# an unattended job has no owner to report to and spends tokens on itself.
DELEGATION_PLATFORMS = ("chat", "server", "telegram")


def _network_budgets(settings: Settings) -> dict[str, float]:
    """The provider's time budgets from `[provider]`."""
    provider = settings.config.provider
    return {
        "timeout_seconds": provider.timeout_seconds,
        "first_token_seconds": provider.first_token_seconds,
        "stream_max_seconds": provider.stream_max_seconds,
    }


def make_provider(settings: Settings, model: str | None = None) -> OpenAICompatProvider:
    """Provider factory (a separate function so tests can substitute it).

    `model` overrides settings.model — the desktop model menu switches
    between models of the same endpoint without a restart."""
    return OpenAICompatProvider(
        base_url=settings.base_url,
        api_key=settings.api_key,
        model=model or settings.model,
        provider_name=settings.config.provider.name,
        **_network_budgets(settings),
    )


def build_review_hook(settings: Settings, storage: Any):
    """The loop's self-review entry: None when the feature is off
    ([memory] self_review = false)."""
    if not getattr(settings.config.memory, "self_review", False):
        return None

    def hook(session_id: str, transcript: list[Any]) -> None:
        spawn_review(settings, storage, session_id, transcript)

    return hook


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
        **_network_budgets(settings),
    )


def make_main_provider(settings: Settings, model: str | None = None) -> OpenAICompatProvider | FallbackProvider:
    """The dialog provider: primary, with the backup endpoint behind it
    when REEVE_FALLBACK_* is fully configured. `model` pins the primary's
    model (per-job schedules); the backup endpoint stays as configured."""
    primary = make_provider(settings, model=model)
    if not settings.has_fallback_provider():
        return primary
    backup = OpenAICompatProvider(
        base_url=settings.fallback_base_url,
        api_key=settings.fallback_api_key,
        model=settings.fallback_model,
        provider_name=f"{settings.config.provider.name}-fallback",
        **_network_budgets(settings),
    )
    return FallbackProvider(
        primary,
        backup,
        cooldown_seconds=settings.config.provider.fallback_cooldown_seconds,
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


def _enable(enabled: list[str], *names: str) -> None:
    """Add tools to the enabled list once (a name listed in config.toml
    must not yield a duplicated wire schema)."""
    for name in names:
        if name not in enabled:
            enabled.append(name)


@dataclass
class Assembled:
    """What assemble_tools produced for one entry point."""

    registry: ToolRegistry
    enabled: list[str]
    todo_list: TodoList
    memory_dir: Path
    skills: SkillsIndex
    child_sink: dict = field(default_factory=dict)
    kernel_box: dict = field(default_factory=lambda: {"kernel": None, "session": None})
    # Background-process registry; None when the toolset is off. The loop
    # drains completion notices from it at iteration boundaries.
    process_box: dict | None = None
    # The interrupt subtree: build_loop puts its loop here, so the
    # delegate tool can track children under the parent's scope.
    scope_box: dict = field(default_factory=lambda: {"loop": None})
    # Background delegation: finished children append their summaries, the
    # loop drains the box at iteration boundaries (None = sync-only mode).
    delegation_box: dict | None = None


def assemble_tools(
    settings: Settings,
    workdir: Path,
    storage: Any,
    *,
    platform: str = "chat",
    mode: Mode = Mode.ONESHOT,
    ask: Any = None,
    gate: Any = None,
) -> Assembled:
    """Registry + effective enabled list for one entry point.

    `platform` selects a `[tools.platforms.<name>] enabled` override when
    one is configured; the runtime-added tools (memory, recall, todos,
    scheduling, skills, ask_owner, delegation) ride along in every
    platform, exactly as without the override. `ask` is the clarify
    callback (None = nobody to ask — the tool refuses honestly).
    """
    registry = build_registry()
    configure_web_search(
        WebSearchConfig(
            provider=settings.config.web.provider,
            max_results=settings.config.web.max_results,
            region=settings.config.web.region,
            timeout_seconds=settings.config.web.timeout_seconds,
            max_fetch_chars=settings.config.web.max_fetch_chars,
        )
    )
    skills = load_skills(
        resolve_skill_paths(settings.config, workdir),
        allow=list(settings.config.skills.allow),
        block=list(settings.config.skills.block),
    )
    enabled = list(settings.config.tools.enabled)
    runtime_added: list[str] = []
    kernel_box: dict = {"kernel": None, "session": None}
    process_box: dict | None = None
    # Background delegation notices: the delegate tool appends finished
    # summaries, the loop drains the box at iteration boundaries.
    delegation_box: dict | None = None

    def register(tool: Any) -> None:
        registry.register(tool)
        runtime_added.append(tool.name)

    if settings.config.tools.terminal:
        # Off by default; when on, every command still passes the guard —
        # the tool only builds the ApprovalNeed, the gate decides.
        from reeve.tools import terminal as terminal_module

        terminal_module.sudo_policy[0] = settings.config.tools.sudo
        register(run_command)
        _enable(enabled, "run_command")

    if settings.config.tts.command.strip() or settings.config.tts.provider:
        # The agent can speak: the tool makes a workdir file, the
        # deliverable mode ships it as an attachment.
        from reeve.tools.tts import build_tts_tool

        tts_tool = build_tts_tool(settings.config.tts, settings)
        if tts_tool is not None:
            register(tts_tool)
            _enable(enabled, "text_to_speech")

    if settings.config.documents.convert_command.strip():
        # Legacy formats (.doc/.xls/...) convert through the owner's tool.
        from reeve.tools import doc_extract

        doc_extract.configure_converter(
            settings.config.documents.convert_command,
            settings.config.documents.convert_timeout_seconds,
        )

    if settings.config.images.command.strip() or settings.config.images.provider:
        # The agent can draw: the file lands in workdir/images, the
        # deliverable mode ships it as an attachment.
        from reeve.tools.images import build_images_tool

        images_tool = build_images_tool(settings.config.images, settings)
        if images_tool is not None:
            register(images_tool)
            _enable(enabled, "image_generate")

    if settings.config.tools.background:
        # Long commands with handles (Z1): starts confirmed, output in files.
        from reeve.tools.processes import build_process_tools

        process_box = {"procs": {}}
        for tool in build_process_tools(storage.path.parent / "processes", process_box):
            register(tool)
            _enable(enabled, tool.name)

    # Undo journal (Z3): every changing write/edit archives the previous
    # content; the model and the owner can restore it.
    from reeve.tools.files import configure_undo, undo_edit

    configure_undo(storage.path.parent / "undo", storage.path.parent / "undo.jsonl")
    _enable(enabled, "undo_edit")  # builtin; the journal activates here

    # MCP connectors: external tool servers, each tool behind the same guard.
    # Lazy by default: a fresh schema snapshot registers the tools without
    # spawning; the first actual call starts the server.
    def _mcp_elicit(params: dict) -> dict:
        """elicitation/create → the platform's ask callback as one free-
        text question; nobody home or a refusal is an honest decline."""
        if ask is None:
            return {"action": "decline"}
        message = str(params.get("message", "")).strip()[:1000] or "MCP-сервер запрашивает данные."
        answer = ask(message, None)
        if answer is None or not str(answer).strip():
            return {"action": "decline"}
        return {"action": "accept", "content": {"value": str(answer).strip()}}

    for server_name, server in settings.config.mcp.servers.items():
        from reeve.mcp.tools import build_mcp_tools

        for tool in build_mcp_tools(
            server_name,
            command=server.command,
            args=list(server.args),
            confirm=server.confirm,
            cwd=workdir,
            cache_path=storage.path.parent / "mcp-schema-cache.json",
            lazy=server.lazy,
            url=server.url,
            headers=dict(server.headers),
            oauth_client_id=server.oauth_client_id,
            oauth_scope=server.oauth_scope,
            elicit=_mcp_elicit,
        ):
            register(tool)
            _enable(enabled, tool.name)

    if settings.config.tools.code_execution:
        # PTC: the script's own tool calls pass the same guard (the factory
        # closes over the gate below); the call itself is always confirmed.
        from reeve.tools.code_exec import build_execute_code_tool

        register(
            build_execute_code_tool(
                registry=registry,
                gate=gate,
                storage=storage,
                workdir=workdir,
                kernel_box=kernel_box,
                timeout_seconds=settings.config.provider.timeout_seconds,
                max_tool_calls=settings.config.agent.code_max_tool_calls,
            )
        )
        _enable(enabled, "execute_code")

    # Browser tools: off by default; JS-rendered page reading over CDP,
    # every action confirmed. The session is reaped at process exit.
    if settings.config.browser.enabled:
        from reeve.tools import browser_tools as _browser_tools_module
        from reeve.tools.browser_tools import build_browser_tools

        _browser_tools_module.session_box["executable"] = settings.config.browser.executable_path
        for tool in build_browser_tools():
            register(tool)
            _enable(enabled, tool.name)

    # Self-improvement: the model can save procedures as skills. Creating a
    # skill writes inside the working folder — a free action class — and is
    # registered even when the library is empty (that is how the first
    # skill appears). load_skill only makes sense with something loaded.
    register(build_skill_manage_tool(workdir / "skills"))
    _enable(enabled, "skill_manage")
    if skills.loaded:
        register(build_load_skill_tool(skills))
        _enable(enabled, "load_skill")
        # Skill scripts: audited on every run, the guard decides by the
        # verdict — free when safe, owner's ask when cautious, refusal
        # when dangerous. Connector secrets pass only by the owner's
        # explicit `[scripts] env` naming.
        from reeve.skills.scripts_tool import build_run_script_tool

        register(build_run_script_tool(
            skills,
            env_path=settings.env_path,
            env_names=list(settings.config.scripts.env),
        ))
        _enable(enabled, "run_skill_script")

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
    register(memory_read_tool)
    register(memory_write_tool)
    _enable(enabled, "memory_read", "memory_write")

    # Cross-session recall over the same SQLite the loop writes to.
    search_tool, read_tool = build_session_tools(storage)
    register(search_tool)
    register(read_tool)
    _enable(enabled, "session_search", "session_read")

    # Clarify primitive: the ask callback decides whether anyone can
    # answer; contexts without one register it anyway for the honest refusal.
    register(build_ask_owner_tool(mode.value, ask=ask))
    _enable(enabled, "ask_owner")

    # The session todo plan (re-injected into context after compression).
    todo_list = TodoList()
    todo_read, todo_write = build_todo_tools(todo_list)
    register(todo_read)
    register(todo_write)
    _enable(enabled, "todo_read", "todo_write")

    # Image understanding ([vision]): without a vision model the tool
    # answers honestly and attachments keep the plain strip behavior.
    from reeve.core.vision import build_vision_analyze_tool

    register(build_vision_analyze_tool(settings))
    _enable(enabled, "vision_analyze")

    # Self-scheduling: the model can put future work on the calendar itself.
    # Safe by construction — every job later runs behind the unattended guard.
    register(build_schedule_tool(JobStore(settings.config.scheduler.path)))
    _enable(enabled, "schedule_job")

    # Owner subscriptions: the model can promise «скажу, когда закроется» —
    # board/incident events reach the owner's Telegram via the scheduler.
    from reeve.notify import build_notify_tools

    for tool in build_notify_tools(settings):
        register(tool)
        _enable(enabled, tool.name)

    # Delegation: a fresh-context subagent, depth 1, its own budget; its
    # token spend folds back into the parent's turn via the shared sink.
    child_sink: dict = {"usage": None, "calls": 0}
    # The interrupt subtree box: build_loop fills in the loop, the
    # delegate tool reads it to track children under the parent's scope.
    scope_box: dict = {"loop": None}

    def record_child(usage: Any, calls: int) -> None:
        child_sink["usage"] = usage
        child_sink["calls"] = child_sink.get("calls", 0) + int(calls)

    if platform in DELEGATION_PLATFORMS:
        child_enabled = [name for name in enabled if name != "delegate_task"]
        from reeve.core.worktrees import build_worktree_factory

        register(
            build_delegate_task_tool(
                settings,
                child_enabled=child_enabled,
                record=record_child,
                scope_box=scope_box,
                worktree_factory=build_worktree_factory(settings.config.agent.worktree_isolation),
                notices_box=delegation_box,
                storage=storage,
            )
        )
        _enable(enabled, "delegate_task")

    # Kanban board: orchestrator + worker tools, off by default. The same
    # set serves both roles — the store's CAS and the worker env decide.
    if settings.config.kanban.enabled:
        from reeve.kanban.pr_acceptance import make_gh_runner
        from reeve.kanban.store import KanbanStore, default_board_path
        from reeve.kanban.tools import build_kanban_tools

        board = KanbanStore(default_board_path(settings.resolve_storage_path()))
        if settings.config.kanban.required_checks:
            # PR-суждение: gh-транспорт за швом, решение — по verdict'ам CI.
            board.acceptance_runner = make_gh_runner(list(settings.config.kanban.required_checks))
        for tool in build_kanban_tools(board):
            register(tool)
            _enable(enabled, tool.name)

    # The platform override replaces the base list; runtime-added tools
    # ride along (a name the override lists explicitly stays listed once).
    platform_cfg = settings.config.tools.platforms.get(platform)
    if platform_cfg is not None and platform_cfg.enabled is not None:
        enabled = list(platform_cfg.enabled)
        _enable(enabled, *runtime_added)

    # The tool-search bridge goes last: it classifies the FINAL list and
    # hides the deferrable tools (MCP + configured cold set) behind one
    # searchable tool. The delegation child list was captured before this
    # on purpose — a fresh-context child sees the direct tools, no bridge.
    from reeve.core.tool_search import apply_tool_search

    enabled = apply_tool_search(registry, enabled, settings.config.tools)

    return Assembled(
        registry=registry,
        enabled=enabled,
        todo_list=todo_list,
        memory_dir=memory_dir,
        skills=skills,
        child_sink=child_sink,
        kernel_box=kernel_box,
        process_box=process_box,
        scope_box=scope_box,
        delegation_box=delegation_box,
    )


def build_loop(
    settings: Settings,
    mode: Mode,
    *,
    confirm: Any = None,
    workdir: Path | None = None,
    on_tool_event: Any = None,
    model: str | None = None,
    platform: str = "chat",
    ask: Any = None,
    accept_hooks: bool = False,
    iterations_limit: int | None = None,
    _enabled_override: list[str] | None = None,
    transient: bool = False,
    storage: Any = None,
) -> AgentLoop:
    """Assemble the agent core for the chosen guard mode.

    `_enabled_override` (private, for delegate_task) bypasses the config
    and platform resolution: the subagent gets exactly the parent's list
    minus itself. `transient` (private, for /btw) builds a fork without
    persistence: no session row, no lease, no audit, nothing on disk.
    """
    workdir = settings.resolve_workdir(workdir)
    from reeve.core.redact import Redactor, collect_secrets
    from reeve.core.self_protection import register_protected
    from reeve.storage import Storage

    # The runtime's own files join the self-protection set: the secrets
    # file and the live storage (with its side files) join the interpreter
    # and venv that self_protection computes on its own.
    if settings.env_path:
        register_protected(settings.env_path)
    storage_path = settings.resolve_storage_path()
    for suffix in ("", "-wal", "-shm"):
        register_protected(Path(str(storage_path) + suffix))

    # Secret hygiene: the process's known values + the owner's allowlist
    # ride on every seam (tool results, transcripts, the audit trail).
    redactor = Redactor(
        collect_secrets(
            settings.api_key,
            settings.aux_api_key,
            settings.fallback_api_key,
            settings.telegram_bot_token,
            *settings.secret_sources.values(),
        ),
        allow=list(settings.config.security.allow),
    )
    # storage injection: serve passes its process-wide shared instance
    # so every dialog loop shares ONE connection (no sibling -shm
    # universes); None -> per-instance (tests, one-shot tools).
    if storage is None:
        storage = Storage(settings.resolve_storage_path())
    storage.redactor = redactor
    gate = ApprovalGate(mode, confirm=confirm)
    assembled = assemble_tools(settings, workdir, storage, platform=platform, mode=mode, ask=ask, gate=gate)

    # Owner's shell hooks around the turn; consent prompts only in
    # interactive contexts (confirm callback present), skip otherwise.
    hooks_runner = None
    from reeve.core.hooks import HookConsent, HookRunner, parse_hook_specs

    hook_specs = parse_hook_specs(settings.config.hooks)
    if hook_specs:
        hooks_runner = HookRunner(
            hook_specs,
            consent=HookConsent(settings.resolve_storage_path().parent / "shell-hooks-allowlist.json"),
            accept=accept_hooks or settings.config.hooks.auto_accept,
            confirm=confirm,
            interactive=confirm is not None,
            cwd=workdir,
        )

    context = settings.config.context
    context_policy = None
    prune_policy = None
    if context.enabled:
        threshold = context.threshold_tokens
        if context.window_tokens > 0:
            # Compression follows the model's window: fire at 50% of it.
            threshold = max(threshold, context.window_tokens // 2)
        context_policy = CompressionPolicy(
            threshold_tokens=threshold,
            keep_recent=context.keep_recent,
            chars_per_token=context.chars_per_token,
        )
        if context.prune_tokens > 0:
            from reeve.core.prune import PrunePolicy

            prune_policy = PrunePolicy(
                trigger_tokens=context.prune_tokens,
                min_result_chars=context.prune_min_result_chars,
                min_reclaim_tokens=context.prune_min_reclaim,
                keep_recent=context.keep_recent,
                chars_per_token=context.chars_per_token,
            )
    provider_cfg = settings.config.provider
    prices = None
    if provider_cfg.input_price_per_mtokens is not None and provider_cfg.output_price_per_mtokens is not None:
        prices = (provider_cfg.input_price_per_mtokens, provider_cfg.output_price_per_mtokens)
    # The delegation override replaces the resolved list wholesale — the
    # prompt must show exactly the tools the child is wired with.
    enabled = (
        [name for name in _enabled_override if name not in ("delegate_task", "execute_code")]
        if _enabled_override is not None
        else assembled.enabled
    )
    loop = AgentLoop(
        provider=make_main_provider(settings, model=model),
        registry=assembled.registry,
        gate=gate,
        storage=storage,
        system_prompt=build_system_prompt(
            workdir,
            assembled.registry,
            enabled,
            skills=assembled.skills if assembled.skills.loaded else None,
            memory=load_memory_snapshot(assembled.memory_dir),
        ),
        workdir=workdir,
        enabled_tools=enabled,
        iterations_limit=(
            settings.config.agent.delegation_iterations_limit
            if _enabled_override is not None
            else iterations_limit
            if iterations_limit is not None
            else settings.config.agent.iterations_limit
        ),
        on_tool_event=on_tool_event,
        context_policy=context_policy,
        compression_provider=make_aux_provider(settings),
        price_per_mtokens=prices,
        todo_list=assembled.todo_list,
        memory_nudge_interval=settings.config.memory.nudge_interval,
        child_sink=assembled.child_sink,
        kernel_box=assembled.kernel_box,
        prune_policy=prune_policy,
        hooks=hooks_runner,
        process_box=assembled.process_box,
        delegation_box=assembled.delegation_box,
        context_window_tokens=context.window_tokens,
        redactor=redactor,
        transient=transient,
        checkpoints=build_checkpoints(settings),
        vision_describer=vision_describer(settings),
        webhooks=build_webhooks(settings),
        review_hook=build_review_hook(settings, storage),
    )
    # The interrupt subtree: the delegate tool reads the parent loop from
    # this box and tracks its children under the parent's scope.
    assembled.scope_box["loop"] = loop
    return loop
