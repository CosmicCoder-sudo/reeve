"""Document extraction in read_file (batch 28, offline).

Every document is built by hand in the test — a zip written with
zipfile, a notebook as json, a database via sqlite3, a PDF as raw
bytes — so the suite never touches the network and needs no fixtures.
"""

from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from reeve.tools import build_registry, doc_extract


def run_tool(name: str, args: dict, workdir: Path) -> str:
    registry = build_registry()
    return registry.execute(name, args, workdir)


# ------------------------------------------------------------------ builders

DOCX_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def make_docx(path: Path, paragraphs: list[str], table_rows: list[list[str]] | None = None) -> None:
    parts = [f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs]
    if table_rows:
        rows = "".join(
            "<w:tr>"
            + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row)
            + "</w:tr>"
            for row in table_rows
        )
        parts.append(f"<w:tbl>{rows}</w:tbl>")
    body = "".join(parts)
    xml = f'<?xml version="1.0"?><w:document {DOCX_NS}><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml)


XLSX_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def make_xlsx(path: Path, shared: list[str], rows: list[list[object]], sheet_name: str = "Счёт") -> None:
    """Cell values: a non-negative int is a shared-string index, anything
    else is written verbatim into <v>."""
    strings = "".join(f"<si><t>{item}</t></si>" for item in shared)
    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row, start=1):
            ref = f"{chr(ord('A') + c - 1)}{r}"
            if isinstance(value, int) and value >= 0:
                cells.append(f'<c r="{ref}" t="s"><v>{value}</v></c>')
            else:
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{XLSX_MAIN}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="{XLSX_MAIN}" count="{len(shared)}" uniqueCount="{len(shared)}">{strings}</sst>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{XLSX_MAIN}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>',
        )


def make_pdf(path: Path, text: str) -> None:
    """A minimal single-page PDF with one text run, correct xref included."""
    content = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length " + str(len(content)).encode() + b">>stream\n" + content + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj".encode() + body + b"endobj\n"
    xref_at = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        b"trailer<</Size " + str(len(objects) + 1).encode() + b"/Root 1 0 R>>\n"
        b"startxref\n" + str(xref_at).encode() + b"\n%%EOF"
    )
    path.write_bytes(bytes(out))


# ------------------------------------------------------------------ positive

def test_docx_paragraphs_and_table(tmp_path):
    make_docx(tmp_path / "invoice.docx", ["Счёт на оплату № 7", "Итого: 12 500"], [["Товар", "Цена"], ["Услуга", "12500"]])
    result = run_tool("read_file", {"path": "invoice.docx"}, tmp_path)
    assert "Счёт на оплату № 7" in result
    assert "Итого: 12 500" in result
    assert "Товар | Цена" in result
    assert "Услуга | 12500" in result


def test_xlsx_rows_with_sheet_name(tmp_path):
    make_xlsx(tmp_path / "statement.xlsx", ["Номенклатура", "Сумма", "Разработка"], [[0, 1], [2, "12500"]])
    result = run_tool("read_file", {"path": "statement.xlsx"}, tmp_path)
    assert "### Лист «Счёт»" in result
    assert "Номенклатура\tСумма" in result
    assert "Разработка\t12500" in result


def test_ipynb_cells_and_output(tmp_path):
    notebook = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Отчёт за декабрь"], "metadata": {}},
            {"cell_type": "code", "source": ["print(2 + 2)"], "outputs": [{"text": ["4\n"]}], "metadata": {}},
        ]
    }
    (tmp_path / "report.ipynb").write_text(json.dumps(notebook), encoding="utf-8")
    result = run_tool("read_file", {"path": "report.ipynb"}, tmp_path)
    assert "[ячейка 1: markdown]" in result
    assert "# Отчёт за декабрь" in result
    assert "print(2 + 2)" in result
    assert "[вывод]" in result and "4" in result


