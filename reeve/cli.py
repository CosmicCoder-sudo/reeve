"""Reeve entry points: `reeve chat`, `reeve run -z`, `reeve doctor`.

All commands drive the same core class (AgentLoop) and differ only in
the guard mode and the way things are displayed. User-facing messages
are in Russian.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from reeve import __version__
from reeve.approval import Mode
from reeve.config import ConfigError, Settings, load_settings
from reeve.core.loop import (
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
)
from reeve import runtime
from reeve.runtime import build_loop
from reeve.scheduler import JobError, JobStore
from reeve.scheduler.runner import run_due, run_job
from reeve.scheduler.store import Job, job_is_script, schedule_label
from reeve.statusline import WorkStatus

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


# --------------------------------------------------------------- helpers

def make_provider(settings: Settings):
    """Delegates to reeve.runtime.make_provider — the single substitution point for tests."""
    return runtime.make_provider(settings)


def _job_store(config_path: Path | None, env_path: Path | None) -> JobStore:
    settings = _load_settings_or_exit(config_path, env_path)
    return JobStore(settings.config.scheduler.path or None)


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

def _resume_session(loop, settings: Settings, *, session: str, auto: bool) -> str:
    """Adopt a saved session into the fresh loop; returns its id or "".

    `--session <id>` resumes that exact session; bare `--continue` picks
    the most recent interactive one. Nothing found is not an error — the
    dialog simply starts fresh. The audit trail stored in SQLite is the
    full uncompressed history; for very long sessions the first resumed
    turn may exceed the context window — start a new session instead.
    """
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    if session:
        if not storage.session_exists(session):
            err_console.print(f"[red]Сессия «{session}» не найдена.[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        target = session
    else:
        interactive = [
            item for item in storage.recent_sessions(limit=10) if item["mode"] == Mode.INTERACTIVE.value
        ]
        if not interactive:
            if auto:
                err_console.print("[yellow]Прошлых диалогов нет — начинаю новую сессию.[/yellow]")
            return ""
        target = interactive[0]["id"]
    transcript = storage.get_messages(target)
    try:
        loop.restore(transcript, target)
    except ValueError as exc:
        err_console.print(f"[red]Сессию «{target}» продолжить нельзя: {exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    return target


@app.command()
def chat(
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка агента (по умолчанию текущая)"),
    continue_last: bool = typer.Option(False, "--continue", "-c", help="Продолжить последнюю диалоговую сессию"),
    session: str = typer.Option("", "--session", help="Продолжить сессию с этим id"),
    accept_hooks: bool = typer.Option(False, "--accept-hooks", help="Не спрашивать согласия на shell-хуки (доверенный конфиг)"),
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

    def ask(question: str, choices: list[str]) -> str | None:
        """The ask_owner callback: numbered choices + a free-text answer."""
        console.print(f"\n[bold cyan]Вопрос агента:[/bold cyan] {question}")
        for number, choice in enumerate(choices, 1):
            console.print(f"  {number}. {choice}")
        try:
            raw = console.input("[bold]Ваш ответ (номер, свой текст, Enter — пропустить): [/bold]").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not raw:
            return None
        if choices and raw.isdigit() and 1 <= int(raw) <= len(choices):
            return choices[int(raw) - 1]
        return raw

    def on_tool_event(name: str, args: dict[str, Any], status: str, result_text: str) -> None:
        marks = {"executed": "✓", "denied": "⛔", "error": "⚠"}
        brief = result_text.splitlines()[0][:120] if result_text else ""
        console.print(f"[cyan]⚙ {name}[/cyan] {marks.get(status, '?')} [dim]{brief}[/dim]")

    loop = build_loop(
        settings, Mode.INTERACTIVE, confirm=confirm, workdir=workdir,
        platform="chat", ask=ask, accept_hooks=accept_hooks,
    )
    resumed = _resume_session(loop, settings, session=session, auto=continue_last)
    work_status = WorkStatus(console, label="Работаю")
    console.print(f"[bold]Reeve[/bold] v{__version__} · рабочая папка: {resolved_workdir}")
    if resumed:
        console.print(f"[dim]Продолжаю сессию {resumed}.[/dim]")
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
            printer = _DeltaPrinter(console, work_status)
            work_status.start()
            try:
                result = loop.run(text, stream=True, on_delta=printer)
            finally:
                work_status.stop()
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
    loop.close()  # the execute_code kernel, if one was started


class _DeltaPrinter:
    """Prints answer deltas live; stops the work animation on the first piece."""

    def __init__(self, console: Console, status: WorkStatus | None = None) -> None:
        self._console = console
        self._status = status
        self.printed = False

    def __call__(self, piece: str) -> None:
        if piece:
            if self._status is not None:
                self._status.stop()
                self._status = None
            self.printed = True
            self._console.print(piece, end="", markup=False, highlight=False)


# ------------------------------------------------------------------- run

@app.command()
def run(
    task: str = typer.Option(..., "--task", "-z", help="Задание для агента"),
    usage_file: Path | None = typer.Option(None, "--usage-file", help="Куда записать JSON-отчёт о токенах"),
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка агента (по умолчанию текущая)"),
    accept_hooks: bool = typer.Option(False, "--accept-hooks", help="Не спрашивать согласия на shell-хуки (доверенный конфиг)"),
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

    loop = build_loop(
        settings, Mode.ONESHOT, workdir=workdir, on_tool_event=on_tool_event,
        platform="run", accept_hooks=accept_hooks,
    )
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


# ---------------------------------------------------------------- history

@app.command()
def history(
    query: str = typer.Argument(..., help="Что искать в прошлых диалогах"),
    limit: int = typer.Option(20, "--limit", min=1, help="Сколько совпадений показать"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Полнотекстовый поиск по сохранённым сессиям (без модели, оффлайн).

    Ищет по точным формам слов — морфологии нет: «договор» найдётся,
    «договора» — нет.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.storage import SearchError, Storage

    storage = Storage(settings.resolve_storage_path())
    try:
        results = storage.search_sessions(query, limit=limit)
    except SearchError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    if not results:
        console.print("Совпадений нет.")
        return
    table = Table(title=f"Поиск по сессиям · «{query}»")
    table.add_column("Дата")
    table.add_column("Сессия")
    table.add_column("Роль")
    table.add_column("Совпадение")
    for item in results:
        marked = item.snippet.replace("»", "[green]").replace("«", "[/green]")
        table.add_row(item.created_at, item.session_id[:8], item.role, marked)
    console.print(table)


# ------------------------------------------------------------------- prune

@app.command()
def prune(
    days: int = typer.Option(0, "--days", min=0, help="Удалить сессии старше N дней (0 — фильтр неактивен)"),
    keep: int = typer.Option(0, "--keep", min=0, help="Всегда сохранять N самых свежих сессий (0 — без ограничений)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, что будет удалено, ничего не трогая"),
    vacuum: bool = typer.Option(True, "--vacuum/--no-vacuum", help="Сжать базу, если четверть файла — свободные страницы"),
    no_backup: bool = typer.Option(False, "--no-backup", help="Не делать резервную копию перед удалением"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Чистка истории: удалить старые незакреплённые сессии и сжать базу.

    Закреплённые сессии не удаляются никогда; архив — тоже удаляется,
    как старые данные. Перед настоящим удалением автоматически делается
    резервная копия (отключается --no-backup).
    """
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.backup import create_backup
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    try:
        will_delete = storage.prune_sessions(older_than_days=days, keep=keep, dry_run=True)["sessions"]
        if will_delete and not dry_run and not no_backup:
            archive = create_backup(settings)
            console.print(f"[dim]Резервная копия перед чисткой: {archive}[/dim]")
        counts = storage.prune_sessions(older_than_days=days, keep=keep, dry_run=dry_run)
    except ValueError as exc:
        err_console.print(f"[yellow]{exc}[/yellow]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    label = "Будет удалено" if dry_run else "Удалено"
    if counts["sessions"]:
        console.print(
            f"{label}: сессий {counts['sessions']}, сообщений {counts['messages']}, "
            f"событий инструментов {counts['tool_events']}, ходов {counts['turns']}."
        )
    else:
        console.print("Кандидатов на удаление нет.")
    if vacuum and not dry_run:
        if storage.vacuum_if_bloated():
            console.print("База сжата (VACUUM).")
        else:
            console.print("VACUUM не потребовался — свободных страниц мало.")
    storage.close()


# ------------------------------------------------------------------- model

@app.command("model")
def model_cmd(
    name: str = typer.Argument("", help="Имя модели (пусто — показать текущее состояние)"),
    reset: bool = typer.Option(False, "--reset", help="Убрать переопределение модели"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Показать или сменить модель по умолчанию (без правки config.toml).

    Переопределение хранится в state.json рядом с базой; REEVE_MODEL из
    окружения/.env всегда сильнее его. Свежие CLI-сессии подхватывают
    смену сразу, демоны — после перезапуска.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.state import StateStore

    state = StateStore(settings.resolve_storage_path().parent / "state.json")
    env_model = os.environ.get("REEVE_MODEL", "").strip()
    if reset:
        state.reset_model()
        console.print("Переопределение модели убрано: действует REEVE_MODEL из окружения/.env (если задан).")
        return
    if name.strip():
        chosen = name.strip()
        available = settings.config.models.available
        if available and chosen not in available:
            err_console.print(
                f"[red]Модели «{chosen}» нет в \\[models] available.[/red] Доступны: {', '.join(available)}"
            )
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        state.set_model(chosen)
        console.print(f"Модель по умолчанию: [bold]{chosen}[/bold] (записано в {state.path}).")
        if env_model:
            console.print(
                "[yellow]Внимание: сейчас задан REEVE_MODEL в окружении — он сильнее "
                "этой записи. Очистите переменную, чтобы переопределение заработало.[/yellow]"
            )
        console.print("[dim]Новые CLI-сессии подхватят сразу; демоны — после перезапуска.[/dim]")
        return
    if env_model:
        source = "окружение (REEVE_MODEL)"
    elif state.model_override():
        source = f"переопределение ({state.path})"
    else:
        source = "по умолчанию (.env/config)"
    console.print(f"Текущая модель: [bold]{settings.model}[/bold] — {source}")
    available = settings.config.models.available
    if available:
        console.print("Доступные (\\[models] available): " + ", ".join(available))
    else:
        console.print("[dim]Список \\[models] available пуст — заполните его в config.toml.[/dim]")


# ------------------------------------------------------------------ kanban

kanban_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Доска задач: воркеры исполняют карточки параллельно (reeve schedule — диспетчер).",
)
app.add_typer(kanban_app, name="kanban")


@kanban_app.command("list")
def kanban_list(
    status: str = typer.Option("", "--status", help="Фильтр: todo/ready/running/done/blocked"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Показать карточки доски."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.kanban.store import KanbanStore, default_board_path

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    try:
        tasks = board.list(status or None)
    finally:
        board.close()
    if not tasks:
        console.print("Карточек нет.")
        return
    table = Table(title="Канбан-доска")
    table.add_column("id")
    table.add_column("Статус")
    table.add_column("Карточка")
    table.add_column("Провалов")
    for task in tasks:
        table.add_row(task["id"], task["status"], task["title"][:60], str(task["consecutive_failures"]))
    console.print(table)


@kanban_app.command("show")
def kanban_show(
    task_id: str = typer.Argument(..., help="id карточки"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Карточка целиком: постановка, запуски, итоги, журнал."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.kanban.store import KanbanStore, default_board_path, event_lines

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    try:
        task = board.get(task_id)
        if task is None:
            err_console.print(f"[red]Карточка «{task_id}» не найдена.[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        runs = board.runs(task_id)
        events = board.events(task_id)
    finally:
        board.close()
    console.print(f"[bold]{task['title']}[/bold] · [{task['id']}] · статус: {task['status']}")
    if task["body"]:
        console.print(task["body"])
    if task["block_reason"]:
        console.print(f"[yellow]Блокировка: {task['block_reason']}[/yellow]")
    for run in runs:
        brief = f" · {run['summary'][:120]}" if run["summary"] else ""
        console.print(f"[dim]запуск {run['id'][:8]}: {run['status']}{brief}[/dim]")
    journal = event_lines(events)
    if journal:
        console.print(f"[dim]журнал:\n{journal}[/dim]")


@app.command()
def worker(
    task: str = typer.Option(..., "--task", help="id карточки канбана (привязка приходит из окружения диспетчера)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Один ход воркера канбана (запускается диспетчером, не вручную).

    Безлюдный режим: опасные действия запрещены стражем; итог карточки —
    через kanban_complete, тупик — через kanban_block.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    from reeve.kanban.dispatch import run_worker_task
    from reeve.kanban.store import KanbanStore, default_board_path

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    try:
        result = run_worker_task(task, settings, board, log=lambda msg: err_console.print(f"[dim]{msg}[/dim]"))
    finally:
        board.close()
    if result.final_text:
        console.print(result.final_text)
    raise typer.Exit(code=0 if result.completed else EXIT_TURN_NOT_COMPLETED)


@app.command()
def undo(
    path: str = typer.Option("", "--path", help="Какой файл откатить (пусто — последний изменённый агентом)"),
    list_only: bool = typer.Option(False, "--list", help="Показать журнал правок без отката"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Откатить последнюю правку файла агентом (write_file/edit_file/undo)."""
    settings = _load_settings_or_exit(config_path, env_path)
    state_dir = settings.resolve_storage_path().parent
    journal = state_dir / "undo.jsonl"
    if not journal.is_file():
        console.print("Журнал правок пуст — агент ещё не менял файлы (или undo выключен).")
        return
    if list_only:
        import json

        for line in journal.read_text(encoding="utf-8").splitlines()[-20:]:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            console.print(f"[dim]{entry.get('ts', '')[:16]}[/dim] {entry.get('tool', '')} · {entry.get('path', '')}")
        return
    from reeve.tools import files as files_mod

    files_mod.configure_undo(state_dir / "undo", journal)
    result = files_mod.undo_edit.run({"path": path}, Path.cwd())
    console.print(result)


# ------------------------------------------------------------------ backup

@app.command()
def backup(
    keep: int = typer.Option(10, "--keep", min=1, help="Сколько свежих копий хранить"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Резервная копия: снимок базы (WAL-безопасно), задания и память.

    Один zip рядом с базой (папка backups/). .env в копию не попадает.
    Восстановление: распаковать и заменить файлы при остановленных
    процессах reeve.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.backup import create_backup, prune_backups

    archive = create_backup(settings)
    removed = prune_backups(archive.parent, keep)
    note = f" · старых копий убрано: {removed}" if removed else ""
    console.print(f"Копия готова: [bold]{archive}[/bold]{note}")


# --------------------------------------------------------------- schedule

jobs_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Задания по расписанию: их исполняет фоновый цикл `reeve schedule`.",
)
app.add_typer(jobs_app, name="jobs")


@jobs_app.command("add")
def jobs_add(
    name: str = typer.Option(..., "--name", help="Имя задания (уникальное)"),
    task: str = typer.Option("", "--task", "-z", help="Задание агенту — самодостаточное, переспросить некого"),
    script: str = typer.Option("", "--script", help="Shell-команда вместо модели (без токенов; по умолчанию молча)"),
    cron: str = typer.Option("", "--cron", help='Расписание из 5 полей, например "5 7 * * *" — ежедневно в 07:05'),
    every_minutes: int = typer.Option(0, "--every-minutes", help="Интервал в минутах, например 30"),
    at: str = typer.Option("", "--at", help='Однократный запуск: "ГГГГ-ММ-ДД ЧЧ:ММ"'),
    schedule: str = typer.Option("", "--schedule", help='Расписание фразой: "ежедневно в 9:00", "каждые 30 мин", "через 2ч", "по будням в 9am"'),
    model: str = typer.Option("", "--model", help="Закрепить модель для этого задания (по умолчанию — из config.toml)"),
    context_from: str = typer.Option("", "--context-from", help="id сессии: каждый запуск продолжает её копию"),
    workdir: Path = typer.Option(Path("."), "--workdir", "-w", help="Рабочая папка задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Добавить задание по расписанию: ровно одна форма расписания и одно содержание (--task или --script)."""
    store = _job_store(config_path, env_path)
    try:
        job = store.add(
            name=name,
            task=task,
            workdir=workdir,
            cron=cron,
            every_minutes=every_minutes,
            run_at=at,
            schedule=schedule,
            script=script,
            allow_script=True,
            model=model,
            context_from=context_from,
        )
    except JobError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Создано задание [bold]{job.name}[/bold] (id {job.id}) · {schedule_label(job)}")
    console.print(f"Следующий запуск: {job.next_run_at} (локальное время) · папка: {job.workdir}")
    if script:
        console.print(
            "[dim]Скрипт исполняется напрямую, без модели и без стража: это ваша команда, "
            f"таймаут {600} с. Вывод не расходует токены.[/dim]"
        )
    else:
        console.print(
            "[dim]Исполняет: reeve schedule. Промпт задания должен быть самодостаточным — "
            "переспросить некого; опасные действия в этом режиме запрещены стражем.[/dim]"
        )


@jobs_app.command("list")
def jobs_list(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Показать задания и их состояние."""
    store = _job_store(config_path, env_path)
    jobs = store.all()
    if not jobs:
        console.print("Заданий нет. Добавьте: [bold]reeve jobs add --name … --cron … --task …[/bold]")
        return
    table = Table(title=f"Задания · {store.path}")
    table.add_column("Имя")
    table.add_column("Расписание")
    table.add_column("Задача")
    table.add_column("Вкл")
    table.add_column("Статус")
    table.add_column("Следующий запуск")
    status_colors = {"ok": "green", "error": "red", "skipped_running": "yellow"}
    for job in jobs:
        status = job.last_status or "—"
        if job.last_status in status_colors:
            status = f"[{status_colors[job.last_status]}]{job.last_status}[/]"
        task_brief = (job.script if job_is_script(job) else job.task).splitlines()[0][:48]
        table.add_row(
            job.name,
            schedule_label(job),
            task_brief,
            "✓" if job.enabled else "✗",
            status,
            job.next_run_at,
        )
    console.print(table)


@jobs_app.command("enable")
def jobs_enable(
    key: str = typer.Argument(..., help="Имя или id задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Включить задание (следующий запуск пересчитывается)."""
    store = _job_store(config_path, env_path)
    try:
        job = store.set_enabled(key, True)
        job = store.reschedule(key)
    except JobError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"[bold]{job.name}[/bold] — включено. Следующий запуск: {job.next_run_at}.")


@jobs_app.command("disable")
def jobs_disable(
    key: str = typer.Argument(..., help="Имя или id задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Выключить задание (не удаляя его)."""
    store = _job_store(config_path, env_path)
    try:
        job = store.set_enabled(key, False)
    except JobError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"[bold]{job.name}[/bold] — выключено.")


@jobs_app.command("rm")
def jobs_rm(
    key: str = typer.Argument(..., help="Имя или id задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Удалить задание."""
    store = _job_store(config_path, env_path)
    try:
        job = store.remove(key)
    except JobError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Удалено задание [bold]{job.name}[/bold] (id {job.id}).")


@jobs_app.command("run")
def jobs_run(
    key: str = typer.Argument(..., help="Имя или id задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Немедленно выполнить задание (расписание не сдвигается)."""
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    store = _job_store(config_path, env_path)
    job = store.get(key)
    if job is None:
        err_console.print(f"[red]Задание «{key}» не найдено[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Запускаю [bold]{job.name}[/bold] · папка: {job.workdir}")
    result = run_job(job, settings)
    store.mark_result(
        job.id,
        status="ok" if result.completed else "error",
        error=result.error or ("" if result.completed else f"не завершено: {result.exit_reason}"),
        session_id=result.session_id,
    )
    if result.final_text:
        print(result.final_text)
    if not result.completed:
        err_console.print(f"[yellow]Не завершено: {result.exit_reason}[/yellow]")
        raise typer.Exit(code=EXIT_TURN_NOT_COMPLETED)


@app.command()
def schedule(
    once: bool = typer.Option(False, "--once", help="Один тик и выход (для systemd-таймеров и проверки)"),
    interval: int = typer.Option(30, "--interval", min=5, help="Период тика, секунды"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Исполнять задания по расписанию (безлюдный режим; страж запрещает опасное)."""
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    store = JobStore(settings.config.scheduler.path or None)
    running: set[str] = set()
    housekeeping_state: dict = {}
    console.print(f"[bold]Reeve scheduler[/bold] · задания: {store.path} · тик {interval} с")
    console.print("[dim]Безлюдный режим: опасные действия запрещены стражем. Выход — Ctrl+C.[/dim]")

    def log(job: Job | None, status: str, brief: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        icons = {"ok": "✓", "error": "⚠", "skipped_running": "⏳"}
        if job is None:
            console.print(f"[dim]{stamp}[/dim] ⏰ {status} — {brief}")
            return
        console.print(
            f"[dim]{stamp}[/dim] ⏰ [bold]{job.name}[/bold] {icons.get(status, '?')} {status}"
            + (f" [dim]{brief[:120]}[/dim]" if brief else "")
        )

    try:
        while True:
            run_due(store, settings, running=running, log=log, housekeeping_state=housekeeping_state)
            _kanban_tick(settings, log)
            if once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        console.print("\n[dim]Планировщик остановлен.[/dim]")


def _kanban_tick(settings, log) -> None:
    """Kanban dispatch inside the scheduler daemon (off unless enabled)."""
    if not settings.config.kanban.enabled:
        return
    from reeve.kanban.dispatch import dispatch_once
    from reeve.kanban.store import KanbanStore, default_board_path

    state = getattr(_kanban_tick, "_state", None)
    if state is None:
        state = {}
        _kanban_tick._state = state  # lives as long as the daemon process
    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    try:
        dispatch_once(board, settings, state, log=lambda msg: log(None, "kanban", msg))
    finally:
        board.close()


# ------------------------------------------------------------------ serve

@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", help="Адрес привязки (по умолчанию 127.0.0.1)"),
    port: int | None = typer.Option(None, "--port", min=1, help="Порт (по умолчанию 8765)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Локальный JSON-RPC сервер (POST /rpc) для десктоп-клиентов.

    Подтверждения стража через HTTP недоступны: опасные действия
    отклоняются с объяснением модели.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    from reeve.server import serve as build_server

    server = build_server(settings, host=host, port=port)
    bound_host, bound_port = server.server_address[:2]
    console.print(f"[bold]Reeve JSON-RPC[/bold] v{__version__} · http://{bound_host}:{bound_port}/rpc")
    console.print(f"[dim]Модель: {settings.model} · рабочая папка: {settings.resolve_workdir()}[/dim]")
    if settings.config.server.token:
        console.print("[dim]Доступ по токену: включён[/dim]")
    else:
        console.print("[dim]Токен не задан — слушаю только локальный интерфейс[/dim]")
    console.print("[dim]Останов — Ctrl+C[/dim]")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\n[dim]Сервер остановлен.[/dim]")
    finally:
        server.server_close()


# --------------------------------------------------------------- pending

pending_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Отложенные записи памяти из безлюдных режимов: ревью владельца.",
)
app.add_typer(pending_app, name="pending")


def _pending_store(config_path: Path | None, env_path: Path | None):
    from reeve.pending import PendingStore
    from reeve.runtime import resolve_pending_dir

    settings = _load_settings_or_exit(config_path, env_path)
    return PendingStore(
        settings.resolve_memory_dir(), base=resolve_pending_dir(settings)
    ), settings


@pending_app.command("list")
def pending_list(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Показать отложенные записи памяти (модель предложила — владелец решает)."""
    store, _ = _pending_store(config_path, env_path)
    writes = store.list()
    if not writes:
        console.print("Отложенных записей нет.")
        return
    table = Table(title=f"Отложенные записи памяти · {store.dir}")
    table.add_column("Id")
    table.add_column("Файл")
    table.add_column("Режим")
    table.add_column("Создана")
    for write in writes:
        table.add_row(write.id, write.file, write.mode or "—", write.created_at)
    console.print(table)
    console.print("[dim]Решение: reeve pending show <id> → approve / deny.[/dim]")


@pending_app.command("show")
def pending_show(
    write_id: str = typer.Argument(..., help="Id отложенной записи"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Показать diff отложенной записи против текущего файла памяти."""
    from reeve.pending import PendingError

    store, _ = _pending_store(config_path, env_path)
    write = store.get(write_id)
    if write is None:
        err_console.print(f"[red]Отложенная запись «{write_id}» не найдена[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"[bold]{write.file}[/bold] · режим: {write.mode or '—'} · создана: {write.created_at}")
    if write.diff:
        console.print(write.diff)
    else:
        console.print("(новый файл — текущего содержимого не было)")
        console.print(write.content)


@pending_app.command("approve")
def pending_approve(
    write_id: str = typer.Argument(..., help="Id отложенной записи"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Принять запись: содержимое пишется в файл памяти."""
    from reeve.pending import PendingError

    store, _ = _pending_store(config_path, env_path)
    try:
        write = store.approve(write_id)
    except PendingError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Принято: записано в [bold]{write.file}[/bold]. Будущая сессия это увидит.")


@pending_app.command("deny")
def pending_deny(
    write_id: str = typer.Argument(..., help="Id отложенной записи"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Отклонить запись: файл памяти не меняется, запись удаляется."""
    from reeve.pending import PendingError

    store, _ = _pending_store(config_path, env_path)
    try:
        write = store.deny(write_id)
    except PendingError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Отклонено: запись {write.id} удалена, {write.file} не менялся.")


# --------------------------------------------------------------- telegram

@app.command()
def telegram(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Диалог с владельцем в Telegram + задания по расписанию.

    Бот отвечает только владельцу (telegram.owner_id в config.toml,
    REEVE_TELEGRAM_BOT_TOKEN в .env). Опасные действия страж спрашивает
    кнопками прямо в чате; выполненные задания доставляют результат
    сообщением.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if not settings.telegram_bot_token or not settings.config.telegram.owner_id.strip():
        err_console.print("[red]Telegram не настроен:[/red] нужен REEVE_TELEGRAM_BOT_TOKEN в .env")
        err_console.print("и числовой [bold]telegram.owner_id[/bold] в config.toml (id владельца).")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)

    from reeve.gateways.telegram import TelegramGateway

    try:
        gateway = TelegramGateway(settings)
    except ValueError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc

    console.print(f"[bold]Reeve Telegram[/bold] v{__version__} · владелец: {settings.config.telegram.owner_id}")
    console.print(f"[dim]Модель: {settings.model} · рабочая папка: {settings.resolve_workdir()}[/dim]")
    console.print("[dim]Посторонним бот не отвечает. Задания по расписанию — тоже отсюда. Останов — Ctrl+C.[/dim]")
    try:
        gateway.run()
    except KeyboardInterrupt:
        console.print("\n[dim]Telegram-гейтвей остановлен.[/dim]")
    finally:
        gateway.close()


# ---------------------------------------------------------------- doctor

@app.command()
def doctor(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Проверить конфигурацию и связь с провайдером (без лишних трат)."""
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

    # Effective tool set per entry point (platform overrides applied).
    try:
        from reeve.runtime import assemble_tools
        from reeve.storage import Storage

        storage = Storage(settings.resolve_storage_path())
        for platform in ("chat", "server", "telegram", "scheduled"):
            assembled = assemble_tools(
                settings,
                settings.resolve_workdir(),
                storage,
                platform=platform,
                mode=Mode.SCHEDULED if platform == "scheduled" else Mode.INTERACTIVE,
            )
            names = ", ".join(sorted(assembled.enabled))
            table.add_row(f"Инструменты ({platform})", f"{len(assembled.enabled)} шт.: {names}")
        storage.close()
    except Exception as exc:  # noqa: BLE001 — doctor must report, not crash
        table.add_row("Инструменты", f"[yellow]~[/yellow] не удалось собрать: {exc}")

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
