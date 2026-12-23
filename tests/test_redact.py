"""Secret hygiene: known-value + shape redaction on every seam."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.redact import UNAVAILABLE, Redactor, redact_text  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path, *, api_key="sk-known-live-key-1234567890abcdef") -> Settings:
    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key=api_key,
        base_url="https://x/v1",
        model="m",
    )
    return settings


def test_known_value_and_shapes():
    red = Redactor(["sk-live-00000000000000000000abcd"])
    out = red.redact_text("ключ sk-live-00000000000000000000abcd в тексте")
    assert "sk-live-" not in out and "[REDACTED]" in out
    # Shape-only rules catch unknown provider tokens.
    out2 = redact_text("вот токен: ghp_" + "a" * 36)
    assert "ghp_aaa" not in out2 and "[REDACTED]" in out2
    assert "AKIA" + "B2C3D4E5F6G7H8I9J0K0" not in redact_text("AKIA" + "B2C3D4E5F6G7H8I9J0K0")


def test_false_positives_stay_readable():
    out = redact_text("tokenizer: cl100k_base; секретарь: Secretary of the Treasury")
    assert out == "tokenizer: cl100k_base; секретарь: Secretary of the Treasury"
    # Short «values» are not credentials.
    assert redact_text("max tokens: 128") == "max tokens: 128"
    # Bearer alone (no token) untouched.
    assert "Bearer" in redact_text("схема Bearer авторизации")


def test_allowlist_spares_declared_strings():
    red = Redactor(["ghp_" + "a" * 36], allow=["ghp_" + "a" * 36])
    sample = "пример ghp_" + "a" * 36
    assert red.redact_text(sample) == sample


def test_redaction_fails_closed():
    class _BadList:
        def __iter__(self):
            raise RuntimeError("boom")

    red = Redactor([])
    red._known = _BadList()  # an internal fault must mask, never leak
    assert red.redact_text("секрет") == UNAVAILABLE


def test_loop_redacts_tool_result_before_transcript(tmp_path, monkeypatch):
    """A tool echoing the .env key: the transcript, the audit and the
    provider request carry [REDACTED], not the value."""
    settings = make_settings(tmp_path)
    secret = settings.api_key
    monkeypatch.setattr(
        runtime, "make_provider", lambda s, model=None: FakeProvider([
            assistant_tool("read_file", {"path": ".env"}),
            assistant_text("прочитал"),
        ])
    )
    (tmp_path / ".env").write_text(f"REEVE_API_KEY={secret}\n", encoding="utf-8")
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path)
    result = loop.run("покажи содержимое .env")
    assert result.completed is True
    joined = "\n".join(m.content or "" for m in loop._transcript)
    assert secret not in joined
    assert "[REDACTED]" in joined
    # The audit trail is clean too.
    events = loop._storage.get_tool_events(loop.session_id)
    assert all(secret not in (e.result or "") for e in events)


def test_storage_redacts_on_direct_writes(tmp_path):
    from reeve.storage import Storage

    secret = "xoxb-123456789-abcdef-secretvalue"
    storage = Storage(tmp_path / "r.sqlite3")
    from reeve.core.redact import Redactor

    storage.redactor = Redactor([secret])
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    from reeve.providers.base import ChatMessage

    storage.add_message(sid, ChatMessage(role="user", content=f"утёкший токен {secret}"))
    stored = "\n".join(m.content or "" for m in storage.get_messages(sid))
    assert secret not in stored and "[REDACTED]" in stored
    storage.close()
