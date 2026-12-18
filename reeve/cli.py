"""Reeve entry points: `reeve chat`, `reeve run -z`, `reeve doctor`.

All commands drive the same core class (AgentLoop) and differ only in
the guard mode and the way things are displayed. User-facing messages
are in Russian.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from reeve import __version__
from reeve.approval import ApprovalGate, Mode
from reeve.config import ConfigError, Settings, load_settings
from reeve.core.loop import (
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
    AgentLoop,
)
from reeve.core.prompt import build_system_prompt
from reeve.providers.openai_compat import OpenAICompatProvider
from reeve.skills import build_load_skill_tool, load_skills
from reeve.tools import build_registry

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Reeve — локальный ИИ-агент.",
)

console = Console()
err_console = Console(stderr=True)

EXIT_CONFIG_ERROR = 2
EXIT_TURN_NOT_COMPLETED = 1

_EXIT_COMMANDS = {"/exit", "/выход", "/quit", "/q"}


# --------------------------------------------------------------- assembly

def make_provider(settings: Settings) -> OpenAICompatProvider:
    """Provider factory (a separate function so tests can substitute it)."""
    return OpenAICompatProvider(
        base_url=settings.base_url,
        api_key=settings.api_key,
        model=settings.model,
        provider_name=settings.config.provider.name,
        timeout_seconds=settings.config.provider.timeout_seconds,
    )


def make_loop(
    settings: Settings,
    mode: Mode,
    confirm: Any = None,
    workdir: Path | None = None,
    on_tool_event: Any = None,
) -> AgentLoop:
    """Core factory for the chosen mode."""
    workdir = settings.resolve_workdir(workdir)
    registry = build_registry()
    skills = load_skills(_skill_paths(settings.config, workdir))
    enabled = list(settings.config.tools.enabled)
    if skills.loaded:
        # Skills exist → the tool becomes available even if not listed in config.
        registry.register(build_load_skill_tool(skills))
        if "load_skill" not in enabled:
            enabled.append("load_skill")
    gate = ApprovalGate(mode, confirm=confirm)
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    return AgentLoop(
        provider=make_provider(settings),
        registry=registry,
        gate=gate,
        storage=storage,
        system_prompt=build_system_prompt(
            workdir, registry, enabled, skills=skills if skills.loaded else None
        ),
        workdir=workdir,
        enabled_tools=enabled,
        iterations_limit=settings.config.agent.iterations_limit,
        on_tool_event=on_tool_event,
    )


def _skill_paths(config: Any, workdir: Path) -> list[Path]:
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


def _load_settings_or_exit(config_path: Path | None, env_path: Path | None) -> Settings:
    try:
        return load_settings(config_path, env_path)
    except ConfigError as exc:
        err_console.print(f"[red]Ошибка конфигурации:[/red] {exc}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc


def _require_env(settings: Settings) -> bool:
    missing = settings.missing_env()
    if missing:
        err_console.print("[red]Не хватает настроек провайдера:[/red] " + ", ".join(missing))
        err_console.print("Скопируйте [bold].env.example[/bold] в [bold].env[/bold] и заполните:")
        err_console.print("  REEVE_API_KEY, REEVE_BASE_URL, REEVE_MODEL")
        return False
    return True


# ------------------------------------------------------------------ chat

@app.command()
def chat(
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка агента (по умолчанию текущая)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Интерактивный диалог: опасные действия подтверждает владелец."""
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    resolved_workdir = settings.resolve_workdir(workdir)

    def confirm(question: str) -> bool:
        console.print(f"\n[bold yellow]СТРАЖ[/bold yellow] · {question}")
        try:
            return typer.confirm("Разрешить действие?", default=False)
        except (typer.Abort, EOFError):
            # No answer given (EOF/refusal) — that means "no".
            return False

    def on_tool_event(name: str, args: dict[str, Any], status: str, result_text: str) -> None:
        marks = {"executed": "✓", "denied": "⛔", "error": "⚠"}
        brief = result_text.splitlines()[0][:120] if result_text else ""
        console.print(f"[cyan]⚙ {name}[/cyan] {marks.get(status, '?')} [dim]{brief}[/dim]")

    loop = make_loop(settings, Mode.INTERACTIVE, confirm=confirm, workdir=workdir)
    console.print(f"[bold]Reeve[/bold] v{__version__} · рабочая папка: {resolved_workdir}")
    console.print("[dim]Диалог; выход — /exit, Ctrl+D. Опасные действия страж покажет и спросит.[/dim]\n")

    while True:
        try:
            text = console.input("[bold green]вы ›[/bold green] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break
        if not text:
            continue
        if text.lower() in _EXIT_COMMANDS:
            break
        try:
            printer = _DeltaPrinter(console)
            result = loop.run(text, stream=True, on_delta=printer)
        except KeyboardInterrupt:
            console.print("\n[dim]— ход прерван владельцем —[/dim]")
            continue
        if not printer.printed and result.final_text:
            # The provider did not stream (or the text came after tool calls).
            console.print(result.final_text, markup=False, highlight=False)
        console.print()  # end of the streamed answer
        if result.exit_reason == EXIT_PROVIDER_ERROR:
            console.print(f"[red]Ошибка провайдера:[/red] {result.error}\n")
        elif result.exit_reason == EXIT_ITERATIONS_LIMIT:
            console.print(
                f"[yellow]Ход не завершён: достигнут лимит итераций "
                f"({settings.config.agent.iterations_limit}).[/yellow]\n"
            )
        else:
            console.print(
                f"[dim]токены: вх {result.usage.input_tokens} · вых {result.usage.output_tokens} "
                f"· всего {result.usage.total_tokens}[/dim]\n"
            )


class _DeltaPrinter:
    """Prints answer deltas live; remembers whether it printed anything."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self.printed = False

    def __call__(self, piece: str) -> None:
        if piece:
            self.printed = True
            self._console.print(piece, end="", markup=False, highlight=False)


# ------------------------------------------------------------------- run

@app.command()
def run(
    task: str = typer.Option(..., "--task", "-z", help="Задание для агента"),
    usage_file: Path | None = typer.Option(None, "--usage-file", help="Куда записать JSON-отчёт о токенах"),
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка агента (по умолчанию текущая)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Одноразовое задание: ответ в stdout, отчёт о токенах в JSON.

    Безлюдный режим: опасные действия запрещены (модель получает объяснение).
    """
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)

    def on_tool_event(name: str, args: dict[str, Any], status: str, result_text: str) -> None:
        marks = {"executed": "✓", "denied": "⛔", "error": "⚠"}
        brief = result_text.splitlines()[0][:120] if result_text else ""
        err_console.print(f"[cyan]⚙ {name}[/cyan] {marks.get(status, '?')} [dim]{brief}[/dim]")

    loop = make_loop(settings, Mode.ONESHOT, workdir=workdir, on_tool_event=on_tool_event)
    result = loop.run(task)

    if result.final_text:
        print(result.final_text)

    if usage_file is not None:
        usage_file.parent.mkdir(parents=True, exist_ok=True)
        usage_file.write_text(
            json.dumps(result.report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if result.exit_reason == EXIT_PROVIDER_ERROR:
        err_console.print(f"[red]Ошибка провайдера:[/red] {result.error}")
        raise typer.Exit(code=EXIT_TURN_NOT_COMPLETED)
    if result.exit_reason == EXIT_ITERATIONS_LIMIT:
        err_console.print(
            f"[yellow]Не завершено: достигнут лимит итераций ({settings.config.agent.iterations_limit}).[/yellow]"
        )
        raise typer.Exit(code=EXIT_TURN_NOT_COMPLETED)
    if result.exit_reason != EXIT_FINAL_TEXT:  # safety net for the future
        raise typer.Exit(code=EXIT_TURN_NOT_COMPLETED)


# ---------------------------------------------------------------- doctor

@app.command()
def doctor(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Проверить конфигурацию и связь с провайдером (без лишних трат)."""
    from rich.table import Table

    try:
        settings = load_settings(config_path, env_path)
    except ConfigError as exc:
        err_console.print(f"[red]Ошибка конфигурации:[/red] {exc}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc

    table = Table(title=f"Reeve doctor v{__version__}", show_lines=False)
    table.add_column("Проверка")
    table.add_column("Результат")

    ok = True

    if settings.config_path:
        table.add_row("Конфигурация", f"[green]✓[/green] {settings.config_path}")
    else:
        table.add_row("Конфигурация", "[yellow]~[/yellow] config.toml не найден — значения по умолчанию")

    if settings.env_path:
        table.add_row(".env", f"[green]✓[/green] {settings.env_path}")
    else:
        table.add_row(".env", "[yellow]~[/yellow] не найден — заполните REEVE_* в окружении")

    for name, value, hint in (
        ("REEVE_API_KEY", settings.api_key, "ключ из кабинета провайдера"),
        ("REEVE_BASE_URL", settings.base_url, "адрес API вместе с /v1"),
        ("REEVE_MODEL", settings.model, "имя модели"),
    ):
        if value:
            shown = value if name != "REEVE_API_KEY" else f"{value[:4]}…{value[-2:]}" if len(value) > 8 else "•••"
            table.add_row(name, f"[green]✓[/green] {shown}")
        else:
            table.add_row(name, f"[red]✗[/red] пусто — {hint}")
            ok = False

    if ok:
        provider = make_provider(settings)
        with console.status("Связываюсь с провайдером…"):
            reachable, detail = provider.ping()
        if reachable:
            table.add_row("Связь с провайдером", f"[green]✓[/green] {detail} ({settings.config.provider.name})")
        else:
            table.add_row("Связь с провайдером", f"[red]✗[/red] {detail}")
            ok = False
    else:
        table.add_row("Связь с провайдером", "[dim]— пропущено: не хватает настроек[/dim]")

    console.print(table)
    raise typer.Exit(code=0 if ok else EXIT_CONFIG_ERROR)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
