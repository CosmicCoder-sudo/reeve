#!/usr/bin/env python3
"""Прогон проверочных вопросов через движок Reeve с замером расхода токенов.

    python3 validation/run.py --list
    python3 validation/run.py --dry-run
    python3 validation/run.py --only q01,q05
    python3 validation/run.py --reeve-bin /path/to/reeve

Контракт совместим с ~/appproject/emelya/validation/run.py: те же поля
отчёта usage, та же структура результатов — проверочные вопросы Емели
проходят через движок Reeve без переделки скрипта. Для каждого вопроса
создаётся чистая папка с фикстурами, задание исполняется в одноразовом
режиме (`reeve run -z`), ответ и stderr сохраняются рядом с usage.json.

Вопросы и фикстуры по умолчанию берутся из набора Емели (только чтение).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_QUESTIONS = Path.home() / "appproject" / "emelya" / "validation" / "questions.json"
DEFAULT_FIXTURES = Path.home() / "appproject" / "emelya" / "validation" / "fixtures"
RESULTS = HERE / "results"

# Поля отчёта --usage-file, попадающие в сводку (совместимы с Емелей).
USAGE_FIELDS = (
    "model", "provider", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "reasoning_tokens", "total_tokens", "api_calls",
    "estimated_cost_usd", "cost_status", "completed", "turn_exit_reason",
)


def load_questions(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("questions", [])


def select(questions: list[dict], only: str, limit: int) -> list[dict]:
    if only:
        wanted = [item.strip() for item in only.split(",") if item.strip()]
        known = {q["id"] for q in questions}
        missing = [item for item in wanted if item not in known]
        if missing:
            sys.exit(f"Нет таких вопросов: {', '.join(missing)}")
        questions = [q for q in questions if q["id"] in wanted]
    if limit:
        questions = questions[:limit]
    return questions


def build_cmd(args, question: dict, workdir: Path, usage_path: Path) -> list[str]:
    cmd = [
        args.reeve_bin, "run",
        "-z", question["question"],
        "--usage-file", str(usage_path),
        "--workdir", str(workdir),
    ]
    if args.env_file:
        # Runs happen in a throwaway fixture dir: the engine would never
        # find the project .env by itself (cwd → next to config.toml →
        # ~/.config/reeve), so the harness points at it explicitly.
        cmd += ["--env-file", args.env_file]
    return cmd


def run_question(args, question: dict, out_dir: Path) -> dict:
    workdir = out_dir / question["id"]
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True)
    for name in question.get("fixtures", []):
        shutil.copy2(Path(args.fixtures) / name, workdir / name)

    usage_path = workdir / "usage.json"
    cmd = build_cmd(args, question, workdir, usage_path)
    record = {"id": question["id"], "skill": question.get("skill", ""), "cmd": cmd}

    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout, cwd=str(workdir))
        record["exit_code"] = proc.returncode
        record["timed_out"] = False
        stdout, stderr = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        record["exit_code"] = None
        record["timed_out"] = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = f"Превышено время ожидания {args.timeout} с.\n" + (exc.stderr if isinstance(exc.stderr, str) else "")
    record["seconds"] = round(time.monotonic() - started, 1)

    (workdir / "answer.md").write_text(stdout, encoding="utf-8")
    (workdir / "stderr.txt").write_text(stderr[-6000:], encoding="utf-8")

    usage = {}
    if usage_path.exists():
        try:
            usage = json.loads(usage_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            usage = {}
    record["usage"] = {key: usage.get(key) for key in USAGE_FIELDS}
    record["usage"]["seconds"] = usage.get("seconds")
    record["answer_chars"] = len(stdout.strip())
    return record


def summarize(records: list[dict]) -> None:
    done = [r for r in records if r["exit_code"] == 0 and r["usage"].get("completed")]
    print(f"\nЗавершено: {len(done)}/{len(records)}")

    def total(key: str) -> int:
        return sum(r["usage"].get(key) or 0 for r in records)

    print(f"Вызовы API: {total('api_calls')}, "
          f"входящих токенов: {total('input_tokens')}, "
          f"исходящих: {total('output_tokens')}, "
          f"всего: {total('total_tokens')}")
    seconds = sum(r.get("seconds") or 0 for r in records)
    print(f"Время суммарно: {seconds:.1f} с")


def main() -> None:
    parser = argparse.ArgumentParser(description="Валидация Reeve на проверочных вопросах")
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS), help="Файл с вопросами (JSON)")
    parser.add_argument("--fixtures", default=str(DEFAULT_FIXTURES), help="Каталог фикстур")
    parser.add_argument("--reeve-bin", default="reeve", help="Исполняемый файл reeve")
    default_env = HERE.parent / ".env"
    parser.add_argument(
        "--env-file", default=str(default_env) if default_env.is_file() else "",
        help="Путь к .env (по умолчанию — рядом с обвесом, если есть)",
    )
    parser.add_argument("--out", default=str(RESULTS), help="Куда складывать результаты")
    parser.add_argument("--list", action="store_true", help="Показать вопросы и выйти")
    parser.add_argument("--only", default="", help="Запустить только перечисленные id (через запятую)")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить число вопросов")
    parser.add_argument("--dry-run", action="store_true", help="Показать команды и выйти")
    parser.add_argument("--timeout", type=int, default=180, help="Таймаут одного вопроса, секунды")
    args = parser.parse_args()

    questions = load_questions(Path(args.questions))
    questions = select(questions, args.only, args.limit)
    if args.list:
        for q in questions:
            print(f"{q['id']:5} {q.get('skill', ''):26} {q['question']}")
        return
    if not questions:
        sys.exit("Нет вопросов для прогона")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    for index, question in enumerate(questions, start=1):
        cmd = build_cmd(args, question, out_dir / question["id"], out_dir / question["id"] / "usage.json")
        if args.dry_run:
            print(f"[{index}/{len(questions)}] {' '.join(cmd)}")
            continue
        print(f"[{index}/{len(questions)}] {question['id']} — {question.get('skill', '')} ...", flush=True)
        record = run_question(args, question, out_dir)
        records.append(record)
        usage = record["usage"]
        verdict = "ok" if record["exit_code"] == 0 and usage.get("completed") else "НЕ ЗАВЕРШЕНО"
        print(f"    {verdict}, вызовов {usage.get('api_calls') or 0}, "
              f"токенов {usage.get('total_tokens') or 0}, {record['seconds']} с", flush=True)

    if records:
        (out_dir / "results.json").write_text(
            json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        summarize(records)
    elif args.dry_run:
        return


if __name__ == "__main__":
    main()
