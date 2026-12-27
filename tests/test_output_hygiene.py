"""Output hygiene: terminal codes, overwritten progress lines and control
bytes never reach the model — from `run_command` and from background
processes (poll tail and watch patterns)."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import reeve.tools.terminal as term  # noqa: E402
from reeve.core.output_hygiene import clean_output  # noqa: E402
from reeve.tools.processes import build_process_tools, collect_notices  # noqa: E402

E = "\x1b"


# ------------------------------------------------------------------ the cleaner

@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        (f"{E}[31mred{E}[0m {E}[1;32;40mbold{E}[m", "red bold"),
        (f"line1{E}[2K\rline2{E}[1A{E}[Jx", "line2x"),
        (f"{E}]0;заголовок\x07hello", "hello"),
        (f"{E}]8;;https://x{E}\\ссылка{E}]8;;{E}\\ хвост", "ссылка хвост"),
        (f"{E}]0;оборвался {E}[31mдальше", "дальше"),  # next ESC ends an OSC
        (f"{E}P1;2q данные{E}\\после", "после"),
        (f"{E}7saved{E}8restored{E}(B{E}c", "savedrestored"),
        (f"{E}[?25lhidden{E}[?25h{E}[H", "hidden"),
        (f"abc{E}[0;3", "abc"),  # cut by the tail window
        ("abc\x1b", "abc"),
        ("10%\r20%\r50%\r100%\nготово", "100%\nготово"),
        ("a\r\nb\r\n", "a\nb\n"),
        ("a\x00b\x07c\x08d\te\nf\x7f", "abcd\te\nf"),
    ],
)
def test_clean_output(raw, clean):
    assert clean_output(raw) == clean


def test_plain_text_is_left_exactly_as_it_is():
    text = "просто текст\nс табами\tи строками\n  отступы  \n"
    assert clean_output(text) == text


def test_the_command_itself_runs_untouched(tmp_path, monkeypatch):
    """Hygiene is applied to the captured text only — no NO_COLOR in the
    environment, no wrapper: the program behaves exactly as when piped."""
    seen: dict = {}
    real_run = term.subprocess.run

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(term.subprocess, "run", spy)
    term._run_command_run({"command": "printf ok"}, tmp_path)
    assert seen["capture_output"] is True and "env" not in seen
    assert "NO_COLOR" not in seen.get("env", {})


# ------------------------------------------------------------------ run_command

def test_run_command_output_carries_no_terminal_codes(tmp_path):
    out = term._run_command_run(
        {
            "command": (
                "printf '\\033[32mOK\\033[0m первый\\n'"
                "; printf '10%%\\r20%%\\r100%%\\n'"
                "; printf '\\033]0;заголовок\\007'"
                "; printf '\\033[31mFAIL\\033[0m второй\\n'"
            )
        },
        tmp_path,
    )
    assert E not in out and "\r" not in out
    assert out == "[готово]\nOK первый\n100%\nFAIL второй"


def test_a_progress_bar_is_one_line_not_a_tick_per_line(tmp_path):
    # What pip/npm/curl print: one line overwritten many times.
    out = term._run_command_run({"command": "printf '10%%\\r20%%\\r50%%\\r100%%\\nготово\\n'"}, tmp_path)
    assert out == "[готово]\n100%\nготово"


def test_undecodable_bytes_do_not_sink_the_tool(tmp_path):
    out = term._run_command_run({"command": "printf '\\377\\376ok\\n'"}, tmp_path)
    assert out.startswith("[готово]") and out.endswith("ok")


def test_the_head_tail_window_is_cut_over_the_clean_text(tmp_path, monkeypatch):
    monkeypatch.setattr(term, "MAX_OUTPUT_CHARS", 200)
    # 300 coloured lines: the window would be eaten whole by the codes.
    out = term._run_command_run(
        {"command": "for i in $(seq 300); do printf '\\033[31m%03d\\033[0m\\n' $i; done"},
        tmp_path,
    )
    assert E not in out
    assert "001" in out and "300" in out  # both ends survived the cut
    spill = re.search(r"полный вывод: (.+?)\)", out).group(1)
    assert E not in Path(spill).read_text(encoding="utf-8")  # the spill is clean too


# ------------------------------------------------------------------ background processes

@pytest.fixture()
def tools(tmp_path):
    box: dict = {"procs": {}}
    start, poll, kill = build_process_tools(tmp_path / "logs", box)
    return start, poll, kill, box


def _proc(box, handle):
    return box["procs"][handle]["proc"]


def _finish(proc) -> None:
    deadline = time.monotonic() + 2.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)


def test_poll_tail_is_clean(tmp_path, tools):
    start, poll, _, box = tools
    result = start.run(
        {"command": "printf '\\033[32mBUILD OK\\033[0m\\n\\033[31mFAIL\\033[0m\\n'"},
        tmp_path,
    )
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    _finish(_proc(box, handle))
    polled = poll.run({"handle": handle}, tmp_path)
    assert E not in polled
    assert "BUILD OK" in polled and "FAIL" in polled


def test_poll_shows_the_last_state_of_a_progress_line(tmp_path, tools):
    start, poll, _, box = tools
    result = start.run(
        {"command": "printf '10%%\\r20%%\\r100%%\\nготово\\n'"},
        tmp_path,
    )
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    _finish(_proc(box, handle))
    # The head echoes the command (it has the ticks in its text); the body
    # is what the process printed.
    _, body = poll.run({"handle": handle}, tmp_path).split("\n", 1)
    assert body == "100%\nготово\n"


def test_a_colour_code_does_not_split_a_watched_word(tmp_path, tools):
    start, poll, _, box = tools
    result = start.run(
        {
            "command": "printf '\\033[31mBUILD\\033[0m \\033[1mFAILED\\033[0m\\n'",
            "watch_patterns": ["BUILD FAILED"],
        },
        tmp_path,
    )
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    _finish(_proc(box, handle))
    poll.run({"handle": handle}, tmp_path)
    notices = collect_notices(box)
    assert notices and notices[0]["kind"] == "pattern"
    assert "BUILD FAILED" in notices[0]["excerpt"]
