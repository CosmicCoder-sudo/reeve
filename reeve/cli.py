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
from rich.markup import escape
from rich.table import Table

from reeve import __version__
from reeve.approval import Mode
from reeve.config import ConfigError, Settings, load_settings, resolve_secret_sources
from reeve.core.loop import (
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
    PLAN_DIRECTIVE,
)
from reeve.core.references import expand as expand_references
from reeve import runtime
from reeve.runtime import build_loop
from reeve.scheduler import JobError, JobStore
from reeve.scheduler.runner import run_due, run_job
from reeve.i18n import t
from reeve.scheduler.store import Job, job_is_script, schedule_label
from reeve.statusline import WorkStatus

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Reeve — локальный ИИ-агент.",
)


@app.callback()
def _root_callback(
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Профиль (изолированный дом состояния): reeve profile list"
    ),
) -> None:
    """Переключение профиля: один процесс — один профиль."""
    if profile:
        from reeve.profiles import apply_profile

        try:
            apply_profile(profile)
        except ValueError as exc:
            err_console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)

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
        err_console.print(f"[red]Ошибка конфигурации:[/red] {escape(str(exc))}")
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

def _chat_shell(loop, command: str, workdir) -> None:
    """`!cmd` in chat: local shell, zero tokens, no history entry.

    The terminal tool's guard still decides (interactive confirmation);
    a 120-second cap keeps a hung command from wedging the REPL.
    """
    import subprocess

    if not command:
        return
    registry = getattr(loop, "_registry", None)
    gate = getattr(loop, "_gate", None)
    tool = registry.get("run_command") if registry is not None else None
    if tool is None or gate is None:
        err_console.print(
            "[yellow]!команды требуют включённого [tools] terminal в config.toml[/yellow]"
        )
        return
    verdict = gate.check(tool.approval({"command": command}, workdir))
    if not verdict.allowed:
        err_console.print(f"[yellow]Отказано: {escape(str(verdict.explanation or 'страж запретил'))}[/yellow]")
        return
    try:
        proc = subprocess.run(
            command, shell=True, cwd=workdir, capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        err_console.print("[yellow]!команда не уложилась в 120 с и остановлена[/yellow]")
        return
    output = ((proc.stdout or "") + (proc.stderr or "")).rstrip()
    if output:
        console.print(output, markup=False, highlight=False)
    if proc.returncode != 0:
        err_console.print(f"[yellow]код выхода {escape(str(proc.returncode))}[/yellow]")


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
            err_console.print(f"[red]Сессия «{escape(str(session))}» не найдена.[/red]")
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
        err_console.print(f"[red]Сессию «{escape(str(target))}» продолжить нельзя: {escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    return target


@app.command()
def chat(
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка агента (по умолчанию текущая)"),
    continue_last: bool = typer.Option(False, "--continue", "-c", help="Продолжить последнюю диалоговую сессию"),
    session: str = typer.Option("", "--session", help="Продолжить сессию с этим id"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Тихий режим: только вопрос и ответ, действия скрыты"),
    accept_hooks: bool = typer.Option(False, "--accept-hooks", help="Не спрашивать согласия на shell-хуки (доверенный конфиг)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Интерактивный диалог: опасные действия подтверждает владелец."""
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    resolved_workdir = settings.resolve_workdir(workdir)
    hidden_actions = 0  # --quiet: счётчик скрытых действий за ход

    def confirm(question: str) -> bool:
        # The question carries a command or a path verbatim: rich markup
        # would swallow a "[word]" fragment (grep '[a-z]' shows as grep ''),
        # so the owner would approve text they never saw in full.
        console.print(f"\n[bold yellow]СТРАЖ[/bold yellow] · {escape(question)}")
        try:
            return typer.confirm("Разрешить действие?", default=False)
        except (typer.Abort, EOFError):
            # No answer given (EOF/refusal) — that means "no".
            return False

    def ask(question: str, choices: list[str]) -> str | None:
        """The ask_owner callback: numbered choices + a free-text answer."""
        console.print(f"\n[bold cyan]Вопрос агента:[/bold cyan] {escape(question)}")
        for number, choice in enumerate(choices, 1):
            console.print(f"  {escape(str(number))}. {escape(choice)}")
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
        nonlocal hidden_actions
        if quiet:
            hidden_actions += 1
            return  # тихий режим: вопрос и ответ, действия скрыты
        marks = {"executed": "✓", "denied": "⛔", "error": "⚠"}
        brief = result_text.splitlines()[0][:120] if result_text else ""
        console.print(f"[cyan]⚙ {escape(str(name))}[/cyan] {escape(str(marks.get(status, '?')))} [dim]{escape(brief)}[/dim]")

    loop = build_loop(
        settings, Mode.INTERACTIVE, confirm=confirm, workdir=workdir,
        platform="chat", ask=ask, accept_hooks=accept_hooks,
    )
    resumed = _resume_session(loop, settings, session=session, auto=continue_last)
    work_status = WorkStatus(console, label="Работаю")
    console.print(f"[bold]Reeve[/bold] v{escape(str(__version__))} · рабочая папка: {escape(str(resolved_workdir))}")
    if resumed:
        console.print(f"[dim]Продолжаю сессию {escape(str(resumed))}.[/dim]")
    console.print("[dim]Диалог; выход — /exit, Ctrl+D. Опасные действия страж покажет и спросит.[/dim]")
    console.print("[dim]Картинка: /img путь/к/файлу.png в начале строки (можно несколько раз).[/dim]")
    console.print("[dim]План: /plan задача — ход только с планом, инструменты заморожены.[/dim]\n")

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
        # `!cmd` — shell without a model turn: no history entry, the
        # terminal tool's guard still decides, output goes to the console.
        if text.startswith("!"):
            _chat_shell(loop, text[1:].strip(), resolved_workdir)
            continue
        # /steer <text> — mid-turn guidance: queued into the RUNNING turn
        # (delivered at the next tool-tail boundary); idle → normal message.
        if text.lower().startswith("/steer "):
            guidance = text[7:].strip()
            if not guidance:
                err_console.print("[red]/steer — укажите указание: /steer глянь ещё тесты[/red]")
                continue
            from reeve.server import TurnRunner  # noqa: F401  (parity note)
            # The CLI loop runs its turn in THIS thread — steering another
            # turn needs the server; here /steer while idle queues as the
            # next message, which is what the reference surfaces do too.
            console.print("[yellow]Локальный чат исполняет ход в этом же потоке — руль доступен через сервер (chat.steer). Текст пойдёт обычным сообщением.[/yellow]")
            continue
        # /btw <question> — a side answer on a transient fork: the dialog
        # itself stays untouched, tokens land in the session's accounting.
        if text.lower().startswith("/btw "):
            question = text[5:].strip()
            if not question:
                err_console.print("[red]/btw — задайте вопрос: /btw что такое X?[/red]")
                continue
            from reeve.core.side_question import answer_side_question

            try:
                work_status.start()
                answer = answer_side_question(
                    settings, list(loop._transcript), question, workdir=resolved_workdir
                )
            except ValueError as exc:
                work_status.stop()
                err_console.print(f"[red]{escape(str(exc))}[/red]")
                continue
            finally:
                work_status.stop()
            console.print(f"[cyan]💬 /btw:[/cyan] {escape(str(answer.answer))}", markup=False, highlight=False)
            console.print(
                f"[dim]токены: вх {answer.input_tokens} · вых {answer.output_tokens} "
                f"· всего {answer.total_tokens} (в аккаунт сессии)[/dim]\n"
            )
            continue
        # /img <path> prefixes (any number) attach images to this message.
        image_paths: list[str] = []
        while text.lower().startswith("/img "):
            image_paths.append(text[5:].strip().strip('"'))
            text = console.input("[bold green]вы ›[/bold green] ").strip()
        # @file/@folder/@diff/@staged/@git/@url references join the message
        # as pasted context — owner-initiated, no guard involved.
        text = expand_references(text, resolved_workdir)
        # /plan <task> — a frozen turn: the model plans, nothing executes;
        # the owner approves, the next normal turn follows the plan.
        plan_turn = text.startswith("/plan")
        if plan_turn:
            plan_task = text[5:].strip()
            if not plan_task:
                console.print("[dim]/plan задача — составить план без исполнения: /plan перенести сайт на новый домен[/dim]\n")
                continue
            text = PLAN_DIRECTIVE + plan_task
        images = None
        if image_paths:
            from reeve.core.images import ImageError, prepare_images

            try:
                images = prepare_images(image_paths)
            except ImageError as exc:
                err_console.print(f"[red]Картинка не принята: {escape(str(exc))}[/red]")
                continue
        try:
            printer = _DeltaPrinter(console, work_status)
            work_status.start()
            try:
                hidden_actions = 0
                result = loop.run(text, stream=True, on_delta=printer, images=images, plan_only=plan_turn)
            finally:
                work_status.stop()
            if quiet and hidden_actions:
                console.print(f"[dim]{escape(str(t('quiet.hidden', count=hidden_actions)))}[/dim]")
        except KeyboardInterrupt:
            console.print("\n[dim]— ход прерван владельцем —[/dim]")
            continue
        if not printer.printed and result.final_text:
            # The provider did not stream (or the text came after tool calls).
            console.print(result.final_text, markup=False, highlight=False)
        console.print()  # end of the streamed answer
        if result.exit_reason == EXIT_PROVIDER_ERROR:
            console.print(f"[red]Ошибка провайдера:[/red] {escape(str(result.error))}\n")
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
    image: list[Path] = typer.Option([], "--image", help="Картинка к заданию (можно несколько раз)"),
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
        if status == "progress":
            # Mid-action notices (delegate batch, budget warning): no mark,
            # the text is the whole point.
            err_console.print(f"[dim]· {escape(result_text.splitlines()[0][:120])}[/dim]")
            return
        marks = {"executed": "✓", "denied": "⛔", "error": "⚠"}
        brief = result_text.splitlines()[0][:120] if result_text else ""
        err_console.print(f"[cyan]⚙ {escape(str(name))}[/cyan] {escape(str(marks.get(status, '?')))} [dim]{escape(str(brief))}[/dim]")

    loop = build_loop(
        settings, Mode.ONESHOT, workdir=workdir, on_tool_event=on_tool_event,
        platform="run", accept_hooks=accept_hooks,
    )
    images = None
    if image:
        from reeve.core.images import ImageError, prepare_images

        try:
            images = prepare_images([str(path) for path in image])
        except ImageError as exc:
            err_console.print(f"[red]Картинка не принята: {escape(str(exc))}[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
    result = loop.run(task, images=images)
    loop.close()  # session_end hooks/webhooks fire on the way out

    if result.final_text:
        print(result.final_text)

    # Exit-code taxonomy: wrappers requeue transient provider walls (75)
    # and never requeue terminal ones (78); everything else — 1.
    from reeve.core.turn_exit import exit_class, exit_code

    report = dict(result.report)
    report["exit_class"] = exit_class(result)
    if usage_file is not None:
        usage_file.parent.mkdir(parents=True, exist_ok=True)
        usage_file.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if result.completed:
        return
    if result.exit_reason == EXIT_PROVIDER_ERROR:
        err_console.print(f"[red]Ошибка провайдера:[/red] {escape(str(result.error))}")
    elif result.exit_reason == EXIT_ITERATIONS_LIMIT:
        err_console.print(
            f"[yellow]Не завершено: достигнут лимит итераций ({settings.config.agent.iterations_limit}).[/yellow]"
        )
    raise typer.Exit(code=exit_code(result))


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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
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


# ------------------------------------------------------------------- export

@app.command("export")
def export_session(
    session_id: str = typer.Argument(..., help="id сессии (достаточно префикса)"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Файл результата (по умолчанию печатается в stdout)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Выгрузить сессию в Markdown: диалог, вызовы инструментов, расход токенов.

    Модель не вызывается — всё берётся из локального хранилища."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    try:
        resolved = storage.find_session_by_prefix(session_id.strip())
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    if not resolved:
        err_console.print(f"[red]Сессия «{session_id}» не найдена.[/red] Ищите id: reeve sessions")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    document = render_session_markdown(storage, resolved)
    if out is None:
        console.print(document, markup=False, highlight=False)
        return
    out.expanduser().write_text(document, encoding="utf-8")
    console.print(f"Сессия выгружена: [bold]{escape(str(out))}[/bold]")


def render_session_markdown(storage, session_id: str) -> str:
    """The session as Markdown: metadata header, the dialog, tool calls."""
    row = storage._conn.execute(
        "SELECT id, created_at, mode, workdir, model, title FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    lines: list[str] = ["# Диалог Reeve"]
    if row is not None:
        title = (row["title"] or "").strip()
        if title:
            lines.append(f"\n**{title}**")
        lines.append(
            f"\n- Сессия: `{row['id']}`\n"
            f"- Начата: {row['created_at']}\n"
            f"- Режим: {row['mode']} · модель: {row['model'] or '—'}\n"
            f"- Рабочая папка: `{row['workdir'] or '—'}`"
        )
    lines.append("\n---\n")
    role_labels = {"user": "вы", "assistant": "Рив"}
    for message in storage.get_messages(session_id):
        if message.role == "system":
            continue
        if message.tool_calls:
            for call in message.tool_calls:
                brief = json.dumps(call.arguments, ensure_ascii=False)
                if len(brief) > 160:
                    brief = brief[:160] + "…"
                lines.append(f"> 🔧 `{call.name}` · `{brief}`")
            if not message.content:
                continue
        if message.role == "tool":
            text = (message.content or "").strip()
            if text:
                lines.append(f"> ↳ {text[:400]}{'…' if len(text) > 400 else ''}")
            continue
        label = role_labels.get(message.role, message.role)
        text = (message.content or "").strip()
        if not text:
            continue
        lines.append(f"\n**{label} ›**\n\n{text}\n")
    usage = storage.session_usage(session_id)
    if usage:
        lines.append("\n---\n")
        lines.append(
            f"**Расход**: {usage.get('input_tokens', 0)} вход · "
            f"{usage.get('output_tokens', 0)} выход · "
            f"{usage.get('api_calls', 0)} вызовов API"
        )
    return "\n".join(lines) + "\n"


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
            console.print(f"[dim]Резервная копия перед чисткой: {escape(str(archive))}[/dim]")
        counts = storage.prune_sessions(older_than_days=days, keep=keep, dry_run=dry_run)
    except ValueError as exc:
        err_console.print(f"[yellow]{escape(str(exc))}[/yellow]")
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
        console.print(f"Модель по умолчанию: [bold]{escape(str(chosen))}[/bold] (записано в {escape(str(state.path))}).")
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
    console.print(f"Текущая модель: [bold]{escape(str(settings.model))}[/bold] — {escape(str(source))}")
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
        board.recompute_ready()
        tasks = board.list(status or None)
        tree = {task["id"]: (board.parents_of(task["id"]), board.children_of(task["id"])) for task in tasks}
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
    table.add_column("Связи")
    for task in tasks:
        parents, children = tree[task["id"]]
        links = ""
        if parents:
            done = sum(1 for p in parents if p["status"] == "done")
            links += f"↑{done}/{len(parents)}"
        if children:
            links += f" ↓{len(children)}"
        table.add_row(task["id"], task["status"], task["title"][:60], str(task["consecutive_failures"]), links)
    console.print(table)


@kanban_app.command("unlink")
def kanban_unlink(
    parent_id: str = typer.Argument(..., help="id родительской карточки"),
    child_id: str = typer.Argument(..., help="id дочерней карточки"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Убрать связь родитель—ребёнок (починка ошибочной декомпозиции)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.kanban.store import BoardError, KanbanStore, default_board_path

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    try:
        board.unlink(parent_id, child_id)
    except BoardError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    finally:
        board.close()
    console.print(f"Связь {escape(str(parent_id))} → {escape(str(child_id))} убрана.")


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
            err_console.print(f"[red]Карточка «{escape(str(task_id))}» не найдена.[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        runs = board.runs(task_id)
        events = board.events(task_id)
    finally:
        board.close()
    console.print(f"[bold]{escape(str(task['title']))}[/bold] · [{escape(str(task['id']))}] · статус: {escape(str(task['status']))}")
    if task["body"]:
        console.print(task["body"])
    if task["block_reason"]:
        console.print(f"[yellow]Блокировка: {escape(str(task['block_reason']))}[/yellow]")
    for run in runs:
        brief = f" · {run['summary'][:120]}" if run["summary"] else ""
        console.print(f"[dim]запуск {escape(str(run['id'][:8]))}: {escape(str(run['status']))}{escape(str(brief))}[/dim]")
    journal = event_lines(events)
    if journal:
        console.print(f"[dim]журнал:\n{escape(str(journal))}[/dim]")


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
    from reeve.kanban.pr_acceptance import make_gh_runner
    from reeve.kanban.store import KanbanStore, default_board_path

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    if settings.config.kanban.required_checks:
        board.acceptance_runner = make_gh_runner(list(settings.config.kanban.required_checks))
    try:
        result = run_worker_task(task, settings, board, log=lambda msg: err_console.print(f"[dim]{escape(str(msg))}[/dim]"))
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
            console.print(f"[dim]{escape(str(entry.get('ts', '')[:16]))}[/dim] {escape(str(entry.get('tool', '')))} · {escape(str(entry.get('path', '')))}")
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
    console.print(f"Копия готова: [bold]{escape(str(archive))}[/bold]{escape(str(note))}")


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
    timezone: str = typer.Option("", "--tz", help='Часовой пояс cron-расписания (IANA), например "Europe/Moscow"'),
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
            timezone=timezone,
        )
    except JobError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Создано задание [bold]{escape(str(job.name))}[/bold] (id {escape(str(job.id))}) · {escape(str(schedule_label(job)))}")
    console.print(f"Следующий запуск: {escape(str(job.next_run_at))} (локальное время) · папка: {escape(str(job.workdir))}")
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


@jobs_app.command("proposals")
def jobs_proposals(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Предложения заданий от агента, ожидающие подтверждения."""
    store = _job_store(config_path, env_path)
    rows = store.proposals()
    if not rows:
        console.print("Предложений нет.")
        return
    table = Table(title=f"Предложения · {store.path}")
    table.add_column("Id")
    table.add_column("Имя")
    table.add_column("Расписание")
    table.add_column("Создано")
    for row in rows:
        form = (row.get("schedule") or row.get("cron") or row.get("run_at")
                or (f"каждые {row.get('every_minutes')} мин" if row.get("every_minutes") else "—"))
        table.add_row(row.get("id", ""), row.get("name", ""), str(form)[:40], row.get("created_at", ""))
    console.print(table)
    console.print("Подтверждение: [bold]reeve jobs approve <id>[/bold] · отказ: reeve jobs reject <id>")


@jobs_app.command("approve")
def jobs_approve(
    proposal_id: str = typer.Argument(..., help="Id предложения из reeve jobs proposals"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Превратить предложение агента в настоящее задание."""
    store = _job_store(config_path, env_path)
    try:
        job = store.approve_proposal(proposal_id.strip())
    except JobError as exc:
        err_console.print(f"[red]Ошибка:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1)
    console.print(
        f"Задание «{job.name}» (id {job.id}) создано: следующий запуск {job.next_run_at} "
        "(локальное время). Удалить: reeve jobs rm " + job.name
    )


@jobs_app.command("reject")
def jobs_reject(
    proposal_id: str = typer.Argument(..., help="Id предложения из reeve jobs proposals"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Отклонить предложение агента (без создания задания)."""
    store = _job_store(config_path, env_path)
    try:
        removed = store.reject_proposal(proposal_id.strip())
    except JobError as exc:
        err_console.print(f"[red]Ошибка:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1)
    console.print(f"Предложение «{escape(str(removed.get('name', proposal_id)))}» отклонено.")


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
    status_colors = {
        "ok": "green", "error": "red", "skipped_running": "yellow",
        "running": "cyan", "interrupted": "red", "retrying": "yellow",
    }
    for job in jobs:
        status = job.last_status or "—"
        if job.last_status in status_colors:
            status = f"[{status_colors[job.last_status]}]{job.last_status}[/]"
        task_brief = (job.script if job_is_script(job) else job.task).splitlines()[0][:48]
        # An armed re-run comes before the regular slot — say so.
        upcoming = f"{job.retry_at} (повтор)" if job.retry_at else job.next_run_at
        table.add_row(
            job.name,
            schedule_label(job),
            task_brief,
            "✓" if job.enabled else "✗",
            status,
            upcoming,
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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"[bold]{escape(str(job.name))}[/bold] — включено. Следующий запуск: {escape(str(job.next_run_at))}.")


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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"[bold]{escape(str(job.name))}[/bold] — выключено.")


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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Удалено задание [bold]{escape(job.name)}[/bold] (id {escape(str(job.id))}).")
    # Its notepad dies with it: stale cursors would lie to a future job of the same name.
    from reeve.scheduler.notepad import JobNotepad, notepad_path_for

    removed_notes = JobNotepad(notepad_path_for(store.path)).clear(job.name)
    if removed_notes:
        console.print(f"Блокнот задания очищен ({escape(str(removed_notes))} ключ(ей)).")


@jobs_app.command("notepad")
def jobs_notepad(
    name: str = typer.Argument(..., help="Имя задания"),
    action: str = typer.Argument(..., help="set | get | delete | clear"),
    key: str = typer.Argument("", help="Ключ (для set/get/delete)"),
    value: str = typer.Argument("", help="Значение (для set)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Блокнот задания: заметки (курсоры, вотермарки), приходящие в каждый запуск.

    Модель пишет сюда сама — через CLI, вызываемый терминальным инструментом.
    """
    store = _job_store(config_path, env_path)
    from reeve.scheduler.notepad import JobNotepad, NotepadError, notepad_path_for

    notepad = JobNotepad(notepad_path_for(store.path))
    try:
        if action == "set":
            notepad.set(name, key, value)
            console.print(f"Сохранено: [bold]{escape(key)}[/bold] для «{escape(name)}».")
        elif action == "get":
            notes = notepad.notes(name)
            if key not in notes:
                err_console.print(f"[red]Ключ «{escape(key)}» не найден[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            print(notes[key])
        elif action == "delete":
            if not notepad.delete(name, key):
                err_console.print(f"[red]Ключ «{escape(key)}» не найден[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            console.print(f"Удалён ключ [bold]{escape(key)}[/bold].")
        elif action == "clear":
            removed = notepad.clear(name)
            console.print(f"Блокнот «{escape(name)}» очищен ({escape(str(removed))} ключ(ей)).")
        else:
            err_console.print("[red]Действие: set | get | delete | clear[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
    except NotepadError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc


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
        err_console.print(f"[red]Задание «{escape(str(key))}» не найдено[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Запускаю [bold]{escape(str(job.name))}[/bold] · папка: {escape(str(job.workdir))}")
    result = run_job(job, settings)
    store.mark_result(
        job.id,
        status="ok" if result.completed else "error",
        error=result.error or ("" if result.completed else f"не завершено: {result.exit_reason}"),
        session_id=result.session_id,
    )
    if result.final_text:
        print(result.final_text)
    for note in getattr(result, "diagnostics", None) or []:
        err_console.print(f"[yellow]· {escape(str(note))}[/yellow]")
    if not result.completed:
        err_console.print(f"[yellow]Не завершено: {escape(str(result.exit_reason))}[/yellow]")
        raise typer.Exit(code=EXIT_TURN_NOT_COMPLETED)


@jobs_app.command("blueprints")
def jobs_blueprints() -> None:
    """Каталог готовых шаблонов заданий (установка по имени)."""
    from reeve.scheduler.blueprints import listing

    console.print(listing())


@jobs_app.command("install-blueprint")
def jobs_install_blueprint(
    name: str = typer.Argument(..., help="Имя шаблона (reeve jobs blueprints — список)"),
    workdir: Path = typer.Option(Path.cwd(), "--workdir", "-w", help="Рабочая папка задания"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Установить шаблон как настоящее задание (промпт подставится сам)."""
    from reeve.scheduler.blueprints import get_blueprint, render_task

    blueprint = get_blueprint(name.strip())
    if blueprint is None:
        err_console.print(f"[red]Шаблон «{escape(str(name))}» не найден — см. reeve jobs blueprints[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    settings = _load_settings_or_exit(config_path, env_path)
    store = _job_store(config_path, env_path)
    job = store.add(
        name=blueprint.name,
        task=render_task(blueprint, workdir.expanduser().resolve()),
        workdir=workdir.expanduser().resolve(),
        schedule=blueprint.schedule,
    )
    console.print(f"Установлено [bold]{escape(str(job.name))}[/bold] (id {escape(str(job.id))}) · {escape(str(schedule_label(job)))}")


@jobs_app.command("incidents")
def jobs_incidents(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Инциденты заданий: сгруппированные сбои с дедупликацией по подписи."""
    from reeve.scheduler.incidents import IncidentStore

    settings = _load_settings_or_exit(config_path, env_path)
    store = _job_store(config_path, env_path)
    incidents = IncidentStore(store.path)
    rows = incidents.all()
    if not rows:
        console.print("Инцидентов нет — все задания в порядке.")
        return
    for incident in rows:
        icon = "⚠" if incident.status == "detected" else "✓"
        console.print(
            f"{icon} [bold]{incident.id}[/bold] · задание {incident.job_id} · "
            f"{incident.status} · {incident.count}× · последний: {incident.last_seen_at}"
        )
        console.print(f"   [dim]{escape(str(incident.error[:160]))}[/dim]")


@jobs_app.command("ack")
def jobs_ack(
    incident_id: str = typer.Argument(..., help="id инцидента (reeve jobs incidents — список)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Признать инцидент: тишина, пока текст ошибки не изменится."""
    from reeve.scheduler.incidents import IncidentStore

    store = _job_store(config_path, env_path)
    incidents = IncidentStore(store.path)
    try:
        incident = incidents.ack(incident_id.strip())
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Инцидент [bold]{escape(str(incident.id))}[/bold] признан — уведомления замолчат, пока сбой тот же.")


@app.command()
def estop(
    action: str = typer.Argument("", help="on | off | status (пусто — статус)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Стоп-кран: не принимать новые ходы и задания; текущие не прерываются."""
    from reeve.core.estop import estop_engaged, estop_path, set_estop

    settings = _load_settings_or_exit(config_path, env_path)
    storage_dir = settings.resolve_storage_path().parent
    action = action.strip().lower()
    if action in ("", "status"):
        state = estop_engaged(storage_dir)

        marked = t("estop.state_on", path=estop_path(storage_dir)) if state else t("estop.state_off", path=estop_path(storage_dir))
        console.print(marked)
        return
    if action == "on":
        set_estop(storage_dir, True)
        console.print(f"[bold red]{escape(str(t('estop.on')))}[/bold red]")
        return
    if action == "off":
        set_estop(storage_dir, False)
        console.print(t("estop.off"))
        return
    err_console.print(f"[red]{escape(str(t('estop.bad_action')))}[/red]")
    raise typer.Exit(code=EXIT_CONFIG_ERROR)


@app.command()
def compress(
    session: str = typer.Argument("", help="id сессии (по умолчанию — последняя)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Сжать диалог сессии сейчас: сводка с якорями, оригинал не трогается.

    Результат — новая сессия-вилка со сжатым транскриптом; продолжить её:
    reeve chat --session <новый id>.
    """
    from reeve.core.context import CompressionPolicy
    from reeve.providers.base import ChatMessage
    from reeve.runtime import make_aux_provider, make_provider
    from reeve.storage import Storage

    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    storage = Storage(settings.resolve_storage_path())
    try:
        session_id = session.strip()
        if not session_id:
            recent = storage.recent_sessions(limit=1)
            if not recent:
                err_console.print("[red]Сессий нет — сжимать нечего[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            session_id = str(recent[0]["id"])
        messages = storage.get_messages(session_id)
        if len(messages) < 4:
            console.print(t("compress.short"))
            return
        context_cfg = settings.config.context
        threshold = context_cfg.threshold_tokens
        if context_cfg.window_tokens > 0:
            threshold = max(threshold, context_cfg.window_tokens // 2)
        policy = CompressionPolicy(
            threshold_tokens=threshold,
            keep_recent=context_cfg.keep_recent,
            chars_per_token=context_cfg.chars_per_token,
        )
        provider = make_aux_provider(settings) or make_provider(settings)
        outcome = policy.maybe_compress(messages, provider, force=True)
        if outcome is None:
            console.print(t("compress.nothing"))
            return
        fork_id = storage.create_session(
            mode="compressed-fork",
            workdir=str(settings.resolve_workdir(None)),
            model=provider.model,
            provider=provider.provider_name,
        )
        for message in outcome.transcript:
            storage.add_message(fork_id, message)
        before = policy.estimate_tokens(messages)
        after = policy.estimate_tokens(outcome.transcript)
        
        console.print(
            t("compress.done", source=session_id, fork=fork_id, before=before, after=after)
            + "\n" + t("compress.hint", fork=fork_id)
        )
    finally:
        storage.close()


@app.command()
def schedule(
    once: bool = typer.Option(False, "--once", help="Один тик и выход (для systemd-таймеров и проверки)"),
    interval: int = typer.Option(30, "--interval", min=5, help="Период тика, секунды"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Исполнять задания по расписанию (безлюдный режим; страж запрещает опасное)."""
    from reeve.core.startup_watchdog import arm, disarm, progress

    arm("запуск schedule")
    settings = _load_settings_or_exit(config_path, env_path)
    progress("настройки прочитаны")
    if not _require_env(settings):
        disarm()
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    store = JobStore(settings.config.scheduler.path or None)
    progress("хранилище заданий прочитано")
    running: set[str] = set()
    housekeeping_state: dict = {}
    console.print(f"[bold]Reeve scheduler[/bold] · задания: {escape(str(store.path))} · тик {escape(str(interval))} с")
    console.print("[dim]Безлюдный режим: опасные действия запрещены стражем. Выход — Ctrl+C.[/dim]")
    disarm()  # the tick loop starts: the startup window is over

    def log(job: Job | None, status: str, brief: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        icons = {"ok": "✓", "error": "⚠", "skipped_running": "⏳",
                 "retrying": "↻", "interrupted": "✖"}
        if job is None:
            console.print(f"[dim]{escape(str(stamp))}[/dim] ⏰ {escape(str(status))} — {escape(brief)}")
            return
        console.print(
            f"[dim]{stamp}[/dim] ⏰ [bold]{escape(job.name)}[/bold] {icons.get(status, '?')} {status}"
            + (f" [dim]{escape(brief[:120])}[/dim]" if brief else "")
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
    from reeve.core.startup_watchdog import arm, disarm, progress

    # Armed before anything heavy: the window guarded here is entry →
    # serve_forever, and the first thing serve does is read files (config,
    # .env, the database) that a wedged mount can stall on. An EX_SOFTWARE
    # exit is what the systemd unit's Restart=on-failure respawns on.
    arm("запуск serve")
    settings = _load_settings_or_exit(config_path, env_path)
    progress("настройки прочитаны")
    # Первый запуск: без провайдера serve всё равно стартует — мастер в
    # приложении должен с кем-то говорить. Режим настройки: setup.* RPC
    # работает, диалоги честно отказывают до подключения модели.
    setup_mode = not _require_env(settings)
    if setup_mode:
        err_console.print(
            "[yellow]Провайдер не настроен (REEVE_API_KEY/BASE_URL/MODEL пусты) — "
            "сервер ждёт мастера: подключите модель в приложении.[/yellow]"
        )
    from reeve.server import serve as build_server

    # Порт-конфликт guard: если 8765 уже держит живая systemd-служба
    # (reeve serve-install), ручной serve не должен её подменять —
    # честная подсказка вместо traceback-а. Но «занят» бывает и на
    # секунду: предшественник в restart-гонке ещё умирает. Даём порту
    # несколько секунд освободиться, прежде чем признавать чужой сервис.
    import time as _time
    import socket as _socket

    port_no = port if port is not None else settings.config.server.port
    deadline = _time.monotonic() + 6.0
    while True:
        probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        probe.settimeout(1.0)
        try:
            probe.connect(("127.0.0.1", port_no))
            probe.close()
            busy = True  # кто-то отвечает — уточним, умрёт ли
        except (ConnectionRefusedError, _socket.timeout, OSError):
            probe.close()
            busy = False  # порт свободен — поднимаем
        if not busy:
            break
        if _time.monotonic() >= deadline:
            disarm()
            console.print(
                f"[yellow]Порт {port_no} занят — вероятно, работает serve "
                "(systemd-служба или другой процесс).[/yellow]"
            )
            console.print("[dim]Статус службы: reeve serve-status · логи: journalctl --user -u reeve-serve[/dim]")
            raise typer.Exit(code=1)
        progress("порт занят — жду освобождения")
        _time.sleep(0.5)
    progress("порт свободен")

    server = build_server(settings, host=host, port=port)
    progress("сервер собран, порт занят")
    bound_host, bound_port = server.server_address[:2]
    console.print(f"[bold]Reeve JSON-RPC[/bold] v{escape(str(__version__))} · http://{escape(str(bound_host))}:{escape(str(bound_port))}/rpc")
    if setup_mode:
        console.print("[yellow]Провайдер не настроен — диалоги отклоняются, "
                      "пока мастер не сохранит ключ и модель (setup.save).[/yellow]")
    else:
        console.print(f"[dim]Модель: {escape(str(settings.model))} · рабочая папка: {escape(str(settings.resolve_workdir()))}[/dim]")
    if settings.config.server.token:
        console.print("[dim]Доступ по токену: включён[/dim]")
    else:
        console.print("[dim]Токен не задан — слушаю только локальный интерфейс[/dim]")
    from reeve.cloud.autosync import CloudAutoSync
    from reeve.cloud.credentials import load_credentials

    autosync = CloudAutoSync(
        settings,
        load_credentials(settings.resolve_storage_path()),
        log=lambda line: console.print(f"[dim]{escape(str(line))}[/dim]"),
    )
    autosync.start()

    # reeve-cloud authorization gate: one honest probe at startup (≤6 s),
    # then the hourly watchdog keeps the verdict current — a revoked
    # device locks the server within the hour, never mid-turn.
    gate = getattr(server, "gate", None)
    if gate is not None and settings.config.server.require_cloud:
        gate.validate()
        if gate.authorized:
            console.print(f"[dim]Рив Облако: устройство авторизовано ({escape(str(gate.state.account_email))})[/dim]")
        else:
            console.print(f"[yellow]Рив Облако: доступ закрыт — {escape(str(gate.state.message))}[/yellow]")
        gate.start_watchdog()
    elif gate is not None:
        console.print("[dim]Рив Облако: авторизация не требуется ([server] require_cloud = false)[/dim]")

    console.print("[dim]Останов — Ctrl+C[/dim]")
    disarm()  # the serving loop starts: the startup window is over
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\n[dim]Сервер остановлен.[/dim]")
    finally:
        if gate is not None:
            gate.stop()
        autosync.stop()
        server.server_close()


# --------------------------------------------------------------- pending

pending_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Отложенные записи памяти из безлюдных режимов: ревью владельца.",
)
app.add_typer(pending_app, name="pending")

# ---------------------------------------------------------------- webhooks_in

webhooks_app = typer.Typer(help="Входящие вебхуки: внешние сервисы шлют события агенту.")
app.add_typer(webhooks_app, name="webhooks")


@webhooks_app.command("serve")
def webhooks_serve(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Слушать входящие вебхуки ([[webhooks_in.entries]]); блокирует процесс."""
    from reeve.gateways.webhook_in import serve_webhooks

    settings = _load_settings_or_exit(config_path, env_path)
    serve_webhooks(settings)


# -------------------------------------------------------------------- notify

notify_app = typer.Typer(help="Подписки владельца на события (канбан, инциденты).")
app.add_typer(notify_app, name="notify")


@notify_app.command("list")
def notify_list(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Активные подписки и их курсоры."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.notify import NotifyStore

    store = NotifyStore(settings.config.scheduler.path or None)
    subs = store.list()
    if not subs:
        console.print("Подписок нет. Модель может оформить их (notify_subscribe) или: reeve notify add.")
        return
    for sub in subs:
        subject = sub.task_id or sub.job_id or "всё"
        cursor = sub.last_event_id or sub.last_seen_at or "—"
        console.print(f"- {escape(str(sub.id))} · {escape(str(sub.topic))} · {escape(str(subject))} · чат {escape(str(sub.chat_id))} · курсор: {escape(str(cursor))}")


@notify_app.command("add")
def notify_add(
    topic: str = typer.Option(..., "--topic", help="Тема: kanban или incidents"),
    task_id: str = typer.Option("", "--task", help="id карточки канбана (пусто — вся доска)"),
    chat_id: int | None = typer.Option(None, "--chat", help="Куда доставлять (по умолчанию telegram.owner_id)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Подписать владельца на события."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.notify import NotifyStore, default_owner_chat

    destination = chat_id if chat_id is not None else default_owner_chat(settings)
    if destination <= 0:
        err_console.print("[red]Не задан адрес доставки: telegram.owner_id в config.toml или --chat.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    store = NotifyStore(settings.config.scheduler.path or None)
    try:
        sub = store.add(topic=topic, chat_id=destination, task_id=task_id)
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Подписка {escape(str(sub.id))}: {escape(str(topic))}" + (f" · карточка {escape(str(task_id))}" if task_id else "") + f" → чат {escape(str(destination))}.")


@notify_app.command("rm")
def notify_rm(
    sub_id: str = typer.Argument(..., help="id подписки"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Снять подписку."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.notify import NotifyStore

    store = NotifyStore(settings.config.scheduler.path or None)
    if store.remove(sub_id):
        console.print(f"Подписка {escape(str(sub_id))} снята.")
    else:
        err_console.print(f"[red]Подписка «{escape(str(sub_id))}» не найдена.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)


@notify_app.command("pending")
def notify_pending(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Уведомления, ожидающие доставки (живут в общем журнале доставок)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.gateways.delivery import DeliveryLedger

    ledger = DeliveryLedger(Path(settings.resolve_storage_path()).parent / "deliveries.json")
    rows = [row for row in ledger.all() if row.status in ("pending", "attempting")]
    if not rows:
        console.print("Очередь уведомлений пуста.")
        return
    for row in rows:
        console.print(f"- \\[{escape(str(row.id[:8]))}\\] чат {escape(str(row.chat_id))} · попыток {escape(str(row.attempts))}: {escape(str(row.text[:120]))}")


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
        err_console.print(f"[red]Отложенная запись «{escape(str(write_id))}» не найдена[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"[bold]{escape(str(write.file))}[/bold] · режим: {escape(str(write.mode or '—'))} · создана: {escape(str(write.created_at))}")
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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Принято: записано в [bold]{escape(str(write.file))}[/bold]. Будущая сессия это увидит.")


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
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    console.print(f"Отклонено: запись {escape(str(write.id))} удалена, {escape(str(write.file))} не менялся.")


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
    from reeve.core.startup_watchdog import arm, disarm, progress

    arm("запуск telegram")
    settings = _load_settings_or_exit(config_path, env_path)
    progress("настройки прочитаны")
    if not _require_env(settings):
        disarm()
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if not settings.telegram_bot_token or not settings.config.telegram.owner_id.strip():
        disarm()
        err_console.print("[red]Telegram не настроен:[/red] нужен REEVE_TELEGRAM_BOT_TOKEN в .env")
        err_console.print("и числовой [bold]telegram.owner_id[/bold] в config.toml (id владельца).")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)

    from reeve.gateways.telegram import TelegramGateway

    try:
        gateway = TelegramGateway(settings)
    except ValueError as exc:
        disarm()
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    progress("гейтвей собран")

    console.print(f"[bold]Reeve Telegram[/bold] v{escape(str(__version__))} · владелец: {escape(str(settings.config.telegram.owner_id))}")
    console.print(f"[dim]Модель: {escape(str(settings.model))} · рабочая папка: {escape(str(settings.resolve_workdir()))}[/dim]")
    console.print("[dim]Посторонним бот не отвечает. Задания по расписанию — тоже отсюда. Останов — Ctrl+C.[/dim]")
    disarm()  # the poll loop starts: the startup window is over
    try:
        gateway.run()
    except KeyboardInterrupt:
        console.print("\n[dim]Telegram-гейтвей остановлен.[/dim]")
    finally:
        gateway.close()


# ---------------------------------------------------------------- doctor

approvals_app = typer.Typer(help="Сухой прогон стража: что он сделал бы с действием.")


@approvals_app.command("test")
def approvals_test(
    tool: str = typer.Option(..., "--tool", help="Имя инструмента (например write_file, run_command)"),
    args_json: str = typer.Option("{}", "--args", help='Аргументы JSON: \'{"path": "файл"}\''),
    workdir: Path | None = typer.Option(None, "--workdir", "-w", help="Рабочая папка для проверки"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Dry-run вердикт стража для действия — ничего не исполняется.

    Коды выхода: 0 — свободно/разрешено, 2 — спросил бы владельца,
    3 — отказал бы.
    """
    import json as _json

    from reeve.approval import ApprovalGate, Mode
    from reeve.tools import build_registry

    try:
        arguments = _json.loads(args_json)
        if not isinstance(arguments, dict):
            raise ValueError
    except ValueError:
        err_console.print("[red]--args должен быть JSON-объектом[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    registry = build_registry()
    tool_name = tool.strip()
    target = registry.get(tool_name)
    if target is None:
        err_console.print(f"[red]{escape(str(t('approvals.bad_tool', tool=tool)))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    # The arguments are read exactly as a real turn reads them: an unknown
    # key or an unreadable value never reaches the guard there, and the
    # dry-run must not show a verdict for a call that cannot run.
    prepared, problem = registry.prepare(tool_name, arguments)
    if problem is not None:
        err_console.print(f"[red]{escape(str(problem))}[/red]")
        err_console.print("[dim]Такой вызов до стража не доходит — правьте --args.[/dim]")
        raise typer.Exit(code=3)
    arguments = prepared
    resolved = settings_workdir(config_path, env_path, workdir)
    need = target.approval(arguments, resolved)
    if need is None:
        console.print(f"[green]0[/green] · {escape(str(t('approvals.free', tool=tool)))}")
        raise typer.Exit(code=0)
    console.print(f"Действие: [bold]{escape(str(need.title))}[/bold]\n{escape(str(need.description))}")
    gate = ApprovalGate(Mode.ONESHOT, confirm=None)  # unattended: honest refusal verdicts
    verdict = gate.check(need)
    if verdict.allowed:
        console.print(f"[green]0[/green] · разрешено: {escape(str(verdict.explanation or 'свободный класс действия'))}")
        raise typer.Exit(code=0)
    # Interactive без confirm → отказ; для ask это значит «спросил бы».
    console.print(f"[yellow]2[/yellow] · {escape(str(t('approvals.asked', detail=verdict.explanation or 'подтверждение требуется')))}")
    raise typer.Exit(code=2)


def settings_workdir(config_path, env_path, workdir):
    settings = _load_settings_or_exit(config_path, env_path)
    return settings.resolve_workdir(workdir)


app.add_typer(approvals_app, name="approvals")


# ------------------------------------------------------------------- skills

skills_app = typer.Typer(help="Навыки: список с проверкой доверия, установка из git, обновление.")
app.add_typer(skills_app, name="skills")


def _resolve_skills_roots(settings) -> list[Path]:
    from reeve.runtime import resolve_skill_paths

    return resolve_skill_paths(settings.config, settings.resolve_workdir())


def _scan_roots(settings, roots: list[Path]):
    from reeve.skills.loader import load_skills

    return load_skills(
        roots,
        allow=list(settings.config.skills.allow),
        block=list(settings.config.skills.block),
    )


@skills_app.command("list")
def skills_list(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Навыки и вердикты проверки доверия."""
    settings = _load_settings_or_exit(config_path, env_path)
    index = _scan_roots(settings, _resolve_skills_roots(settings))
    for skill in index.loaded:
        mark = "" if skill.trust == "safe" else f" [yellow]⚠ {skill.trust}[/yellow]"
        console.print(f"- {escape(str(skill.name))}{mark} · {escape(str(skill.description[:80]))}")
    for folder, reason in index.errors.items():
        console.print(f"- [red]{escape(str(folder))}[/red] · не загружен: {escape(str(reason))}")
    if not index.loaded and not index.errors:
        console.print("Навыков нет — положите папки с SKILL.md в skills/.")


@skills_app.command("scan")
def skills_scan(
    name: str = typer.Argument(..., help="Имя папки навыка в skills/"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Отчёт проверки доверия по одному навыку."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.trust import scan_skill

    for root in _resolve_skills_roots(settings):
        folder = root / name
        if folder.is_dir():
            report = scan_skill(folder)
            mark = {"safe": "green", "caution": "yellow", "dangerous": "red"}[report.verdict]
            console.print(f"[{mark}]{escape(str(report.verdict))}[/{mark}] · {escape(str(folder))}")
            for finding in report.findings:
                console.print(f"  {escape(str(finding.as_line()))}")
            if not report.findings:
                console.print("  находок нет")
            return
    err_console.print(f"[red]Папка «{escape(str(name))}» не найдена в skills/.[/red]")
    raise typer.Exit(code=EXIT_CONFIG_ERROR)


# ----------------------------------------------------------------- profiles

profile_app = typer.Typer(help="Профили: изолированные дома состояния (работа/дом).")
app.add_typer(profile_app, name="profile")


@profile_app.command("list")
def profile_list() -> None:
    """Существующие профили и активный."""
    from reeve.profiles import active_profile, list_profiles

    profiles = list_profiles()
    active = active_profile()
    if not profiles:
        console.print("Профилей нет. Создайте: reeve profile create работа")
        return
    for item in profiles:
        mark = " ← активный" if active == item["name"] else ""
        console.print(f"- {escape(str(item['name']))}{mark} · {escape(str(item['path']))}")


@profile_app.command("use")
def profile_use(
    name: str = typer.Argument(..., help="Имя профиля"),
) -> None:
    """Сделать профильsticky-умолчанием для последующих запусков."""
    from reeve.profiles import set_active

    try:
        set_active(name)
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Профиль «{escape(str(name))}» — по умолчанию для следующих запусков (текущие процессы не меняются).")


@profile_app.command("create")
def profile_create(
    name: str = typer.Argument(..., help="Имя профиля: латиница/цифры/-/_"),
    description: str = typer.Option("", "--description", help="Короткое описание назначения"),
) -> None:
    """Создать дом профиля: config.toml, .env, SOUL.md, skills/."""
    from reeve.profiles import create_profile

    try:
        home = create_profile(name, description=description)
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Профиль «{escape(str(name))}» создан: {escape(str(home))}")
    console.print("Заполните его .env и config.toml, затем: reeve --profile " + name + " doctor")


@profile_app.command("show")
def profile_show(
    name: str = typer.Argument(..., help="Имя профиля"),
) -> None:
    """Дом профиля и его содержимое."""
    from reeve.profiles import profile_home

    try:
        home = profile_home(name)
    except ValueError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if not home.exists():
        err_console.print(f"[red]Профиль «{escape(str(name))}» не создан.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    console.print(f"Дом: {escape(str(home))}")
    for item in sorted(home.iterdir()):
        console.print(f"- {escape(str(item.name))}{escape(str('' if item.is_dir() else ''))}")


mcp_app = typer.Typer(help="MCP-серверы: вход по device-flow (без браузера на этой машине).")
app.add_typer(mcp_app, name="mcp")


@mcp_app.command("login")
def mcp_login(
    name: str = typer.Argument(..., help="Имя MCP-сервера из config.toml"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Вход по device-flow: код подтверждается в браузере на любом устройстве."""
    settings = _load_settings_or_exit(config_path, env_path)
    server = settings.config.mcp.servers.get(name)
    if server is None:
        err_console.print(f"[red]MCP-сервер «{escape(str(name))}» не найден в config.toml.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if not server.url:
        err_console.print("[red]Device-flow — только для удалённых серверов (url=…).[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if not server.oauth_client_id:
        err_console.print("[red]Не задан oauth_client_id у сервера «{0}».[/red]".format(name))
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    from reeve.mcp.oauth import DeviceFlowLogin, TokenStore, discover_endpoints
    from reeve.storage import Storage

    cache_dir = Path(settings.resolve_storage_path()).parent
    endpoints = discover_endpoints(server.url)
    flow = DeviceFlowLogin(
        client_id=server.oauth_client_id,
        device_endpoint=endpoints["device"],
        token_endpoint=endpoints["token"],
        scope=server.oauth_scope,
        prompt=lambda main, note: console.print(f"[bold]{escape(str(main))}[/bold]\n[dim]{escape(str(note))}[/dim]"),
    )
    try:
        token = flow.run()
    except Exception as exc:
        err_console.print(f"[red]Вход не удался: {escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    TokenStore(cache_dir / f"mcp-token-{name}.json").save(token)
    console.print(f"Вход выполнен — токен сохранён для «{escape(str(name))}» (0600, рядом с базой).")


cloud_app = typer.Typer(help="reeve-cloud: привязка устройства и синхронизация с платформой.")
app.add_typer(cloud_app, name="cloud")


@cloud_app.command("login")
def cloud_login(
    url: str | None = typer.Option(None, "--url", help="URL платформы (иначе [cloud] url из config.toml)"),
    device_name: str = typer.Option("", "--device-name", help="Имя устройства на платформе"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Связка с платформой: код подтверждается на сайте с любого устройства."""
    settings = _load_settings_or_exit(config_path, env_path)
    platform_url = (url or settings.config.cloud.url or "").strip()
    if not platform_url:
        err_console.print(
            "[red]URL платформы не задан — укажите --url или секцию [cloud] url в config.toml.[/red]"
        )
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    import socket

    from reeve.cloud.client import CloudClient, CloudError
    from reeve.cloud.credentials import CloudCredentials, credentials_path, save_credentials
    from reeve.cloud.pairing import pair_device

    name = device_name or socket.gethostname() or "cli"
    client = CloudClient(platform_url)

    def _prompt(main: str, note: str) -> None:
        console.print(f"[bold]{escape(str(main))}[/bold]\n[dim]{escape(str(note))}[/dim]")

    try:
        approved = pair_device(client, name, prompt=_prompt)
    except CloudError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    finally:
        client.close()

    creds = CloudCredentials(
        api_url=platform_url,
        device_token=str(approved.get("deviceToken") or ""),
        device_id=str(approved.get("deviceId") or ""),
        device_name=str(approved.get("deviceName") or name),
        account_email=str(approved.get("accountEmail") or ""),
    )
    if not creds.device_token:
        err_console.print("[red]Платформа не вернула токен устройства — попробуйте ещё раз.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    storage_path = settings.resolve_storage_path()
    save_credentials(storage_path, creds)
    console.print(
        f"Устройство «{escape(creds.device_name)}» связано с платформой "
        f"({escape(creds.account_email) or 'аккаунт'}). "
        f"Токен сохранён в {credentials_path(storage_path)} (0600)."
    )


@cloud_app.command("status")
def cloud_status(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Состояние привязки: платформа, устройство, курсоры синхронизации."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.cloud.credentials import load_credentials

    creds = load_credentials(settings.resolve_storage_path())
    if not creds.linked:
        console.print("Платформа: не привязано. Для связки — `reeve cloud login --url …`.")
        return
    console.print(f"Платформа: {escape(creds.api_url)}")
    console.print(f"Аккаунт: {escape(creds.account_email) or 'неизвестен'}")
    console.print(f"Устройство: {escape(creds.device_name)} ({escape(creds.device_id) or 'без id'})")
    console.print(f"Последняя синхронизация: {creds.last_sync_at or 'ещё не выполнялась'}")
    c = creds.cursors
    console.print(
        f"Курсоры: sessions={c.sessions}, messages={c.messages}, "
        f"toolEvents={c.tool_events}, turns={c.turns}, notes={len(c.notes)}"
    )


@cloud_app.command("sync")
def cloud_sync(
    full: bool = typer.Option(False, "--full", help="Отправить всё заново (сброс курсоров)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Отправить новые данные на платформу (диалоги, журнал, отчёты, заметки)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.cloud.client import CloudError
    from reeve.cloud.credentials import SyncCursors, load_credentials, save_credentials
    from reeve.cloud.sync import sync_once

    creds = load_credentials(settings.resolve_storage_path())
    if not creds.linked:
        err_console.print("[red]Нет привязки к платформе — сначала `reeve cloud login --url …`.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if full:
        creds.cursors = SyncCursors()
    try:
        result = sync_once(settings, creds)
    except CloudError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    save_credentials(settings.resolve_storage_path(), creds)
    if result["skipped"]:
        console.print("Новых данных нет — платформа актуальна.")
        return
    counts = ", ".join(f"{name} {count}" for name, count in result["accepted"].items())
    console.print(f"Отправлено на платформу: {counts or 'только курсоры'}.")


@cloud_app.command("logout")
def cloud_logout(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Снять привязку: отозвать токен на платформе и удалить его локально."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.cloud.client import CloudClient, CloudError
    from reeve.cloud.credentials import clear_credentials, load_credentials

    creds = load_credentials(settings.resolve_storage_path())
    if creds.linked:
        client = CloudClient(creds.api_url, creds.device_token)
        try:
            client.revoke()
        except CloudError:
            console.print("[dim]Платформа недоступна — токен удалён локально, отзыв произойдёт по сроку.[/dim]")
        finally:
            client.close()
    clear_credentials(settings.resolve_storage_path())
    console.print("Привязка снята: токен устройства удалён локально.")


@app.command("stats")
def stats(
    days: int = typer.Option(7, "--days", help="За сколько дней"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Расход токенов по дням и сессиям (без обращений к модели)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.storage import Storage
    from reeve.usage import collect_usage, render_stats

    prices = None
    provider = settings.config.provider
    if provider.input_price_per_mtokens is not None and provider.output_price_per_mtokens is not None:
        prices = (provider.input_price_per_mtokens, provider.output_price_per_mtokens)
    storage = Storage(settings.resolve_storage_path())
    try:
        report = collect_usage(storage, days=max(1, days), prices=prices)
    finally:
        storage.close()
    console.print(render_stats(report), markup=False, highlight=False)


@app.command()
def email_daemon(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Email-канал: опрос IMAP → ход агента → SMTP-ответ (Ctrl+C — стоп).

    Письма только от адресов из [email] allowed; чужие, автоответчики и
    письма самому себе отбрасываются молча. Сессии работают в безлюдном
    режиме: опасные действия отказом с подсказкой (подтверждения — в
    Telegram или на десктопе).
    """
    settings = _load_settings_or_exit(config_path, env_path)
    if not _require_env(settings):
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    from reeve.gateways.email import run_email_daemon

    try:
        run_email_daemon(settings, log=lambda line: console.print(f"[dim]{escape(str(line))}[/dim]"))
    except KeyboardInterrupt:
        console.print("\n[dim]— email-канал остановлен —[/dim]")


@skills_app.command("status")
def skills_status(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Жизненный цикл навыков: давность использования, закрепления, архив."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.curator import is_pinned, read_usage

    for root in _resolve_skills_roots(settings):
        if not root.is_dir():
            continue
        for folder in sorted(root.iterdir()):
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            usage = read_usage(folder)
            last = usage.get("last_used", "—")[:16]
            state = "закреплён" if is_pinned(folder) else ("устарел" if usage.get("stale") else "активен")
            origin = f" · {usage.get('created_by')}" if usage.get("created_by") else ""
            console.print(f"- {escape(str(folder.name))} · {escape(str(state))} · использован: {escape(str(last))}{escape(str(origin))}")
        archive = root / ".archive"
        if archive.is_dir():
            for folder in sorted(archive.iterdir()):
                if folder.is_dir():
                    console.print(f"- [dim]{escape(str(folder.name))} · в архиве[/dim]")


@skills_app.command("pin")
def skills_pin(
    name: str = typer.Argument(..., help="Имя навыка"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Закрепить навык: куратор его не трогает никогда."""
    folder = _skill_folder(config_path, env_path, name)
    (folder / ".pinned").write_text("", encoding="utf-8")
    console.print(f"Навык «{escape(str(name))}» закреплён — куратор его не архивирует.")


@skills_app.command("unpin")
def skills_unpin(
    name: str = typer.Argument(..., help="Имя навыка"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Снять закрепление."""
    folder = _skill_folder(config_path, env_path, name)
    pinned = folder / ".pinned"
    if pinned.exists():
        pinned.unlink()
    console.print(f"Навык «{escape(str(name))}» снова под присмотром куратора.")


@skills_app.command("restore")
def skills_restore(
    name: str = typer.Argument(..., help="Имя навыка в архиве"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Вернуть навык из архива (счётчик простоя сбрасывается)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.curator import restore_archived

    for root in _resolve_skills_roots(settings):
        restored = restore_archived(root, name)
        if restored is not None:
            console.print(f"Навык «{escape(str(name))}» восстановлен: {escape(str(restored))}")
            return
    err_console.print(f"[red]В архиве нет навыка «{escape(str(name))}» (или живой навык с таким именем уже есть).[/red]")
    raise typer.Exit(code=EXIT_CONFIG_ERROR)


@skills_app.command("curate")
def skills_curate(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Один проход куратора вручную (то же, что делает планировщик)."""
    from datetime import datetime

    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.curator import curate_skills

    for root in _resolve_skills_roots(settings):
        report = curate_skills(
            root,
            now=datetime.now(),
            stale_days=settings.config.skills.stale_days,
            archive_days=settings.config.skills.archive_days,
        )
        console.print(f"{escape(str(root))}: {escape(str(report.summary()))}")


def _skill_folder(config_path, env_path, name: str) -> Path:
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.curator import restore_archived  # noqa: F401 (import parity)

    for root in _resolve_skills_roots(settings):
        folder = root / name
        if folder.is_dir():
            return folder
    err_console.print(f"[red]Навык «{escape(str(name))}» не найден в skills/.[/red]")
    raise typer.Exit(code=EXIT_CONFIG_ERROR)


@skills_app.command("install")
def skills_install(
    source: str = typer.Argument(..., help="git-URL репозитория или путь к локальному репозиторию"),
    name: str | None = typer.Option(None, "--name", help="Имя папки навыка (по умолчанию — имя репозитория)"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Установить навык из git-источника: клон → проверка доверия → skills/.

    «Опасное» содержимое отказывается ставить всегда; «осторожное»
    ставится с пометкой. Происхождение (источник, ревизия, контрольная
    сумма SKILL.md) пишется в origin.json внутри навыка.
    """
    import shutil
    import subprocess
    import tempfile

    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.trust import content_checksum, read_origin, scan_skill

    target_name = (name or source.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")).strip()
    if not target_name or "/" in target_name or target_name.startswith("."):
        err_console.print(f"[red]Не могу определить имя навыка из «{escape(str(source))}» — задайте --name.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    roots = _resolve_skills_roots(settings)
    target_root = roots[0] if roots else settings.resolve_workdir() / "skills"
    target = target_root / target_name
    if target.exists():
        err_console.print(f"[red]Папка «{escape(str(target))}» уже существует — удалите или переименуйте.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)

    with tempfile.TemporaryDirectory(prefix="reeve-skill-") as tmp:
        clone = Path(tmp) / "repo"
        try:
            subprocess.run(
                ["git", "clone", "--depth", "1", source, str(clone)],
                check=True, capture_output=True, timeout=120,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            err_console.print(f"[red]Клон не удался: {escape(str(exc))}[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        skill_dir = clone if (clone / "SKILL.md").is_file() else None
        if skill_dir is None:
            candidates = [p.parent for p in clone.rglob("SKILL.md")]
            if not candidates:
                err_console.print("[red]В источнике нет SKILL.md — это не репозиторий навыка.[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            if len(candidates) > 1:
                err_console.print("[red]В источнике несколько SKILL.md — уточните --name и структуру репозитория.[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            skill_dir = candidates[0]
        report = scan_skill(skill_dir)
        if report.verdict == "dangerous":
            err_console.print("[red]Установка отклонена: проверка доверия нашла опасное содержимое:[/red]")
            for finding in report.findings:
                err_console.print(f"  {escape(str(finding.as_line()))}")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        rev = ""
        try:
            rev = subprocess.run(
                ["git", "-C", str(clone), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, timeout=15,
            ).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            pass
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(skill_dir, target)
        import json as _json
        import datetime as _dt

        origin = {
            "source": source,
            "revision": rev,
            "fetched_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "checksum": content_checksum(target / "SKILL.md"),
            "verdict": report.verdict,
            "scanner": "skills-trust-v1",
        }
        (target / "origin.json").write_text(_json.dumps(origin, ensure_ascii=False, indent=1), encoding="utf-8")
    mark = "" if report.verdict == "safe" else " [yellow]⚠ осторожно — проверьте находки через reeve skills scan[/yellow]"
    console.print(f"Навык «{escape(str(target_name))}» установлен в {escape(str(target))}{mark}")


@skills_app.command("tap")
def skills_tap(
    action: str = typer.Argument(..., help="list | add | remove"),
    name: str = typer.Argument("", help="Имя тапа (для add/remove)"),
    url: str = typer.Option("", "--url", help="git-URL репозитория навыков"),
    trust: str = typer.Option("community", "--trust", help="Доверие: community | trusted"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Реестр тапов — источников навыков."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.hub import HubError, TapRegistry

    registry = TapRegistry(Path(settings.resolve_storage_path()).parent / "skills-taps.json")
    try:
        if action == "list":
            taps = registry.list()
            if not taps:
                console.print("Тапов нет. Добавьте: reeve skills tap add <имя> <url>")
                return
            for tap in taps:
                console.print(f"- {escape(str(tap.name))} · {escape(str(tap.trust))} · {escape(str(tap.url))}")
        elif action == "add":
            if not name or not url:
                err_console.print("[red]Нужны имя и url: reeve skills tap add <имя> <url>[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
            tap = registry.add(name=name, url=url, trust=trust)
            console.print(f"Тап «{escape(str(tap.name))}» добавлен ({escape(str(tap.trust))}): {escape(str(tap.url))}")
        elif action == "remove":
            if registry.remove(name):
                console.print(f"Тап «{escape(str(name))}» удалён.")
            else:
                err_console.print(f"[red]Тап «{escape(str(name))}» не найден.[/red]")
                raise typer.Exit(code=EXIT_CONFIG_ERROR)
        else:
            err_console.print("[red]Действие: list, add или remove.[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
    except HubError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)


@skills_app.command("search")
def skills_search(
    query: str = typer.Argument(..., help="Подстрока по имени или описанию навыка"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Найти навыки в зарегистрированных тапах."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.hub import TapRegistry, search_taps
    from reeve.config import default_storage_path

    registry = TapRegistry(Path(settings.resolve_storage_path()).parent / "skills-taps.json")
    taps = registry.list()
    if not taps:
        console.print("Тапов нет — добавьте: reeve skills tap add <имя> <url>")
        return
    hits = search_taps(taps, query, cache_root=Path(settings.resolve_storage_path()).parent / "hub-cache")
    if not hits:
        console.print(f"По запросу «{escape(str(query))}» ничего не найдено.")
        return
    for hit in hits:
        console.print(f"- \\[{escape(str(hit['tap']))}\\] {escape(str(hit['name']))} — {escape(str(hit['description'][:80]))}")
    console.print(f"\nУстановка: reeve skills hub-install <tap>/<имя-папки>")


@skills_app.command("hub-install")
def skills_hub_install(
    source: str = typer.Argument(..., help="Имя тапа + имя папки навыка: tap/skill-name"),
    force: bool = typer.Option(False, "--force", help="Перезаписать существующий навык"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Установить навык из тапа по имени: клон тапа → проверка → skills/."""
    import json as _json
    import shutil as _shutil
    import subprocess as _subprocess
    import tempfile as _tempfile
    import datetime as _dt
    from pathlib import Path as _Path

    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.hub import TapRegistry
    from reeve.skills.trust import content_checksum, scan_skill
    from reeve.config import default_storage_path

    if "/" not in source:
        err_console.print("[red]Формат: tap/имя-папки-навыка[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    tap_name, folder_name = source.split("/", 1)
    registry = TapRegistry(Path(settings.resolve_storage_path()).parent / "skills-taps.json")
    tap = registry.get(tap_name)
    if tap is None:
        err_console.print(f"[red]Тап «{escape(str(tap_name))}» не зарегистрирован.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    roots = _resolve_skills_roots(settings)
    target_root = roots[0] if roots else settings.resolve_workdir() / "skills"
    target = target_root / folder_name
    if target.exists() and not force:
        err_console.print(f"[red]«{escape(str(target))}» уже существует — используйте --force для перезаписи.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)

    with _tempfile.TemporaryDirectory(prefix="reeve-hub-") as tmp:
        clone = _Path(tmp) / "repo"
        try:
            _subprocess.run(
                ["git", "clone", "--depth", "1", tap.url, str(clone)],
                check=True, capture_output=True, timeout=120,
            )
        except (_subprocess.SubprocessError, OSError) as exc:
            err_console.print(f"[red]Тап не клонируется: {escape(str(exc))}[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        skill_dir = clone / folder_name
        if not (skill_dir / "SKILL.md").is_file():
            err_console.print(f"[red]В тапе нет навыка «{escape(str(folder_name))}» (нет SKILL.md).[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        report = scan_skill(skill_dir)
        if report.verdict == "dangerous":
            err_console.print("[red]Установка отклонена: опасное содержимое:[/red]")
            for finding in report.findings:
                err_console.print(f"  {escape(str(finding.as_line()))}")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        rev = ""
        try:
            rev = _subprocess.run(
                ["git", "-C", str(clone), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, timeout=15,
            ).stdout.strip()
        except (_subprocess.SubprocessError, OSError):
            pass
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            _shutil.rmtree(target)
        _shutil.copytree(skill_dir, target)
        origin = {
            "source": f"{tap.url}#{folder_name}",
            "revision": rev,
            "fetched_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "checksum": content_checksum(target / "SKILL.md"),
            "verdict": report.verdict,
            "tap": tap_name,
            "trust": tap.trust,
            "scanner": "skills-trust-v1",
        }
        (target / "origin.json").write_text(
            _json.dumps(origin, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    mark = "" if report.verdict == "safe" else " [yellow]⚠ осторожно — проверьте находки[/yellow]"
    console.print(f"Навык «{escape(str(folder_name))}» установлен из тапа «{escape(str(tap_name))}»{mark}")


@skills_app.command("update")
def skills_update(
    name: str = typer.Argument(..., help="Имя установленного навыка"),
    force: bool = typer.Option(False, "--force", help="Перезаписать локальные правки владельца"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Обновить навык из его origin.json: локальные правки защищены."""
    import hashlib
    import json as _json
    import shutil
    import subprocess
    import tempfile

    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.skills.trust import scan_skill

    roots = _resolve_skills_roots(settings)
    target = None
    for root in roots:
        candidate = root / name
        if candidate.is_dir():
            target = candidate
            break
    if target is None:
        err_console.print(f"[red]Навык «{escape(str(name))}» не найден.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    from reeve.skills.trust import read_origin

    origin = read_origin(target)
    if origin is None:
        err_console.print("[red]Навык установлен вручную (нет origin.json) — обновление невозможно.[/red]")
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    current_hash = "sha256:" + hashlib.sha256((target / "SKILL.md").read_bytes()).hexdigest()[:16]
    if current_hash != origin.get("checksum") and not force:
        err_console.print(
            "[yellow]Навык изменён вручную после установки — обновление пропущено. "
            "Перезаписать правки: reeve skills update "
            f"{name} --force[/yellow]"
        )
        raise typer.Exit(code=EXIT_CONFIG_ERROR)
    if origin.get("revision") and origin.get("source", "").startswith(("http", "git")):
        pass  # the cheap revision probe needs network; the clone below re-checks anyway
    with tempfile.TemporaryDirectory(prefix="reeve-skill-") as tmp:
        clone = Path(tmp) / "repo"
        try:
            subprocess.run(
                ["git", "clone", "--depth", "1", origin["source"], str(clone)],
                check=True, capture_output=True, timeout=120,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            err_console.print(f"[red]Клон не удался: {escape(str(exc))}[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        skill_dir = clone if (clone / "SKILL.md").is_file() else next(
            (p.parent for p in clone.rglob("SKILL.md")), None
        )
        if skill_dir is None:
            err_console.print("[red]В источнике больше нет SKILL.md — навык исчез из источника.[/red]")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        new_hash = "sha256:" + hashlib.sha256((skill_dir / "SKILL.md").read_bytes()).hexdigest()[:16]
        if new_hash == origin.get("checksum"):
            console.print("Уже актуально: источник не изменился с установки.")
            return
        report = scan_skill(skill_dir)
        if report.verdict == "dangerous":
            err_console.print("[red]Обновление отклонено: новая версия прошла проверку как опасная:[/red]")
            for finding in report.findings:
                err_console.print(f"  {escape(str(finding.as_line()))}")
            raise typer.Exit(code=EXIT_CONFIG_ERROR)
        for item in target.iterdir():
            if item.name in ("origin.json", ".git"):
                continue
            shutil.rmtree(item) if item.is_dir() else item.unlink()
        for item in skill_dir.iterdir():
            if item.name == ".git":
                continue  # the provenance record is origin.json, not the clone
            if item.is_dir():
                shutil.copytree(item, target / item.name)
            else:
                shutil.copy2(item, target / item.name)
        origin.update({
            "revision": subprocess.run(
                ["git", "-C", str(clone), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, timeout=15,
            ).stdout.strip(),
            "checksum": new_hash,
            "verdict": report.verdict,
        })
        (target / "origin.json").write_text(_json.dumps(origin, ensure_ascii=False, indent=1), encoding="utf-8")
    console.print(f"Навык «{escape(str(name))}» обновлён ({escape(str(origin['checksum']))}).")


@app.command()
def acp(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """ACP-сервер: line-JSON-RPC поверх stdio (для интеграции с редактором)."""
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.acp import run_acp_stdio

    run_acp_stdio(settings)


@app.command("serve-install")
def serve_install_cmd() -> None:
    """Установить serve как systemd user-службу (автостарт, рестарт, журнал)."""
    import sys as _sys

    from reeve.service import install as _install

    console.print(_install(Path(_sys.executable).as_posix(), Path.cwd()))


@app.command("serve-uninstall")
def serve_uninstall_cmd() -> None:
    """Остановить и удалить systemd user-службу serve."""
    from reeve.service import uninstall as _uninstall

    console.print(_uninstall())


@app.command("serve-status")
def serve_status_cmd() -> None:
    """Статус systemd user-службы serve."""
    from reeve.service import status as _status

    print(_status())


@app.command("watch-storage")
def watch_storage_cmd(
    duration: float = typer.Option(0, "--duration", help="Секунд наблюдения (0 — до Ctrl+C)"),
    state_dir: str = typer.Option("", "--state-dir", help="Каталог состояния (по умолчанию — из конфига)"),
) -> None:
    """Forensic-наблюдение за сайд-файлами базы: события -wal/-shm и держатели.

    Диагностика клинов: каждое создание/удаление сайд-файла логируется
    вместе со снимком процессов, держащих базу открытым.
    """
    from pathlib import Path as _Path
    from reeve.watch_storage import watch as _watch

    settings = _load_settings_or_exit(None, None)
    folder = _Path(state_dir) if state_dir else settings.resolve_storage_path().parent
    try:
        _watch(folder, max(1.0, float(duration)))
    except KeyboardInterrupt:
        pass


@app.command("checkpoints")
def checkpoints_cmd(
    action: str = typer.Argument("list", help="Действие: list | rollback"),
    commit: str = typer.Option("", "--hash", help="Хеш (или префикс) снимка либо его номер в списке"),
    path: str = typer.Option("", "--path", help="Восстановить один файл вместо всего дерева"),
    agent_only: bool = typer.Option(
        False, "--agent-only",
        help="Восстановить только файлы, которые писал агент (правки владельца не трогать)",
    ),
    workdir: Path = typer.Option(Path("."), "--workdir", help="Рабочая папка"),
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
) -> None:
    """Теневые снимки рабочей папки: список и откат.

    Снимки берутся автоматически перед правками файлов и опасными
    командами. rollback возвращает содержимое снимка (файлы, созданные
    позже, не удаляются); действие требует подтверждения, а перед ним
    делается снимок текущего состояния — откат можно отменить.
    """
    settings = _load_settings_or_exit(config_path, env_path)
    from reeve.core.checkpoints import CheckpointManager, build_checkpoints

    manager = build_checkpoints(settings)
    if manager is None:
        probe = CheckpointManager(store=settings.resolve_storage_path().parent / "checkpoints" / "store")
        err_console.print(f"[yellow]Снимки недоступны:[/yellow] {escape(str(probe.unsupported_reason()))}")
        raise typer.Exit(code=1)
    folder = str(workdir.resolve())
    action = action.strip().lower()
    if action == "list":
        rows = manager.list_checkpoints(folder)
        if not rows:
            console.print("Снимков для этой папки нет.")
            return
        table = Table(title=f"Снимки: {folder}")
        table.add_column("№")
        table.add_column("Хеш")
        table.add_column("Повод")
        table.add_column("Время")
        for number, row in enumerate(rows, 1):
            table.add_row(str(number), row["hash"][:12], row["reason"][:60], row["taken_at"])
        console.print(table)
        console.print("[dim]rollback --hash принимает хеш, его префикс или номер из этого списка.[/dim]")
        return
    if action == "rollback":
        if not commit.strip():
            err_console.print("Укажите --hash снимка: хеш (или его префикс) либо номер из `reeve checkpoints list`.")
            raise typer.Exit(code=1)
        rows = manager.list_checkpoints(folder)
        wanted = commit.strip()
        # A number resolves against the CURRENT list (the same order `list`
        # printed); a hash keeps naming the same snapshot forever.
        known = None
        if wanted.isdigit():
            position = int(wanted)
            if not 1 <= position <= len(rows):
                err_console.print(f"Номера {escape(str(position))} нет в списке (там {escape(str(len(rows)))} снимков).")
                raise typer.Exit(code=1)
            known = rows[position - 1]
        else:
            known = next((r for r in rows if r["hash"].startswith(wanted)), None)
        if known is None:
            err_console.print(f"Снимок «{escape(str(wanted))}» не найден в этой папке.")
            raise typer.Exit(code=1)
        only: list[str] | None = None
        if not path:
            # What the restore writes over, said BEFORE the question — and
            # which of it the agent never wrote: those are the owner's own
            # edits, the ones a rollback must not take by surprise.
            pending = manager.pending_overwrite(folder, known["hash"])
            if pending is None:
                console.print("[yellow]Не удалось определить, какие файлы изменятся.[/yellow]")
            else:
                console.print(f"Будет перезаписано или возвращено файлов: {escape(str(len(pending)))}.")
                agent = manager.agent_written(folder)
                if agent_only:
                    only = [name for name in pending if name in agent]
                    console.print(
                        f"Только файлы агента: восстановлено {len(only)}, "
                        f"пропущено {len(pending) - len(only)} (их агент не писал)."
                    )
                else:
                    foreign = [name for name in pending if name not in agent]
                    if foreign:
                        shown = ", ".join(escape(name) for name in foreign[:10])
                        more = f" … и ещё {len(foreign) - 10}" if len(foreign) > 10 else ""
                        console.print(
                            f"Из них [bold]{len(foreign)}[/bold] агент не писал — возможно, "
                            f"ваши правки: {shown}{more}."
                        )
                        console.print("[dim]Не трогать их: --agent-only.[/dim]")
        if path:
            target = f"файл «{path}»"
        elif only is not None:
            target = "только файлы, которые писал агент"
        else:
            target = "все файлы снимка"
        typer.confirm(
            f"Восстановить {target} из снимка {known['hash'][:12]} "
            f"({known['reason']}, {known['taken_at']})? Перед откатом будет сделан "
            "снимок текущего состояния.", abort=True,
        )
        back_to = manager.snapshot_before_restore(folder, known["hash"])
        result = manager.restore(folder, known["hash"], path=path.strip() or None, only=only)
        if result.get("ok"):
            console.print(f"Восстановлено: {escape(str(result['restored']))}")
            if back_to:
                console.print(
                    "Откат обратим: "
                    f"[bold]reeve checkpoints rollback --hash {back_to[:12]}[/bold] "
                    "вернёт состояние на момент отката."
                )
            else:
                err_console.print(
                    "[yellow]Снимок текущего состояния перед откатом сделать не удалось — "
                    "откат в одну сторону.[/yellow]"
                )
        else:
            err_console.print(f"[red]Ошибка:[/red] {escape(str(result.get('error')))}")
            raise typer.Exit(code=1)
        return
    err_console.print("Действие: list или rollback.")
    raise typer.Exit(code=1)


def _archived_db_verdict(archive, member: str) -> str:
    """SQLite's quick_check for the database inside a backup zip (read-only).

    `archive` is an opened zipfile.ZipFile; the annotation stays bare on
    purpose — zip files are imported locally here, and typer evaluates
    signature annotations of everything in this module.
    """
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory(prefix="reeve-doctor-") as tmp:
        extracted = Path(tmp) / Path(member).name
        extracted.write_bytes(archive.read(member))
        source = sqlite3.connect(extracted)
        try:
            row = source.execute("PRAGMA quick_check").fetchone()
            return (row[0] if row else "").strip() or "пусто"
        except sqlite3.DatabaseError as exc:
            return str(exc)[:80]
        finally:
            source.close()


@app.command()
def doctor(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
    fix: bool = typer.Option(False, "--fix", help="Исправить безопасное: права на .env и папку состояния, шаблон .env, строка в .gitignore"),
) -> None:
    """Проверить конфигурацию и связь с провайдером (без лишних трат)."""
    try:
        settings = load_settings(config_path, env_path)
    except ConfigError as exc:
        err_console.print(f"[red]Ошибка конфигурации:[/red] {escape(str(exc))}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    if fix:
        from reeve.security_audit import apply_fixes, run_audit

        applied = apply_fixes(settings, [finding.fix_id for finding in run_audit(settings) if finding.fixable])
        for line in applied:
            console.print(f"[green]исправлено:[/green] {escape(line)}")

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

    # Secret sources: the owner's tools fill the gaps; the row shows the
    # plumbing state without ever printing a value.
    if settings.config.secrets.entries:
        values, problems = resolve_secret_sources(settings.config)
        for entry in settings.config.secrets.entries:
            name = entry.name.strip()
            if name in values:
                shown = values[name]
                shown = f"{shown[:4]}…{shown[-2:]}" if len(shown) > 8 else "•••"
                table.add_row(f"Секрет {name}", f"[green]✓[/green] из команды, {shown}")
            elif any(p.startswith(f"{name}:") for p in problems):
                reason = next(p for p in problems if p.startswith(f"{name}:"))
                table.add_row(f"Секрет {name}", f"[red]✗[/red] {reason}")
                ok = False
            else:
                table.add_row(f"Секрет {name}", "[blue]i[/blue] пропущен — переменная уже задана явно")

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

    # Shell-vs-.env mismatch: a key exported in the login shell works in
    # this terminal but is invisible to `reeve serve`/telegram launched
    # by a service manager that does not read the login shell.
    try:
        import os as _os

        env_keys: set[str] = set()
        if settings.env_path and Path(settings.env_path).is_file():
            for line in Path(settings.env_path).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    env_keys.add(line.split("=", 1)[0].strip())
        shell_only = [
            name for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL",
                              "REEVE_TELEGRAM_BOT_TOKEN", "REEVE_AUX_API_KEY")
            if _os.environ.get(name) and name not in env_keys
        ]
        if shell_only:
            table.add_row(
                "Окружение",
                f"[yellow]~[/yellow] только в shell, нет в .env: {', '.join(shell_only)} — "
                "фоновые запуски (serve, telegram, systemd) их не увидят",
            )
    except Exception as exc:  # noqa: BLE001 — doctor must report, not crash
        table.add_row("Окружение", f"[yellow]~[/yellow] не удалось проверить: {exc}")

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
            note = ""
            deferred = sorted(
                name
                for name in assembled.registry.names()
                if name not in assembled.enabled and (name.startswith("mcp_") or name in settings.config.tools.defer)
            )
            if deferred:
                note = f" (за tool_search: {', '.join(deferred)})"
            table.add_row(f"Инструменты ({platform})", f"{len(assembled.enabled)} шт.: {names}{note}")
        storage.close()
    except Exception as exc:  # noqa: BLE001 — doctor must report, not crash
        table.add_row("Инструменты", f"[yellow]~[/yellow] не удалось собрать: {exc}")

    # Config hygiene: unknown keys the schema silently drops, migrations due.
    try:
        import tomllib

        from reeve.config import Config, find_config_path
        from reeve.config_migrations import CONFIG_VERSION, read_version, run_migrations, unknown_config_keys

        cfg_path = find_config_path(config_path)
        if cfg_path is not None:
            raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            unknown = unknown_config_keys(raw, Config)
            if unknown:
                table.add_row(
                    "Конфиг: неизвестные ключи",
                    f"[yellow]{', '.join(unknown)}[/yellow] — схема их игнорирует; проверьте имена",
                )
            migration = run_migrations(raw)
            if migration.applied:
                table.add_row("Конфиг: миграции", "; ".join(migration.applied))
            else:
                stamp = read_version(raw)
                state = "без штампа (считается актуальной)" if stamp is None else f"v{stamp}"
                table.add_row("Конфиг: версия схемы", f"{state}, актуальная v{CONFIG_VERSION}")
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Конфиг", f"[yellow]~ не удалось проверить: {exc}[/yellow]")

    # Integrity: the things that hold the owner's data, checked read-only.
    try:
        from reeve.storage import Storage as _Storage

        storage_path = settings.resolve_storage_path()
        probe = _Storage(storage_path)
        try:
            verdict = probe.quick_check()
            if verdict == "ok":
                sessions = probe._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                table.add_row(
                    "Хранилище (SQLite)",
                    f"[green]✓[/green] {storage_path.name} · quick_check ok · сессий: {sessions}",
                )
            else:
                detail = verdict[:90] if verdict else "нет ответа от базы"
                table.add_row("Хранилище (SQLite)", f"[red]✗[/red] {detail} — сделайте копию и пересоздайте")
                ok = False
        finally:
            probe.close()
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Хранилище (SQLite)", f"[red]✗[/red] не открывается: {exc}")
        ok = False

    # Disk: the honest test is a real 4 KiB write, not a free-space
    # figure — quotas and snapshots show headroom they will not honor.
    try:
        import errno as _errno
        import shutil as _shutil

        from reeve.core.disk_reserve import probe_write_errno

        storage_dir = settings.resolve_storage_path().parent
        free_bytes = _shutil.disk_usage(storage_dir).free
        free = f"{free_bytes / (1024 ** 3):.1f} ГБ" if free_bytes >= 1024 ** 3 else f"{free_bytes / (1024 ** 2):.1f} МБ"
        probe_errno = probe_write_errno(storage_dir)
        if probe_errno is None:
            table.add_row(
                "Диск",
                f"[green]✓[/green] свободно ~{free}, проба записи прошла ({storage_dir})",
            )
        elif probe_errno in (_errno.ENOSPC, _errno.EDQUOT):
            table.add_row(
                "Диск",
                f"[red]✗[/red] запись не проходит: диск полон или исчерпана квота "
                f"(цифрам о «свободных» {free} верить нельзя) — {storage_dir}",
            )
            ok = False
        else:
            table.add_row(
                "Диск",
                f"[yellow]~[/yellow] проба записи не прошла (errno {probe_errno}) — {storage_dir}",
            )
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Диск", f"[yellow]~ не удалось проверить: {exc}[/yellow]")

    try:
        import zipfile

        from reeve.backup import backup_dest_dir
        from reeve.tools.files import _human_size as human_size

        backups = sorted(backup_dest_dir(settings).glob("reeve-backup-*.zip"))
        if not backups:
            table.add_row("Резервная копия", "[yellow]~[/yellow] ещё не делалась — reeve backup")
        else:
            newest = backups[-1]
            try:
                with zipfile.ZipFile(newest) as zf:
                    names = zf.namelist()
                    db_member = next((n for n in names if n.endswith(".sqlite3")), None)
                    state = f"{len(backups)} шт., свежая {newest.name} ({human_size(newest.stat().st_size)})"
                    if db_member is None:
                        state += " · [yellow]без базы[/yellow]"
                    else:
                        verdict = _archived_db_verdict(zf, db_member)
                        if verdict == "ok":
                            state += " · база внутри целая"
                        else:
                            state += f" · [red]база внутри повреждена ({verdict[:60]})[/red]"
                            ok = False
                    table.add_row("Резервная копия", f"[green]✓[/green] {state}")
            except zipfile.BadZipFile:
                table.add_row("Резервная копия", f"[red]✗[/red] свежая копия повреждена: {newest.name}")
                ok = False
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Резервная копия", f"[yellow]~ не удалось проверить: {exc}[/yellow]")

    try:
        from reeve.core.checkpoints import CheckpointManager

        store = settings.resolve_storage_path().parent / "checkpoints" / "store"
        if not store.is_dir():
            table.add_row("Чекпоинты", "[yellow]~[/yellow] хранилища ещё нет — появится при первой правке файлов")
        else:
            manager = CheckpointManager(store=store)
            total = sum(1 for _ in (store / "objects").rglob("*") if _.is_file()) if (store / "objects").is_dir() else 0
            size_mb = sum(f.stat().st_size for f in store.rglob("*") if f.is_file()) // (1024 * 1024)
            cap = f"{manager.snapshot_cap} снимков/папка, {manager.store_cap_mb} МБ"
            table.add_row("Чекпоинты", f"[green]✓[/green] {total} объектов, {size_mb} МБ (лимиты: {cap})")
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Чекпоинты", f"[yellow]~ не удалось проверить: {exc}[/yellow]")

    try:
        from reeve.scheduler.notepad import JobNotepad, notepad_path_for

        store = _job_store(config_path, env_path)
        jobs = store.all()
        notes = JobNotepad(notepad_path_for(store.path))
        with_notes = sum(1 for job in jobs if notes.notes(job.name))
        table.add_row(
            "Задания",
            f"[green]✓[/green] {len(jobs)} шт. ({store.path.name}) · блокнот у {with_notes}",
        )
    except Exception as exc:  # noqa: BLE001 — reporting must not crash doctor
        table.add_row("Задания", f"[yellow]~ не удалось проверить: {exc}[/yellow]")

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


@app.command("audit")
def audit(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
    fix: bool = typer.Option(False, "--fix", help="Исправить безопасное (права, шаблон .env, .gitignore) и показать состояние после"),
) -> None:
    """Осмотр безопасности: права, секреты в конфиге, страж, навыки. Ничего не меняет (без --fix)."""
    try:
        settings = load_settings(config_path, env_path)
    except ConfigError as exc:
        err_console.print(f"[red]Ошибка конфигурации:[/red] {escape(str(exc))}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    from reeve.security_audit import apply_fixes, run_audit

    if fix:
        applied = apply_fixes(settings, [finding.fix_id for finding in run_audit(settings) if finding.fixable])
        for line in applied:
            console.print(f"[green]исправлено:[/green] {escape(line)}")
        console.print()
    findings = run_audit(settings)
    table = Table(title=f"Reeve audit · {len(findings)} проверок")
    table.add_column("Уровень")
    table.add_column("Проверка")
    table.add_column("Детали")
    icons = {"ok": "[green]✓[/green]", "info": "[blue]i[/blue]", "warn": "[yellow]![/yellow]", "fail": "[red]✗[/red]"}
    for finding in findings:
        table.add_row(icons.get(finding.level, finding.level), finding.title, finding.detail)
    console.print(table)
    failures = sum(1 for finding in findings if finding.level == "fail")
    warnings = sum(1 for finding in findings if finding.level == "warn")
    if failures or warnings:
        console.print(f"[yellow]Итог: {failures} проблем, {warnings} замечаний[/yellow]")
    else:
        console.print("[green]Итог: замечаний нет[/green]")


@app.command("selfcheck")
def selfcheck(
    config_path: Path | None = typer.Option(None, "--config", help="Путь к config.toml"),
    env_path: Path | None = typer.Option(None, "--env-file", help="Путь к .env"),
    offline: bool = typer.Option(False, "--offline", help="Без обращений к провайдеру: только локальные проверки"),
) -> None:
    """Живая самопроверка движка одним прогоном (небольшой расход токенов)."""
    try:
        settings = load_settings(config_path, env_path)
    except ConfigError as exc:
        err_console.print(f"[red]Ошибка конфигурации:[/red] {escape(str(exc))}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc

    table = Table(title="Reeve selfcheck", show_lines=False)
    table.add_column("Проба")
    table.add_column("Результат")
    ok = True

    def row(name: str, good: bool, text: str, *, critical: bool = True) -> None:
        nonlocal ok
        if not good and critical:
            ok = False
        mark = "[green]✓[/green]" if good else "[red]✗[/red]"
        table.add_row(name, f"{mark} {text}")

    # Storage: the same integrity verdict doctor reads, checked here too —
    # a selfcheck that writes nothing is not a selfcheck of the writer.
    try:
        from reeve.storage import Storage

        probe = Storage(settings.resolve_storage_path())
        try:
            verdict = probe.quick_check()
            row("Хранилище", verdict == "ok", verdict if verdict == "ok" else f"quick_check: {verdict[:80]}")
        finally:
            probe.close()
    except Exception as exc:  # noqa: BLE001 — a probe failure is the answer
        row("Хранилище", False, f"не открывается: {exc}")

    # Guard: an unattended mode must refuse a risky need, with reasons.
    try:
        from reeve.approval import ApprovalGate, ApprovalNeed, Mode

        verdict = ApprovalGate(Mode.ONESHOT).check(ApprovalNeed(title="проба", description="самопроверка"))
        refused = not verdict.allowed and "ЗАПРЕЩЕНО" in verdict.explanation
        row("Страж (безлюдный отказ)", refused, "отказ с объяснением — норма" if refused else verdict.explanation[:90])
    except Exception as exc:  # noqa: BLE001
        row("Страж", False, f"ошибка: {exc}")

    # Audit: a clean script passes, an obfuscated one is named dangerous.
    try:
        import tempfile

        from reeve.core.skill_audit import classify_script

        with tempfile.TemporaryDirectory(prefix="reeve-selfcheck-") as tmp:
            clean = Path(tmp) / "clean.py"
            clean.write_text("print(2 + 2)\n", encoding="utf-8")
            good = classify_script(clean)
            sneaky = Path(tmp) / "sneaky.py"
            sneaky.write_text("exec('print(1)')\n", encoding="utf-8")
            bad = classify_script(sneaky)
            row(
                "Аудитор скриптов",
                good.verdict == "safe" and bad.verdict == "dangerous",
                "чистый — safe, динамический — dangerous"
                if good.verdict == "safe" and bad.verdict == "dangerous"
                else f"неожиданно: {good.verdict}/{bad.verdict}",
            )
    except Exception as exc:  # noqa: BLE001
        row("Аудитор", False, f"ошибка: {exc}")

    if offline:
        table.add_row("Провайдер", "[dim]— пропущено (--offline)[/dim]")
        console.print(table)
        raise typer.Exit(code=0 if ok else EXIT_CONFIG_ERROR)

    provider = make_provider(settings)

    with console.status("Проба связи…"):
        reachable, detail = provider.ping()
    row("Связь с провайдером", reachable, detail)

    # Plain completion: the model answers, the usage comes back accounted.
    try:
        from reeve.providers.base import ChatMessage

        answer = provider.complete(
            [ChatMessage(role="user", content="Ответь одним словом: сколько будет 2+2?")]
        )
        text = (answer.message.content or "").strip()
        usage = answer.usage
        accounted = bool(usage and usage.reported and usage.total_tokens > 0)
        good = bool(text) and accounted
        row(
            "Обычный вызов",
            good,
            f"«{text[:40]}» · {usage.total_tokens if usage else 0} ток."
            if good
            else f"ответ пустой или без учёта (reported={getattr(usage, 'reported', None)})",
        )
    except Exception as exc:  # noqa: BLE001
        row("Обычный вызов", False, f"ошибка: {str(exc)[:90]}")

    # Stream: deltas actually arrive (a wedged stream dies here, not mid-turn).
    try:
        from reeve.providers.base import ChatMessage

        chunks: list[str] = []

        def on_delta(piece: str) -> None:
            chunks.append(piece)

        streamed = provider.complete(
            [ChatMessage(role="user", content="Ответь одним словом: сколько будет 3+3?")],
            stream=True,
            on_delta=on_delta,
        )
        arrived = bool(chunks) and bool((streamed.message.content or "").strip())
        row(
            "Стрим",
            arrived,
            f"{len(chunks)} дельт, «{(streamed.message.content or '').strip()[:40]}»"
            if arrived
            else "дельты не пришли",
        )
    except Exception as exc:  # noqa: BLE001
        row("Стрим", False, f"ошибка: {str(exc)[:90]}")

    # Rate-limit windows: optional — an endpoint without headers is fine.
    buckets = getattr(provider, "last_rate_limit", None)
    if buckets:
        names = ", ".join(sorted(buckets))
        table.add_row("Окна провайдера", f"[green]✓[/green] {names}")
    else:
        table.add_row("Окна провайдера", "[dim]— эндпоинт не отдаёт x-ratelimit заголовки[/dim]")

    console.print(table)
    raise typer.Exit(code=0 if ok else EXIT_CONFIG_ERROR)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
