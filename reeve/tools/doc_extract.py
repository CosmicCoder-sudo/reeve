"""Document extraction for read_file: business documents become text.

The UTF-8 reader refuses anything that is not plain text. This module
sits in front of it: known document formats (notebooks, Word, Excel,
PDF, SQLite) are converted to structured text first, so the agent
reads a spreadsheet the same way it reads source code.

Stdlib-only converters — .ipynb, .docx, .xlsx, .sqlite. The PDF
converter needs the optional pypdf package (the «docs» extra); without
it the refusal is honest and names the install command. Legacy formats
(.doc, .xls, ...) refuse with a re-save hint — no silent binary verdict.

Discipline: extraction never writes, sqlite opens read-only, zip
members and the extracted text are capped, and the result flows
through the standard pagination of read_file.
"""

from __future__ import annotations

import json
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Callable

# Documents are containers: a business spreadsheet is bigger than a
# megabyte of source code, but 20 MB raw is already honest to refuse.
MAX_DOC_FILE_BYTES = 20_000_000
# Zip-bomb guard: one decompressed member and the whole extraction are
# capped; the result still paginates, so nothing is lost forever.
MAX_MEMBER_BYTES = 30_000_000
MAX_EXTRACT_CHARS = 400_000
MAX_NOTEBOOK_OUTPUT_CHARS = 5_000
MAX_DOCX_PARAGRAPHS = 20_000
MAX_XLSX_SHEETS = 30
MAX_XLSX_ROWS = 5_000
MAX_XLSX_COLS = 64
MAX_CELL_CHARS = 200
MAX_SQLITE_TABLES = 50
MAX_SQLITE_SAMPLE_ROWS = 20
MAX_PDF_PAGES = 500

# Formats this module converts (dispatch by extension).
DOCUMENT_SUFFIXES = {".ipynb", ".docx", ".xlsx", ".pdf", ".sqlite", ".db", ".sqlite3"}
# Old binary formats with no stdlib reader: refuse with a re-save hint,
# or convert through the owner's converter when one is configured.
LEGACY_SUFFIXES = {".doc", ".ppt", ".xls", ".odt", ".ods", ".odp", ".rtf", ".epub"}

# The owner-configured converter ([documents] convert_command): an argv
# template with {in_file} and {out_dir}. Set at runtime; None = the
# batch-28 refusal stays the default behavior.
_converter_command: str | None = None
_convert_timeout_seconds = 120
_CONVERT_TARGETS = {".docx", ".xlsx", ".pdf"}


def configure_converter(command: str, timeout_seconds: int) -> None:
    """Activate the owner's converter for legacy formats (runtime wiring)."""
    global _converter_command, _convert_timeout_seconds
    _converter_command = command.strip() or None
    _convert_timeout_seconds = timeout_seconds

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def known_document(path: Path) -> bool:
    return path.suffix.lower() in DOCUMENT_SUFFIXES or path.suffix.lower() in LEGACY_SUFFIXES


def extract(path: Path) -> str:
    """Convert a recognized document to text (or an honest refusal).

    Never raises: content problems become Russian error strings, the
    way tools report to the model.
    """
    suffix = path.suffix.lower()
    if suffix in LEGACY_SUFFIXES:
        if _converter_command:
            return _convert_and_extract(path, suffix)
        return (
            f"Ошибка: формат «{suffix}» — устаревший бинарный, он не поддерживается. "
            "Попросите владельца пересохранить документ в .docx (Word), .xlsx (Excel) "
            "или .pdf — либо задать [documents] convert_command в config.toml, "
            "тогда я сконвертирую сам."
        )
    try:
        converter: Callable[[Path], str] | None = {
            ".ipynb": _extract_ipynb,
            ".docx": _extract_docx,
            ".xlsx": _extract_xlsx,
            ".pdf": _extract_pdf,
            ".sqlite": _extract_sqlite,
            ".db": _extract_sqlite,
            ".sqlite3": _extract_sqlite,
        }.get(suffix)
        if converter is None:  # pragma: no cover — known_document guards the dispatch
            return f"Ошибка: формат «{suffix}» не поддерживается."
        text = converter(path)
    except Exception as exc:  # noqa: BLE001 — a bad document is data, not a crash
        return f"Ошибка: не удалось прочитать документ ({type(exc).__name__}: {exc})."
    if len(text) > MAX_EXTRACT_CHARS:
        text = text[:MAX_EXTRACT_CHARS] + (
            f"\n\n(извлечённый текст обрезан до {MAX_EXTRACT_CHARS} знаков; "
            "читайте частями через start_line)"
        )
    return text


