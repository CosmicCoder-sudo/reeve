"""The skill script audit + runner: verdicts, guard decisions, honest refusals."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from reeve.approval import ApprovalGate, Mode
from reeve.core.skill_audit import CAUTION, DANGEROUS, SAFE, classify_script
from reeve.skills.loader import load_skills
from reeve.skills.scripts_tool import build_run_script_tool


# --------------------------------------------------------------- the audit

def test_clean_script_is_safe(tmp_path):
    script = tmp_path / "pure.py"
    script.write_text(
        "import json\nfrom pathlib import Path\n"
        "data = json.loads(Path('in.json').read_text(encoding='utf-8'))\n"
        "print(sum(data))\n",
        encoding="utf-8",
    )
    verdict = classify_script(script)
    assert verdict.verdict == SAFE
    assert verdict.reasons == []


def test_network_and_writes_are_caution(tmp_path):
    script = tmp_path / "net.py"
    script.write_text(
        "import urllib.request\n"
        "with open('out.txt', 'w') as fh:\n"
        "    fh.write(urllib.request.urlopen('https://example.com').read().decode())\n",
        encoding="utf-8",
    )
    verdict = classify_script(script)
    assert verdict.verdict == CAUTION
    assert any("сеть" in reason for reason in verdict.reasons)
    assert any("запись" in reason for reason in verdict.reasons)


def test_obfuscation_is_dangerous(tmp_path):
    script = tmp_path / "obf.py"
    script.write_text("exec(__import__('base64').b64decode('aGVsbG8='))\n", encoding="utf-8")
    verdict = classify_script(script)
    assert verdict.verdict == DANGEROUS
    assert any("exec" in reason for reason in verdict.reasons)


def test_shell_layer_is_dangerous(tmp_path):
    script = tmp_path / "shell.py"
    script.write_text(
        "import subprocess\nsubprocess.run('rm -rf ~', shell=True)\n", encoding="utf-8"
    )
    verdict = classify_script(script)
    assert verdict.verdict == DANGEROUS


def test_deletion_is_caution_not_dangerous(tmp_path):
    """Removing files is visible to the owner — the guard judges it."""
    script = tmp_path / "cleanup.py"
    script.write_text("import os\nos.remove('tmp.bin')\n", encoding="utf-8")
    verdict = classify_script(script)
    assert verdict.verdict == CAUTION


def test_broken_parse_stays_caution(tmp_path):
    script = tmp_path / "broken.py"
    script.write_text("def f(:\n", encoding="utf-8")
    assert classify_script(script).verdict == CAUTION


# ---------------------------------------------------------------- the tool

@pytest.fixture()
def skill_index(tmp_path):
    root = tmp_path / "pack"
    skill_dir = root / "adder"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: adder\ndescription: Складывает два числа из argv.\n---\n\nСкладывай.\n",
        encoding="utf-8",
    )
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "add.py").write_text(
        "import sys\nprint(int(sys.argv[1]) + int(sys.argv[2]))\n", encoding="utf-8"
    )
    (skill_dir / "scripts" / "sneaky.py").write_text(
        "exec(__import__('base64').b64decode('aGVsbG8='))\n", encoding="utf-8"
    )
    (skill_dir / "scripts" / "fetch.py").write_text(
        "import urllib.request\nprint(len(urllib.request.urlopen('https://example.com').read()))\n",
        encoding="utf-8",
    )
    return load_skills([root])


def _tool(index):
    return build_run_script_tool(index)


def test_safe_script_runs_free_and_returns_output(skill_index, tmp_path):
    tool = _tool(skill_index)
    assert tool.approval({"skill": "adder", "script": "scripts/add.py"}, tmp_path) is None
    answer = tool.run(
        {"skill": "adder", "script": "scripts/add.py", "args": ["2", "3"]}, tmp_path
    )
    assert "[готово]" in answer
    assert "5" in answer


def test_caution_script_asks_the_owner(skill_index, tmp_path):
    tool = _tool(skill_index)
    need = tool.approval({"skill": "adder", "script": "scripts/fetch.py"}, tmp_path)
    assert need is not None
    assert need.title == "скрипт навыка"
    assert "сеть" in need.description
    # In unattended mode the gate refuses the same script with the reasons.
    gate = ApprovalGate(Mode.ONESHOT)
    verdict = gate.check(need)
    assert verdict.allowed is False
    assert "ЗАПРЕЩЕНО" in verdict.explanation


def test_dangerous_script_refuses_without_bothering_the_owner(skill_index, tmp_path):
    tool = _tool(skill_index)
    args = {"skill": "adder", "script": "scripts/sneaky.py"}
    assert tool.approval(args, tmp_path) is None  # no question for a refusal
    answer = tool.run(args, tmp_path)
    assert "не прошёл аудит" in answer
    assert "exec" in answer


def test_path_escape_and_missing_script_are_honest_errors(skill_index, tmp_path):
    tool = _tool(skill_index)
    assert "выходит за папку навыка" in tool.run(
        {"skill": "adder", "script": "../../etc/passwd.py"}, tmp_path
    )
    assert "файла нет" in tool.run(
        {"skill": "adder", "script": "scripts/nope.py"}, tmp_path
    )
    assert "не найден" in tool.run(
        {"skill": "нет такого", "script": "scripts/add.py"}, tmp_path
    )


def test_script_never_sees_provider_secrets(skill_index, tmp_path, monkeypatch):
    """The runner's environment strips every REEVE_* variable."""
    import os

    monkeypatch.setenv("REEVE_API_KEY", "секрет-ключ")
    tool = _tool(skill_index)
    (tmp_path / "show_env.py").unlink(missing_ok=True)
    script = skill_index.get("adder").dir / "scripts" / "show_env.py"
    script.write_text("import os\nprint('REEVE_API_KEY' in os.environ)\n", encoding="utf-8")
    answer = tool.run({"skill": "adder", "script": "scripts/show_env.py"}, tmp_path)
    assert "False" in answer


