"""Argument reading before the guard: types, unknown keys, who sees what.

A value the model sent in the wrong JSON type is converted when there is
exactly one honest reading; a key the tool does not know or a value with
no reading comes back as an error naming it — and neither the hook nor
the confirmation dialog ever sees a call that cannot run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.loop import EXIT_FINAL_TEXT, AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.tools.registry import (  # noqa: E402
    Tool,
    ToolRegistry,
    coerce_arguments,
    coerce_value,
    json_object_schema,
)


# ------------------------------------------------------------------ values

@pytest.mark.parametrize(
    ("value", "declared", "read"),
    [
        # numbers sent as strings, integral floats, exponent notation
        ("30", "integer", 30),
        (" 7.0 ", "integer", 7),
        ("1e3", "integer", 1000),
        (7.0, "integer", 7),
        ("2.5", "number", 2.5),
        ("5", "number", 5),
        # booleans: never from truthiness
        ("false", "boolean", False),
        ("FALSE", "boolean", False),
        ("нет", "boolean", False),
        ("true", "boolean", True),
        ("да", "boolean", True),
        (1, "boolean", True),
        (0, "boolean", False),
        # a number where a string is declared
        (5, "string", "5"),
        (True, "string", "true"),
        (1.5, "string", "1.5"),
        # a JSON-encoded string where a list/object is declared; one bare item
        ('["a", "b"]', "array", ["a", "b"]),
        ("ERROR", "array", ["ERROR"]),
        ('{"x": 1}', "object", {"x": 1}),
    ],
)
def test_value_read_in_its_one_evident_meaning(value, declared, read):
    assert coerce_value(value, declared) == (read, True)


@pytest.mark.parametrize(
    ("value", "declared"),
    [
        ("abc", "integer"),
        ("7.5", "integer"),  # lossy: not rounded silently
        ("inf", "number"),
        ("nan", "number"),
        (7.5, "integer"),
        (True, "integer"),  # JSON true is not an integer
        ("maybe", "boolean"),
        (2, "boolean"),
        (["a"], "string"),
        ({"a": 1}, "string"),
        ('["a", "b', "array"),  # broken JSON is not "repaired"
        ({"a": 1}, "array"),
        ("[1]", "object"),
        (5, "object"),
    ],
)
def test_value_with_no_honest_reading_is_refused(value, declared):
    assert coerce_value(value, declared) == (value, False)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_blank_passes_through_for_the_required_check(value):
    for declared in ("integer", "boolean", "array"):
        assert coerce_value(value, declared) == (value, True)


def test_types_the_schema_does_not_declare_stay_untouched():
    parameters = {"properties": {"q": {"type": ["string", "null"]}, "raw": {}}}
    arguments = {"q": "5", "raw": "5"}
    assert coerce_arguments("t", parameters, arguments) == (arguments, None)


# ------------------------------------------------------------------ registry

def _probe(registry: ToolRegistry, seen: list, approved: list) -> None:
    def approval(args, workdir):
        approved.append(dict(args))
        return None

    def run(args, workdir):
        seen.append(dict(args))
        return json.dumps(args, sort_keys=True, ensure_ascii=False)

    registry.register(
        Tool(
            name="probe",
            description="проба",
            parameters=json_object_schema(
                {
                    "path": {"type": "string"},
                    "attempts": {"type": "integer"},
                    "flag": {"type": "boolean"},
                    "tags": {"type": "array"},
                },
                ["path"],
            ),
            approval=approval,
            run=run,
        )
    )


def test_coerce_builds_a_new_dict_and_execute_passes_it_to_the_tool(tmp_path):
    seen: list = []
    registry = ToolRegistry()
    _probe(registry, seen, [])
    raw = {"path": "a.txt", "attempts": "3", "flag": "false", "tags": "[\"x\"]"}
    snapshot = dict(raw)
    read, problem = registry.coerce("probe", raw)
    assert problem is None
    assert read == {"path": "a.txt", "attempts": 3, "flag": False, "tags": ["x"]}
    assert read is not raw and raw == snapshot  # the transcript keeps what the model sent

    assert registry.execute("probe", raw, tmp_path).startswith("Ошибка") is False
    assert seen[-1] == read


def test_execute_words_an_unreadable_value(tmp_path):
    seen: list = []
    registry = ToolRegistry()
    _probe(registry, seen, [])
    text = registry.execute("probe", {"path": ["a", "b"]}, tmp_path)
    assert text == (
        "Ошибка: аргумент «path» инструмента «probe» должен быть строкой; получен список."
    )
    assert seen == []  # nothing ran


def test_prepare_names_an_unknown_key_and_lists_the_known_ones():
    registry = ToolRegistry()
    _probe(registry, [], [])
    prepared, problem = registry.prepare("probe", {"path": "a", "mode": "w", "why": "?"})
    assert prepared is None
    assert problem == (
        "Ошибка: у инструмента «probe» нет аргументов «mode», «why». "
        "Доступные аргументы: path, attempts, flag, tags."
    )
    prepared, problem = registry.prepare("probe", {"path": "a", "attempts": 2})
    assert problem is None and prepared == {"path": "a", "attempts": 2}


def test_an_open_schema_takes_keys_it_does_not_list():
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="remote",
            description="внешний",
            parameters=json_object_schema({"q": {"type": "string"}}, ["q"]),
            approval=lambda args, workdir: None,
            run=lambda args, workdir: "ок",
            closed_schema=False,
        )
    )
    prepared, problem = registry.prepare("remote", {"q": "x", "extra": 1})
    assert problem is None and prepared == {"q": "x", "extra": 1}


def test_prepare_words_an_unknown_tool_and_non_object_arguments():
    registry = ToolRegistry()
    _probe(registry, [], [])
    assert registry.prepare("nope", {"path": "a"}) == (
        None,
        "Ошибка: неизвестный инструмент «nope». Доступны: probe.",
    )
    prepared, problem = registry.prepare("probe", ["path"])
    assert prepared is None and "должны быть объектом JSON" in problem


# ------------------------------------------------------------------ the loop

def _loop(provider, tmp_path, **kwargs):
    from reeve.storage import Storage

    registry = ToolRegistry()
    loop = AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=Storage(tmp_path / "test.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        **kwargs,
    )
    seen: list = []
    approved: list = []
    _probe(registry, seen, approved)
    return loop, seen, approved


def _tool_messages(loop) -> list[str]:
    return [m.content for m in loop._transcript if m.role == "tool"]


def test_the_guard_and_the_tool_see_the_arguments_that_run(tmp_path):
    raw = {"path": 5, "attempts": "3", "flag": "false", "tags": "x"}
    snapshot = dict(raw)
    provider = FakeProvider(
        [assistant_tool("probe", raw), assistant_text("готово")]
    )
    loop, seen, approved = _loop(provider, tmp_path)
    assert loop.run("проверь").exit_reason == EXIT_FINAL_TEXT
    expected = {"path": "5", "attempts": 3, "flag": False, "tags": ["x"]}
    assert approved == [expected]
    assert seen == [expected]
    assert raw == snapshot  # the model's own message is not rewritten
    assert "получено" not in _tool_messages(loop)[0]


def test_an_unknown_key_never_reaches_the_guard(tmp_path):
    provider = FakeProvider(
        [assistant_tool("probe", {"path": "a", "mode": "append"}), assistant_text("готово")]
    )
    loop, seen, approved = _loop(provider, tmp_path)
    loop.run("запиши")
    assert approved == [] and seen == []
    text = _tool_messages(loop)[0]
    assert text.startswith("Ошибка: у инструмента «probe» нет аргумента «mode».")
    assert "path, attempts, flag, tags" in text


def test_a_hook_may_reshape_the_keys_and_only_types_are_read(tmp_path):
    class Hooks:
        """Only the pre-tool hook matters here; every other hook is a no-op."""

        def has_pre_tool(self):
            return True

        def has_pre_llm(self):
            return False

        def run_pre_tool(self, *, tool_name, args, session_id):
            outcome = type("Out", (), {"blocked": False, "message": None, "args": args})
            if args.get("path") == "second":
                # The owner's hook adds a key of its own and a number as text.
                outcome.args = {**args, "attempts": "7", "note": 1}
            return outcome()

        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    provider = FakeProvider(
        [assistant_tool("probe", {"path": "first"}), assistant_tool("probe", {"path": "second"}, "call_2"), assistant_text("готово")]
    )
    loop, seen, approved = _loop(provider, tmp_path, hooks=Hooks())
    loop.run("дважды")
    assert seen == [{"path": "first"}, {"path": "second", "attempts": 7, "note": 1}]
    assert approved[-1] == seen[-1]


def test_the_same_reading_applies_to_calls_made_from_code(tmp_path):
    from reeve.tools.code_exec import build_execute_code_tool
    from reeve.tools.files import read_file

    registry = ToolRegistry()
    registry.register(read_file)
    tool = build_execute_code_tool(
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=None,
        workdir=tmp_path,
        kernel_box={},
    )
    out = tool.run({"code": "print(reeve_tools.read_file(path='x', mode='w'))"}, tmp_path)
    assert "нет аргумента «mode»" in out
    assert "Доступные аргументы" in out
