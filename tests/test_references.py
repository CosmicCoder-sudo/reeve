"""Context references: @file/@folder/@diff/@staged/@git/@url (offline).

Git fixtures are real repositories built with subprocess git in tmp;
@url runs against an injected httpx transport — no network.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_doc_extract import make_docx  # noqa: E402

from reeve.core.references import ATTACH_HEADER, expand  # noqa: E402


def run_git(workdir: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=workdir, check=True, capture_output=True)


def git_repo(tmp_path: Path) -> Path:
    run_git(tmp_path, "init", "-q")
    run_git(tmp_path, "config", "user.email", "t@example.com")
    run_git(tmp_path, "config", "user.name", "T")
    (tmp_path / "a.txt").write_text("первая\n", encoding="utf-8")
    run_git(tmp_path, "add", ".")
    run_git(tmp_path, "commit", "-q", "-m", "Первый коммит")
    return tmp_path


def test_no_references_is_passthrough(tmp_path):
    text = "Обычное сообщение без @ и с почтой a@b.ru"
    assert expand(text, tmp_path) == text


def test_file_reference_attaches_contents(tmp_path):
    (tmp_path / "notes.py").write_text("x = 1\n", encoding="utf-8")
    result = expand("Что тут: @file:notes.py", tmp_path)
    assert result.startswith("Что тут: @file:notes.py")
    assert ATTACH_HEADER in result
    assert "[@file:notes.py]" in result
    assert "x = 1" in result


def test_file_reference_with_line_range(tmp_path):
    (tmp_path / "big.txt").write_text("\n".join(f"строка {i}" for i in range(1, 11)), encoding="utf-8")
    result = expand("@file:big.txt:3-5", tmp_path)
    assert "строка 3" in result and "строка 5" in result
    assert "строка 1\n" not in result.split(ATTACH_HEADER)[1]


def test_missing_file_is_an_honest_section(tmp_path):
    result = expand("@file:нет-такого.py", tmp_path)
    assert "файл не найден" in result


def test_directory_points_to_folder_reference(tmp_path):
    (tmp_path / "pkg").mkdir()
    result = expand("@file:pkg", tmp_path)
    assert "@folder:pkg" in result


def test_document_format_converts(tmp_path):
    make_docx(tmp_path / "invoice.docx", ["Счёт на оплату"], None)
    result = expand("Прочитай @file:invoice.docx", tmp_path)
    assert "Счёт на оплату" in result


def test_folder_reference_lists_tree(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "__pycache__").mkdir()
    result = expand("@folder:pkg", tmp_path)
    assert "mod.py" in result
    assert "__pycache__" not in result


def test_diff_and_staged(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "a.txt").write_text("первая изменённая\n", encoding="utf-8")
    unstaged = expand("@diff", repo)
    assert "первая изменённая" in unstaged
    run_git(repo, "add", ".")
    staged = expand("@staged", repo)
    assert "первая изменённая" in staged
    assert "(нет изменений)" not in staged


def test_empty_diff_is_named(tmp_path):
    repo = git_repo(tmp_path)
    assert "(нет изменений)" in expand("@diff", repo)


def test_git_reference_shows_commits(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "b.txt").write_text("второй\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "Второй коммит")
    result = expand("@git:2", repo)
    assert "Первый коммит" in result and "Второй коммит" in result


def test_git_outside_repo_is_honest(tmp_path):
    result = expand("@git:1", tmp_path)
    assert "не удался" in result or "fatal" in result


def test_url_reference_uses_fetch_machinery(tmp_path, monkeypatch):
    import reeve.core.references as refs

    monkeypatch.setattr(
        refs, "_render_url", lambda arg, workdir: "Текст страницы"
    )
    result = expand("@url:https://example.com/page", tmp_path)
    assert "Текст страницы" in result


def test_url_failure_is_an_honest_section(tmp_path, monkeypatch):
    import reeve.core.references as refs
    from reeve.tools.web import FetchError

    def boom(url, max_chars, **kwargs):
        raise FetchError("Страница не отвечает.")

    monkeypatch.setattr(refs, "perform_fetch", boom)
    result = expand("@url:https://example.com/dead", tmp_path)
    assert "страница не прочитана" in result


def test_real_url_through_mock_transport(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><title>T</title><body>Привет, мир</body></html>",
                              headers={"content-type": "text/html"})

    import reeve.core.references as refs

    real = refs.perform_fetch

    def with_mock(url, max_chars):
        return real(url, max_chars=max_chars, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(refs, "perform_fetch", with_mock)
    result = expand("@url:https://example.com/", tmp_path)
    assert "Привет, мир" in result


def test_per_reference_and_total_caps(tmp_path):
    (tmp_path / "fat.txt").write_text("ж" * 30_000, encoding="utf-8")
    result = expand("@file:fat.txt", tmp_path)
    assert "обрезано до 20000" in result
    (tmp_path / "m.txt").write_text("м" * 40_000, encoding="utf-8")
    result = expand(
        "Раз @file:m.txt, два @file:m.txt, три @file:m.txt, четыре @file:m.txt", tmp_path
    )
    assert "приложенный контекст обрезан" in result


def test_multiple_references_make_multiple_sections(tmp_path):
    (tmp_path / "a.txt").write_text("А\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("Б\n", encoding="utf-8")
    result = expand("@file:a.txt и @file:b.txt", tmp_path)
    assert result.count("[@file:") == 2
    assert "А" in result and "Б" in result


def test_absolute_path_reference(tmp_path):
    outside = tmp_path.parent / "outside-ref.txt"
    outside.write_text("содержимое", encoding="utf-8")
    try:
        result = expand(f"@file:{outside}", tmp_path)
        assert "содержимое" in result
    finally:
        outside.unlink(missing_ok=True)
