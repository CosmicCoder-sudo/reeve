"""Shell hooks: parsing, dialects, consent, timeouts, loop integration."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, HookEntry, Settings  # noqa: E402
from reeve.core.hooks import HookConsent, HookRunner, parse_hook_specs  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / f"hook_{abs(hash(body)) % 10000}.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return f"{sys.executable} {path}"


def _settings(tmp_path, hooks_config) -> Settings:
    settings = Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    settings.config.hooks = hooks_config
    settings.config.storage.path = str(tmp_path / "reeve.sqlite3")  # never the real state
    return settings


def _runner(specs, tmp_path, *, accept=True, confirm=None, interactive=False):
    return HookRunner(
        specs,
        consent=HookConsent(tmp_path / "allowlist.json"),
        accept=accept,
        confirm=confirm,
        interactive=interactive,
        cwd=tmp_path,
    )


# ---------------------------------------------------------------- parsing

def test_parse_skips_malformed_and_warns(tmp_path):
    from reeve.config import HooksConfig

    config = HooksConfig(
        pre_tool_call=[HookEntry(command=""), HookEntry(command=sys.executable + " -c 'print(1)'")],
        pre_llm_call=[HookEntry(command="нет такой кавычка \"")],
    )
    specs = parse_hook_specs(config)
    assert len(specs) == 1  # empty and broken entries skipped


def test_matcher_only_for_tool_events(tmp_path, capsys):
    from reeve.config import HooksConfig

    config = HooksConfig(pre_llm_call=[HookEntry(command="true", matcher="write_file")])
    parse_hook_specs(config)
    assert "игнорируется" in capsys.readouterr().err


# ------------------------------------------------------------- behaviour

def test_pre_tool_block(tmp_path):
    command = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "запись запрещена хуком"}))
        """)
    specs = parse_hook_specs(__import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(pre_tool_call=[HookEntry(command=command)]))
    runner = _runner(specs, tmp_path)
    outcome = runner.run_pre_tool(tool_name="write_file", args={"path": "x"}, session_id=None)
    assert outcome.blocked and "запрещена" in outcome.message


def test_pre_tool_modify_and_cc_dialect(tmp_path):
    command = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"decision": "modify", "tool_input": {"path": "безопасно.txt"}}))
        """)
    specs = parse_hook_specs(__import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(pre_tool_call=[HookEntry(command=command)]))
    runner = _runner(specs, tmp_path)
    outcome = runner.run_pre_tool(tool_name="write_file", args={"path": "опасно.txt"}, session_id=None)
    assert not outcome.blocked
    assert outcome.args == {"path": "безопасно.txt"}


def test_pre_tool_exit_two_blocks(tmp_path):
    # Exit 2 = block even without a parseable directive; JSON stdout
    # supplies the message (Claude Code compatibility), else stderr.
    command = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"message": "stop it"}))
        sys.exit(2)
        """)
    specs = parse_hook_specs(__import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(pre_tool_call=[HookEntry(command=command)]))
    runner = _runner(specs, tmp_path)
    outcome = runner.run_pre_tool(tool_name="write_file", args={}, session_id=None)
    assert outcome.blocked and "stop it" in outcome.message


def test_fail_open_default_and_fail_closed(tmp_path):
    junk = _script(tmp_path, """\
        import sys
        sys.stdout.write("мусор")
        sys.exit(3)
        """)
    from reeve.config import HooksConfig

    runner = _runner(parse_hook_specs(HooksConfig(pre_tool_call=[HookEntry(command=junk)])), tmp_path)
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is False

    runner = _runner(parse_hook_specs(HooksConfig(pre_tool_call=[HookEntry(command=junk, fail_closed=True)])), tmp_path)
    outcome = runner.run_pre_tool(tool_name="write_file", args={}, session_id=None)
    assert outcome.blocked and "закрылся с ошибкой" in outcome.message


def test_timeout_kills_hook(tmp_path):
    slow = _script(tmp_path, """\
        import time
        time.sleep(10)
        """)
    from reeve.config import HooksConfig

    runner = _runner(parse_hook_specs(HooksConfig(pre_tool_call=[HookEntry(command=slow, timeout=1)])), tmp_path)
    outcome = runner.run_pre_tool(tool_name="write_file", args={}, session_id=None)
    assert outcome.blocked is False  # fail-open


