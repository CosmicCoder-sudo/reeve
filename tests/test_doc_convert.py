"""Legacy documents through the owner's converter (offline).

The converter is a small script written into tmp by the test — it
produces a real .docx from the legacy file, exactly what LibreOffice
would do in the owner's setup.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_doc_extract import make_docx, run_tool  # noqa: E402

from reeve.tools import doc_extract  # noqa: E402


CONVERTER_SCRIPT = """\
import sys, zipfile
source, out_dir = sys.argv[1], sys.argv[2]
name = Path = __import__("pathlib").Path(source).stem
xml = ('<?xml version="1.0"?>'
       '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
       '<w:body><w:p><w:r><w:t>конвертировано из legacy</w:t></w:r></w:p></w:body>'
       '</w:document>')
zipfile.ZipFile(f"{out_dir}/{name}.docx", "w").writestr("word/document.xml", xml)
"""


@pytest.fixture(autouse=True)
def _reset_converter():
    yield
    doc_extract.configure_converter("", 120)


def test_without_converter_the_refusal_names_the_option(tmp_path):
    (tmp_path / "old.doc").write_bytes(b"\xd0\xcf legacy")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "устаревший бинарный" in result
    assert "convert_command" in result


def test_legacy_doc_converts_and_extracts(tmp_path):
    converter = tmp_path / "converter.py"
    converter.write_text(CONVERTER_SCRIPT, encoding="utf-8")
    doc_extract.configure_converter(f"python3 {converter} {{in_file}} {{out_dir}}", 60)
    (tmp_path / "contract.doc").write_bytes(b"\xd0\xcf legacy word bytes")
    result = run_tool("read_file", {"path": "contract.doc"}, tmp_path)
    assert "конвертировано из legacy" in result
    assert "устаревший" not in result


def test_converter_failure_is_honest(tmp_path):
    converter = tmp_path / "converter.py"
    converter.write_text("import sys; sys.exit(3)", encoding="utf-8")
    doc_extract.configure_converter(f"python3 {converter} {{in_file}} {{out_dir}}", 60)
    (tmp_path / "old.doc").write_bytes(b"legacy")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "кодом 3" in result


def test_converter_without_output_is_honest(tmp_path):
    converter = tmp_path / "converter.py"
    converter.write_text("import sys", encoding="utf-8")  # writes nothing
    doc_extract.configure_converter(f"python3 {converter} {{in_file}} {{out_dir}}", 60)
    (tmp_path / "old.doc").write_bytes(b"legacy")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "не вернул old.docx" in result and "(пусто)" in result


def test_bad_template_is_named(tmp_path):
    doc_extract.configure_converter("libreoffice --headless", 60)  # no placeholders
    (tmp_path / "old.doc").write_bytes(b"legacy")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "{in_file}" in result and "{out_dir}" in result


def test_missing_converter_binary_is_named(tmp_path):
    doc_extract.configure_converter("reeve-no-such-converter {in_file} {out_dir}", 60)
    (tmp_path / "old.doc").write_bytes(b"legacy")
    result = run_tool("read_file", {"path": "old.doc"}, tmp_path)
    assert "конвертер не найден" in result


def test_modern_formats_are_untouched(tmp_path):
    make_docx(tmp_path / "fresh.docx", ["обычный текст"], None)
    result = run_tool("read_file", {"path": "fresh.docx"}, tmp_path)
    assert "обычный текст" in result
    assert "конвертер" not in result