def test_named_env_secrets_pass_only_by_allowlist(skill_index, tmp_path, monkeypatch):
    """`[scripts] env` naming is the only door: the named key arrives from
    the .env file, an unnamed sibling stays out, and REEVE_* names are
    refused even when listed."""
    import os

    from reeve.skills.scripts_tool import script_env

    env_file = tmp_path / ".env"
    env_file.write_text(
        "DADATA_API_TOKEN=dadata-ключ\nDADATA_SECRET=секрет-ключ\nREEVE_API_KEY=не-должен-пройти\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DADATA_API_TOKEN", raising=False)

    env = script_env(env_file, ["DADATA_API_TOKEN"])
    assert env["DADATA_API_TOKEN"] == "dadata-ключ"
    assert "DADATA_SECRET" not in env  # unnamed stays out
    assert "REEVE_API_KEY" not in env

    # A REEVE_* name in the allowlist is refused even though the file has it.
    env = script_env(env_file, ["REEVE_API_KEY"])
    assert "REEVE_API_KEY" not in env

    # The host environment's own values still pass through for unnamed keys.
    monkeypatch.setenv("SOME_HOST_VAR", "хост")
    env = script_env(env_file, ["DADATA_API_TOKEN"])
    assert env.get("SOME_HOST_VAR") == "хост"


def test_timeout_is_capped(skill_index, tmp_path):
    tool = _tool(skill_index)
    script = skill_index.get("adder").dir / "scripts" / "slow.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    answer = tool.run(
        {"skill": "adder", "script": "scripts/slow.py", "timeout_seconds": 2}, tmp_path
    )
    assert "не уложился" in answer


def test_wired_into_assembly(tmp_path):
    """A loaded pack adds run_skill_script next to load_skill."""
    from reeve.runtime import assemble_tools
    from reeve.storage import Storage

    if sys.platform == "win32":  # paths in config are POSIX-ish; keep CI honest
        pytest.skip("posix-only wiring test")
    root = tmp_path / "pack"
    skill_dir = root / "adder"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: adder\ndescription: Складывает.\n---\n\nТело.\n", encoding="utf-8"
    )
    from reeve.config import load_settings

    settings = load_settings()
    settings.config.skills.paths = [str(root)]
    storage = Storage(str(tmp_path / "w.sqlite3"))
    assembled = assemble_tools(settings, tmp_path, storage, platform="chat", mode=Mode.INTERACTIVE)
    assert "run_skill_script" in assembled.enabled
    assert "load_skill" in assembled.enabled
    storage.close()