def _convert_and_extract(path: Path, suffix: str) -> str:
    """The owner's converter turns the legacy file into a modern one;
    extraction recurses into the normal path. The temp dir never leaks."""
    command = _converter_command or ""
    if "{in_file}" not in command or "{out_dir}" not in command:
        return (
            "Ошибка: [documents] convert_command должен содержать {in_file} и {out_dir} — "
            "шаблон без них не передаст файл и не заберёт результат."
        )
    out_dir = Path(tempfile.mkdtemp(prefix="reeve-convert-"))
    try:
        argv = shlex.split(command.replace("{in_file}", str(path)).replace("{out_dir}", str(out_dir)))
        try:
            result = subprocess.run(  # noqa: S603 — argv built from the owner's config
                argv, capture_output=True, timeout=_convert_timeout_seconds, check=False
            )
        except FileNotFoundError as exc:
            return f"Ошибка: конвертер не найден: {argv[0]}"
        except subprocess.TimeoutExpired as exc:
            return f"Ошибка: конвертер не уложился в {_convert_timeout_seconds} с"
        if result.returncode != 0:
            detail = (result.stderr or b"").decode("utf-8", "replace").strip()
            return f"Ошибка: конвертер завершился с кодом {result.returncode}: {detail[-300:]}"
        for candidate in sorted(out_dir.iterdir()):
            if candidate.stem == path.stem and candidate.suffix.lower() in _CONVERT_TARGETS:
                return extract(candidate)
        names = ", ".join(item.name for item in sorted(out_dir.iterdir())) or "(пусто)"
        return (
            f"Ошибка: конвертер не вернул {path.stem}.docx/.xlsx/.pdf — "
            f"в папке результата: {names}."
        )
    except OSError as exc:
        return f"Ошибка: конвертер не удалось запустить: {exc}"
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _read_member(zf: zipfile.ZipFile, member: str) -> bytes | None:
    """A capped read of one zip member (guards against zip bombs)."""
    with zf.open(member) as handle:
        data = handle.read(MAX_MEMBER_BYTES + 1)
    if len(data) > MAX_MEMBER_BYTES:
        data = data[:MAX_MEMBER_BYTES]
    return data


# ------------------------------------------------------------------ notebook