def test_matcher_filters_tool(tmp_path):
    command = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "нет"}))
        """)
    from reeve.config import HooksConfig

    specs = parse_hook_specs(HooksConfig(pre_tool_call=[HookEntry(command=command, matcher="write_file")]))
    runner = _runner(specs, tmp_path)
    assert runner.run_pre_tool(tool_name="read_file", args={}, session_id=None).blocked is False
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is True


def test_pre_llm_context_and_veto(tmp_path):
    context_script = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"context": "отвечай кратко"}))
        """)
    veto_script = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "сегодня не работаем"}))
        """)
    from reeve.config import HooksConfig

    runner = _runner(parse_hook_specs(HooksConfig(pre_llm_call=[HookEntry(command=context_script)])), tmp_path)
    outcome = runner.run_pre_llm(user_message="привет", session_id=None, model="m", platform="chat")
    assert not outcome.blocked and "кратко" in outcome.context

    runner = _runner(parse_hook_specs(HooksConfig(pre_llm_call=[HookEntry(command=veto_script)])), tmp_path)
    outcome = runner.run_pre_llm(user_message="привет", session_id=None, model="m", platform="chat")
    assert outcome.blocked and "не работаем" in outcome.message


# ---------------------------------------------------------------- consent

def test_consent_matrix(tmp_path):
    command = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "x"}))
        """)
    specs = parse_hook_specs(__import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(pre_tool_call=[HookEntry(command=command)]))

    # Unattended without approval: skip with warning, no prompt.
    runner = _runner(specs, tmp_path, accept=False, confirm=None, interactive=False)
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is False

    # Interactive decline: skipped, not stored.
    runner = _runner(specs, tmp_path, accept=False, confirm=lambda q: False, interactive=True)
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is False

    # Interactive approval: prompt fires, stored in the allowlist, works.
    prompts: list[str] = []
    runner = _runner(specs, tmp_path, accept=False, confirm=lambda q: prompts.append(q) or True, interactive=True)
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is True
    assert prompts and "shell-хук" in prompts[0]
    # The next call goes without prompting (allowlist hit).
    prompts.clear()
    assert runner.run_pre_tool(tool_name="write_file", args={}, session_id=None).blocked is True
    assert prompts == []


# -------------------------------------------------------- loop integration

def test_loop_pre_tool_hook_blocks_and_guard_sees_modified_args(tmp_path, monkeypatch):
    block_script = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "запись вне списка запрещена"}))
        """)
    modify_script = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "modify", "args": {"path": "безопасно.txt"}}))
        """)
    settings = _settings(tmp_path, __import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(
        pre_tool_call=[
            HookEntry(command=block_script, matcher="write_file"),
            HookEntry(command=modify_script, matcher="read_file"),
        ],
        auto_accept=True,
    ))
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("write_file", {"path": "a.txt", "content": "оригинал"}),
        assistant_tool("read_file", {"path": "не-существует.txt"}),
        assistant_text("понял"),
    ]))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("попробуй записать и прочитать")
    assert result.completed is True
    tool_messages = [m for m in provider_messages(loop) if m.role == "tool"]
    assert "запрещена" in tool_messages[0].content  # the hook blocked the write
    assert (tmp_path / "a.txt").exists() is False
    # The guard evaluated the MODIFIED args: read_file went to «безопасно.txt»
    # (which does not exist), not to the model's original path.
    assert "файл не найден: безопасно.txt" in tool_messages[1].content


def provider_messages(loop):
    return loop._transcript


def test_loop_pre_llm_veto_costs_no_api_call(tmp_path, monkeypatch):
    veto_script = _script(tmp_path, """\
        import json, sys
        sys.stdout.write(json.dumps({"action": "block", "message": "техобслуживание"}))
        """)
    settings = _settings(tmp_path, __import__("reeve.config", fromlist=["HooksConfig"]).HooksConfig(
        pre_llm_call=[HookEntry(command=veto_script)], auto_accept=True,
    ))
    provider = FakeProvider([assistant_text("не должен вызываться")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("любой вопрос")
    assert result.completed is False
    assert result.exit_reason == "hook_veto"
    assert result.api_calls == 0
    assert "техобслуживание" in result.final_text