def test_sqlite_tables_and_sample(tmp_path):
    conn = sqlite3.connect(tmp_path / "report.db")
    conn.execute("CREATE TABLE orders (id INTEGER, client TEXT)")
    conn.executemany("INSERT INTO orders VALUES (?, ?)", [(1, "ООО Ромашка"), (2, "ИП Иванов"), (3, "ООО Клевер")])
    conn.commit()
    conn.close()
    result = run_tool("read_file", {"path": "report.db"}, tmp_path)
    assert "### Таблица orders — 3 строки" in result
    assert "CREATE TABLE orders" in result
    assert "1 | ООО Ромашка" in result


def test_pdf_extraction(tmp_path):
    pytest.importorskip("pypdf", reason="PDF reading needs the optional pypdf package")
    make_pdf(tmp_path / "invoice.pdf", "Invoice 12500")
    result = run_tool("read_file", {"path": "invoice.pdf"}, tmp_path)
    assert "--- страница 1 ---" in result
    assert "Invoice 12500" in result


# ------------------------------------------------------------- pagination

def test_pagination_over_extracted_text(tmp_path):
    make_docx(tmp_path / "long.docx", [f"абзац {i}" for i in range(1, 901)])
    result = run_tool("read_file", {"path": "long.docx", "max_lines": 100}, tmp_path)
    assert "абзац 1" in result
    assert "(показаны строки 1–100 из" in result
    assert "продолжение: start_line=101" in result
    continuation = run_tool("read_file", {"path": "long.docx", "start_line": 101, "max_lines": 100}, tmp_path)
    assert "абзац 101" in continuation


# ------------------------------------------------------------------ refusals

def test_legacy_format_refuses_with_resave_hint(tmp_path):
    (tmp_path / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0 legacy word bytes")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "устаревший бинарный" in result
    assert ".docx" in result  # the hint names a supported target


def test_pdf_without_pypdf_names_the_install_command(tmp_path, monkeypatch):
    try:
        import pypdf  # noqa: F401
    except ImportError:
        (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4 stub")
        result = run_tool("read_file", {"path": "doc.pdf"}, tmp_path)
        assert "pypdf" in result and "Ошибка" in result
        return

    def _boom(path):
        raise ImportError("stub")

    monkeypatch.setattr(doc_extract, "_extract_pdf", _boom)
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4 stub")
    result = run_tool("read_file", {"path": "doc.pdf"}, tmp_path)
    assert "pypdf" in result and "Ошибка" in result


def test_oversize_document_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_extract, "MAX_DOC_FILE_BYTES", 10)
    make_docx(tmp_path / "huge.docx", ["данные"])
    result = run_tool("read_file", {"path": "huge.docx"}, tmp_path)
    assert "документ слишком большой" in result


def test_extracted_text_cap_note(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_extract, "MAX_EXTRACT_CHARS", 100)
    make_docx(tmp_path / "wide.docx", ["абзац с длинным содержимым" * 20] * 20)
    result = run_tool("read_file", {"path": "wide.docx"}, tmp_path)
    assert "извлечённый текст обрезан" in result


def test_zip_member_cap_guards_against_bomb(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_extract, "MAX_MEMBER_BYTES", 100)
    make_docx(tmp_path / "bomb.docx", ["избыточный контент" * 200])
    result = run_tool("read_file", {"path": "bomb.docx"}, tmp_path)
    # the truncated member cannot parse — an error string, never a crash
    assert result.startswith("Ошибка")


# --------------------------------------------------- unchanged behavior

def test_plain_binary_file_still_refuses(tmp_path):
    # genuinely invalid UTF-8 (0xff has no place in a UTF-8 stream);
    # read_file never special-cases unknown extensions
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfeoggd binary payload")
    result = run_tool("read_file", {"path": "blob.bin"}, tmp_path)
    assert "не является текстовым" in result


def test_unknown_extension_reads_as_text(tmp_path):
    (tmp_path / "notes.dat").write_text("обычный текст\n", encoding="utf-8")
    result = run_tool("read_file", {"path": "notes.dat"}, tmp_path)
    assert result.startswith("обычный текст")


def test_broken_docx_is_an_error_string(tmp_path):
    (tmp_path / "broken.docx").write_bytes(b"not a zip at all")
    result = run_tool("read_file", {"path": "broken.docx"}, tmp_path)
    assert result.startswith("Ошибка")
