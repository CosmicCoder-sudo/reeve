"""Deliverable mode: mentioned files ship as native attachments (offline).

Unit tests cover the scanner; gateway tests use the same Bot API mock
harness as test_telegram, extended with multipart uploads.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_gateway, make_settings  # noqa: E402

import reeve.gateways.telegram as tg  # noqa: E402
from reeve.gateways import deliverables as dv  # noqa: E402


# ------------------------------------------------------------------ scanner

def test_scan_finds_existing_file(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("a,b\n1,2\n", encoding="utf-8")
    found = dv.scan(f"Готово: {report}")
    assert len(found) == 1
    assert found[0].raw == str(report)
    assert found[0].kind == "document"
    assert found[0].mention == "📎 report.csv"


def test_clean_replaces_every_occurrence(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("x", encoding="utf-8")
    text = f"Файл {report} готов; см. {report} ниже."
    cleaned = dv.clean(text, dv.scan(text))
    assert str(report) not in cleaned
    assert cleaned == "Файл 📎 report.csv готов; см. 📎 report.csv ниже."


def test_trailing_punctuation_is_part_of_sentence(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("x", encoding="utf-8")
    found = dv.scan(f"Файл {report}, смотрите сами.")
    assert found[0].raw == str(report)
    cleaned = dv.clean(f"Файл {report}, смотрите сами.", found)
    assert cleaned == "Файл 📎 report.csv, смотрите сами."


def test_missing_path_and_directory_are_ignored(tmp_path):
    (tmp_path / "folder").mkdir()
    text = f"Пусто: {tmp_path / 'нет-файла.csv'} и {tmp_path / 'folder'}"
    assert dv.scan(text) == []


def test_relative_path_is_not_picked(tmp_path):
    (tmp_path / "report.csv").write_text("x", encoding="utf-8")
    assert dv.scan("Файл report.csv готов") == []


def test_oversize_document_stays_out(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "MAX_DOCUMENT_BYTES", 10)
    big = tmp_path / "big.csv"
    big.write_bytes(b"x" * 100)
    assert dv.scan(f"Файл {big}") == []


def test_image_by_magic_bytes_goes_as_photo(tmp_path):
    photo = tmp_path / "chart.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload" * 10)
    found = dv.scan(f"График: {photo}")
    assert found[0].kind == "photo"


def test_oversized_image_falls_back_to_document(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "MAX_PHOTO_BYTES", 10)
    photo = tmp_path / "chart.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload" * 100)
    found = dv.scan(f"График: {photo}")
    assert found[0].kind == "document"


def test_riff_without_webp_marker_is_not_a_photo(tmp_path):
    file = tmp_path / "sound.wav"
    file.write_bytes(b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 8)
    assert dv.scan(f"Файл {file}")[0].kind == "document"


def test_cyrillic_name_and_tilde_expansion(tmp_path):
    note = tmp_path / "отчёт.csv"
    note.write_text("x", encoding="utf-8")
    assert dv.scan(f"Готово: {note}")[0].name == "отчёт.csv"
    home_file = Path.home() / ".reeve-deliverable-probe"
    home_file.write_text("x", encoding="utf-8")
    try:
        found = dv.scan(f"Файл ~/.reeve-deliverable-probe")
        assert len(found) == 1 and found[0].path == home_file
    finally:
        home_file.unlink()


def test_duplicates_collapse_and_cap_holds(tmp_path):
    files = [tmp_path / f"f{i}.csv" for i in range(8)]
    for file in files:
        file.write_text("x", encoding="utf-8")
    text = " ".join(str(file) for file in files[:4]) + " " + str(files[0]) + " " + " ".join(str(file) for file in files[4:])
    found = dv.scan(text)
    assert len(found) == dv.MAX_DELIVERABLES  # 4 files + duplicate + 4 more → capped at 5
    assert len({str(d.path) for d in found}) == len(found)


# ------------------------------------------------------------------ gateway

class UploadAwareFake:
    """The Bot API mock that also accepts multipart uploads."""

    def __init__(self, fail_uploads: bool = False) -> None:
        self.requests: list[tuple[str, object]] = []
        self.fail_uploads = fail_uploads
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        with self._lock:
            if method in ("sendDocument", "sendPhoto"):
                body = request.content
                self.requests.append((method, body))
                if self.fail_uploads:
                    return httpx.Response(200, json={"ok": False, "description": "upload refused"})
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 500}})
            payload = json.loads(request.content.decode("utf-8") or "{}")
            self.requests.append((method, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})

    def texts(self) -> list[str]:
        return [payload.get("text", "") for method, payload in self.requests if method == "sendMessage"]


def test_final_answer_ships_attachment_and_cleans_text(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("id,sum\n1,12500\n", encoding="utf-8")
    fake = UploadAwareFake()
    gateway, _ = make_gateway(tmp_path, fake)
    gateway._send_final(42, f"Отчёт готов: {report}")
    methods = [method for method, _ in fake.requests]
    assert methods == ["sendDocument", "sendMessage"]
    upload_body = fake.requests[0][1]
    assert b"report.csv" in upload_body and b"id,sum" in upload_body
    text = fake.texts()[-1]
    assert "📎 report.csv" in text and str(report) not in text


def test_failed_upload_keeps_the_path_in_text(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("x", encoding="utf-8")
    fake = UploadAwareFake(fail_uploads=True)
    gateway, _ = make_gateway(tmp_path, fake)
    gateway._send_final(42, f"Отчёт готов: {report}")
    text = fake.texts()[-1]
    assert str(report) in text  # honesty first: the owner can still copy it
    assert "📎" not in text


def test_photo_mention_uploads_as_photo(tmp_path):
    chart = tmp_path / "chart.png"
    chart.write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixels" * 20)
    fake = UploadAwareFake()
    gateway, _ = make_gateway(tmp_path, fake)
    gateway._send_final(42, f"График: {chart}")
    methods = [method for method, _ in fake.requests]
    assert methods == ["sendPhoto", "sendMessage"]


def test_plain_answer_ships_nothing(tmp_path):
    fake = UploadAwareFake()
    gateway, _ = make_gateway(tmp_path, fake)
    gateway._send_final(42, "Просто ответ без файлов.")
    assert [method for method, _ in fake.requests] == ["sendMessage"]


def test_ledger_stores_cleaned_text(tmp_path):
    report = tmp_path / "report.csv"
    report.write_text("x", encoding="utf-8")
    fake = UploadAwareFake()
    gateway, _ = make_gateway(tmp_path, fake)
    gateway._send_final(42, f"Отчёт готов: {report}")
    rows = gateway._ledger.due()
    assert rows == []  # delivered rows are not redelivered