def _extract_ipynb(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    cells = data.get("cells")
    if not isinstance(cells, list):
        return "Ошибка: .ipynb без списка ячеек — не похоже на блокнот Jupyter."
    lines: list[str] = []
    for index, cell in enumerate(cells):
        kind = cell.get("cell_type", "?")
        source = cell.get("source", "")
        body = "".join(source) if isinstance(source, list) else str(source)
        lines.append(f"[ячейка {index + 1}: {kind}]")
        lines.extend(body.splitlines())
        if kind == "code":
            output = _notebook_output(cell.get("outputs") or [])
            if output:
                lines.append("[вывод]")
                lines.extend(output.splitlines())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _notebook_output(outputs: list) -> str:
    parts: list[str] = []
    for out in outputs:
        if not isinstance(out, dict):
            continue
        text = out.get("text")
        if text is None and isinstance(out.get("data"), dict):
            text = out["data"].get("text/plain")
        if text is None:
            continue
        parts.append("".join(text) if isinstance(text, list) else str(text))
    merged = "\n".join(part for part in parts if part)
    if len(merged) > MAX_NOTEBOOK_OUTPUT_CHARS:
        return merged[:MAX_NOTEBOOK_OUTPUT_CHARS] + " …(вывод обрезан)"
    return merged


# ---------------------------------------------------------------------- Word

def _extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        raw = _read_member(zf, "word/document.xml")
    if raw is None:
        return "Ошибка: в .docx нет word/document.xml — не похоже на документ Word."
    root = ET.fromstring(raw)
    body = root.find(f"{_W}body")
    if body is None:
        return "Ошибка: в .docx нет тела документа."
    lines: list[str] = []
    for index, child in enumerate(body):
        if index >= MAX_DOCX_PARAGRAPHS:
            lines.append(f"(дальше — ещё {len(body) - index} элементов, обрезано по лимиту)")
            break
        if child.tag == f"{_W}p":
            lines.append(_docx_paragraph(child))
        elif child.tag == f"{_W}tbl":
            lines.append(_docx_table(child))
    return "\n".join(lines).strip() + "\n"


def _docx_paragraph(paragraph) -> str:
    return "".join(node.text or "" for node in paragraph.iter(f"{_W}t"))


def _docx_table(table) -> str:
    rows: list[str] = []
    for row in table.iter(f"{_W}tr"):
        cells = []
        for cell in row.iter(f"{_W}tc"):
            text = " ".join(_docx_paragraph(p) for p in cell.iter(f"{_W}p")).strip()
            cells.append(text[:MAX_CELL_CHARS])
        rows.append(" | ".join(cells))
        if len(rows) >= MAX_XLSX_ROWS:
            break
    return "\n".join(rows)


# --------------------------------------------------------------------- Excel

def _extract_xlsx(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        shared = _xlsx_shared_strings(_read_member(zf, "xl/sharedStrings.xml"))
        names, order = _xlsx_sheet_order(_read_member(zf, "xl/workbook.xml"), _read_member(zf, "xl/_rels/workbook.xml.rels"))
        lines: list[str] = []
        for name, member in order[:MAX_XLSX_SHEETS]:
            lines.append(f"### Лист «{name}»")
            raw = _read_member(zf, member)
            if raw is None:
                lines.append("(лист не прочитан)")
                continue
            lines.extend(_xlsx_sheet_rows(raw, shared))
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def _xlsx_shared_strings(raw: bytes | None) -> list[str]:
    if not raw:
        return []
    root = ET.fromstring(raw)
    return ["".join(t.text or "" for t in item.iter(f"{_MAIN}t")) for item in root.iter(f"{_MAIN}si")]


def _xlsx_sheet_order(workbook: bytes | None, rels: bytes | None) -> tuple[list[str], list[tuple[str, str]]]:
    """Sheet names in workbook order with their worksheet members."""
    if not workbook:
        return ["Лист 1"], [("Лист 1", "xl/worksheets/sheet1.xml")]
    wb = ET.fromstring(workbook)
    targets: dict[str, str] = {}
    if rels:
        for rel in ET.fromstring(rels).iter(f"{_REL}Relationship"):
            target = rel.get("Target", "")
            if "worksheets/" in target:
                path = target.lstrip("/")
                if not path.startswith("xl/"):
                    path = "xl/" + path
                targets[rel.get("Id", "")] = path
    names, order = [], []
    for index, sheet in enumerate(wb.iter(f"{_MAIN}sheet")):
        name = sheet.get("name") or f"Лист {index + 1}"
        member = targets.get(sheet.get(f"{_REL}id", ""), f"xl/worksheets/sheet{index + 1}.xml")
        names.append(name)
        order.append((name, member))
    if not order:
        return ["Лист 1"], [("Лист 1", "xl/worksheets/sheet1.xml")]
    return names, order


def _col_index(cell_ref: str) -> int:
    """A1 → 1, B2 → 2 (letters only; unknown refs keep document order)."""
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    if not letters:
        return 0
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index


def _xlsx_sheet_rows(raw: bytes, shared: list[str]) -> list[str]:
    root = ET.fromstring(raw)
    lines: list[str] = []
    for row in root.iter(f"{_MAIN}row"):
        cells: list[str] = []
        for cell in row.iter(f"{_MAIN}c"):
            value = _xlsx_cell_value(cell, shared)
            if value is None:
                continue
            col = _col_index(cell.get("r", ""))
            while len(cells) < col - 1 and col > 0:
                cells.append("")
            cells.append(value[:MAX_CELL_CHARS])
            if len(cells) >= MAX_XLSX_COLS:
                break
        lines.append("\t".join(cells))
        if len(lines) >= MAX_XLSX_ROWS:
            lines.append(f"(строк больше {MAX_XLSX_ROWS}, обрезано по лимиту)")
            break
    return lines


def _xlsx_cell_value(cell, shared: list[str]) -> str | None:
    kind = cell.get("t")
    if kind == "inlineStr":
        node = cell.find(f"{_MAIN}is")
        if node is None:
            return None
        return "".join(t.text or "" for t in node.iter(f"{_MAIN}t"))
    value_node = cell.find(f"{_MAIN}v")
    if value_node is None or value_node.text is None:
        return None
    if kind == "s":
        try:
            return shared[int(value_node.text)]
        except (ValueError, IndexError):
            return None
    return value_node.text


# -------------------------------------------------------------------- SQLite

def _plural_rows(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} строка"
    if count % 10 in (2, 3, 4) and not 12 <= count % 100 <= 14:
        return f"{count} строки"
    return f"{count} строк"


def _extract_sqlite(path: Path) -> str:
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        tables = [row[0] for row in rows][:MAX_SQLITE_TABLES]
        if not tables:
            return "Ошибка: в базе SQLite нет таблиц."
        lines: list[str] = []
        for table in tables:
            count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            lines.append(f"### Таблица {table} — {_plural_rows(count)}")
            if ddl and ddl[0]:
                lines.append(ddl[0])
            lines.append("Первые строки (до 20):")
            sample = conn.execute(f'SELECT * FROM "{table}" LIMIT {MAX_SQLITE_SAMPLE_ROWS}').fetchall()
            for record in sample:
                fields = [str(value)[:MAX_CELL_CHARS] for value in record]
                lines.append(" | ".join(fields))
            lines.append("")
        return "\n".join(lines).strip() + "\n"
    finally:
        conn.close()


# ----------------------------------------------------------------------- PDF

def _extract_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader  # optional extra «docs» — imported lazily
    except ImportError:
        return (
            "Ошибка: для чтения PDF нужен пакет pypdf. Установите его "
            "(«pip install pypdf» или «pip install 'reeve[docs]'») и повторите чтение."
        )
    reader = PdfReader(str(path))
    total = len(reader.pages)
    if total == 0:
        return "Ошибка: в PDF нет страниц."
    lines: list[str] = []
    for index, page in enumerate(reader.pages[:MAX_PDF_PAGES]):
        lines.append(f"--- страница {index + 1} ---")
        text = page.extract_text() or ""
        lines.append(text.strip())
    if total > MAX_PDF_PAGES:
        lines.append(f"(страниц больше {MAX_PDF_PAGES}, обрезано по лимиту)")
    return "\n".join(lines).strip() + "\n"
