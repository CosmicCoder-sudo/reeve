"""Tests for the validation runner (offline: a stub reeve binary)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parent.parent / "validation" / "run.py"

STUB_REEVE = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
usage_path = None
for i, a in enumerate(args):
    if a == "--usage-file":
        usage_path = Path(args[i + 1])
    if a == "-z":
        answer = args[i + 1]
print(f"Ответ на: {answer}")
if usage_path:
    usage_path.write_text(json.dumps({
        "model": "stub", "provider": "stub", "input_tokens": 10,
        "output_tokens": 5, "total_tokens": 15, "api_calls": 1,
        "completed": True, "turn_exit_reason": "final_text", "seconds": 0.5,
    }), encoding="utf-8")
"""


@pytest.fixture
def env(tmp_path):
    questions = {"questions": [
        {"id": "q01", "skill": "demo", "question": "вопрос первый", "fixtures": ["data.csv"]},
        {"id": "q02", "skill": "", "question": "вопрос второй"},
    ]}
    qpath = tmp_path / "questions.json"
    qpath.write_text(json.dumps(questions, ensure_ascii=False), encoding="utf-8")
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "data.csv").write_text("колонка\n1\n", encoding="utf-8")
    stub = tmp_path / "stub-reeve.py"
    stub.write_text(STUB_REEVE, encoding="utf-8")
    return tmp_path, qpath, stub


def run_runner(args, cwd):
    return subprocess.run(
        [sys.executable, str(RUNNER), *args], capture_output=True, text=True, cwd=str(cwd)
    )


def test_list_prints_questions(env):
    tmp_path, qpath, _ = env
    result = run_runner(["--questions", str(qpath), "--list"], cwd=tmp_path)
    assert result.returncode == 0
    assert "q01" in result.stdout and "вопрос первый" in result.stdout


def test_full_run_writes_results_and_answers(env):
    tmp_path, qpath, stub = env
    wrapper = tmp_path / "reeve-wrapper"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {stub} \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)

    dry = run_runner(
        ["--questions", str(qpath), "--fixtures", str(tmp_path / "fixtures"),
         "--reeve-bin", str(wrapper), "--out", str(tmp_path / "results"), "--dry-run"],
        cwd=tmp_path,
    )
    assert dry.returncode == 0 and "--usage-file" in dry.stdout

    real = run_runner(
        ["--questions", str(qpath), "--fixtures", str(tmp_path / "fixtures"),
         "--reeve-bin", str(wrapper), "--out", str(tmp_path / "results")],
        cwd=tmp_path,
    )
    assert real.returncode == 0, real.stderr
    assert "Завершено: 2/2" in real.stdout
    results = json.loads((tmp_path / "results" / "results.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in results] == ["q01", "q02"]
    first = results[0]
    assert first["exit_code"] == 0
    assert first["usage"]["completed"] is True
    assert first["usage"]["total_tokens"] == 15
    answer = (tmp_path / "results" / "q01" / "answer.md").read_text(encoding="utf-8")
    assert "вопрос первый" in answer
    assert (tmp_path / "results" / "q01" / "data.csv").exists()  # fixture copied


def test_unknown_id_fails(env):
    tmp_path, qpath, _ = env
    result = run_runner(["--questions", str(qpath), "--only", "нету", "--list"], cwd=tmp_path)
    assert "Нет таких вопросов" in (result.stdout + result.stderr)
