"""Tests for the built-in tools (file tools + web_search, offline).

The web search tests run against an injected httpx.MockTransport —
the test suite never touches the network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.tools import build_registry
from reeve.tools.files import MAX_LIST_ENTRIES, MAX_SEARCH_RESULTS


def run_tool(name: str, args: dict, workdir: Path) -> str:
    registry = build_registry()
    return registry.execute(name, args, workdir)


# ---------------------------------------------------------------- read_file

def test_read_file_returns_content(tmp_path):
    (tmp_path / "notes.txt").write_text("первая\nвторая\n", encoding="utf-8")
    assert run_tool("read_file", {"path": "notes.txt"}, tmp_path) == "первая\nвторая\n".rstrip()


def test_read_file_missing_file_is_error_text(tmp_path):
    result = run_tool("read_file", {"path": "нет-такого.txt"}, tmp_path)
    assert result.startswith("Ошибка") and "нет-такого.txt" in result


def test_read_file_partial_by_lines(tmp_path):
    (tmp_path / "big.txt").write_text("\n".join(f"строка {i}" for i in range(1, 31)), encoding="utf-8")
    result = run_tool("read_file", {"path": "big.txt", "start_line": 25, "max_lines": 10}, tmp_path)
    assert "строка 25" in result
    assert "строка 30" in result


def test_read_file_long_file_suggests_continuation(tmp_path):
    (tmp_path / "long.txt").write_text("\n".join(f"L{i}" for i in range(1, 1001)), encoding="utf-8")
    result = run_tool("read_file", {"path": "long.txt"}, tmp_path)
    assert "start_line=401" in result


def test_read_file_non_utf8_is_error(tmp_path):
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00binary")
    result = run_tool("read_file", {"path": "bin.dat"}, tmp_path)
    assert "не является текстовым" in result


def test_read_file_outside_workdir_needs_approval(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    from reeve.tools.files import read_file

    need = read_file.approval({"path": str(outside)}, tmp_path)
    assert need is not None and "вне рабочей папки" in need.title


# --------------------------------------------------------------- list_files

def test_list_files_recursive_with_sizes(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "plan.md").write_text("план", encoding="utf-8")
    (tmp_path / "report.txt").write_text("x" * 2048, encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert "docs/" in result
    assert "docs/plan.md" in result
    assert "report.txt (2.0 КБ)" in result


def test_list_files_skips_technical_dirs(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x", encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert ".git" not in result
    assert "__pycache__" not in result
    assert "src/app.py" in result


def test_list_files_cap(tmp_path):
    for i in range(MAX_LIST_ENTRIES + 50):
        (tmp_path / f"f{i:04}.txt").write_text("x", encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert "лимит" in result


def test_list_files_empty_and_missing(tmp_path):
    empty = tmp_path / "пусто"
    empty.mkdir()
    assert "пуст" in run_tool("list_files", {"path": "пусто"}, tmp_path)
    assert "Ошибка" in run_tool("list_files", {"path": "нет"}, tmp_path)


# ------------------------------------------------------------- search_files

def test_search_files_finds_with_line_numbers(tmp_path):
    (tmp_path / "a.txt").write_text("кот\nсобака\nКотенок\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("кот в доме\n", encoding="utf-8")
    result = run_tool("search_files", {"query": "кот"}, tmp_path)
    assert "a.txt:1: кот" in result
    assert "a.txt:3: Котенок" in result  # без учёта регистра
    assert "b.txt:1: кот в доме" in result


def test_search_files_no_match(tmp_path):
    (tmp_path / "a.txt").write_text("текст\n", encoding="utf-8")
    result = run_tool("search_files", {"query": "носорог"}, tmp_path)
    assert "Совпадений не найдено" in result


def test_search_files_respects_max_results(tmp_path):
    (tmp_path / "a.txt").write_text("\n".join(["игла"] * 200), encoding="utf-8")
    result = run_tool("search_files", {"query": "игла", "max_results": 5}, tmp_path)
    assert result.count("игла") == 5


def test_search_files_skips_binary(tmp_path):
    (tmp_path / "blob.bin").write_bytes("игла\x00игла".encode("utf-8"))
    result = run_tool("search_files", {"query": "игла"}, tmp_path)
    assert "Совпадений не найдено" in result


# --------------------------------------------------------------- write_file

def test_write_file_creates_parents_and_reports_size(tmp_path):
    result = run_tool("write_file", {"path": "проект/заметки/plan.md", "content": "план дня"}, tmp_path)
    target = tmp_path / "проект" / "заметки" / "plan.md"
    assert target.read_text(encoding="utf-8") == "план дня"
    assert "Записано" in result and "15 Б" in result


def test_write_file_overwrites(tmp_path):
    (tmp_path / "f.txt").write_text("старое", encoding="utf-8")
    run_tool("write_file", {"path": "f.txt", "content": "новое"}, tmp_path)
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "новое"


def test_write_file_outside_workdir_needs_approval(tmp_path):
    from reeve.tools.files import write_file

    need = write_file.approval({"path": "/etc/hosts", "content": "x"}, tmp_path)
    assert need is not None
    assert "запись вне рабочей папки" in need.title
    assert "/etc/hosts" in need.description


def test_write_inside_workdir_is_free(tmp_path):
    from reeve.tools.files import write_file

    assert write_file.approval({"path": "новый.txt", "content": "x"}, tmp_path) is None


def test_relative_escape_is_outside(tmp_path):
    """A "../x" path escapes the working folder — the guard must see that."""
    from reeve.tools.files import write_file

    need = write_file.approval({"path": "../утечка.txt", "content": "x"}, tmp_path)
    assert need is not None


# -------------------------------------------------------------- web_search

# A fragment of the DuckDuckGo html endpoint: title (behind the /l/?uddg=
# redirect) + snippet, then a result with a direct href. Attribute order
# differs between the two on purpose — the parser must not rely on it.
_DDG_HTML = """<html><body>
<div class="result">
  <a class="result__a" rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.nalog.gov.ru%2Fnew2026%2F&amp;rut=abc">НДС с 2026 года</a>
  <a class="result__snippet">Порог освобождения от НДС на УСН — 20 млн рублей.</a>
</div>
<div class="result">
  <a href="https://example.com/page" class="result__a">Прямая ссылка</a>
  <a class="result__snippet">Второй результат со сниппетом.</a>
</div>
</body></html>"""


def _ddg_transport(text: str):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=text)

    return httpx.MockTransport(handler)


def test_web_search_parses_results_offline():
    from reeve.tools.web import WebSearchConfig, perform_search

    hits = perform_search(
        "ставки НДС",
        5,
        config=WebSearchConfig(provider="duckduckgo", region=""),
        transport=_ddg_transport(_DDG_HTML),
    )
    assert len(hits) == 2
    assert hits[0].title == "НДС с 2026 года"
    assert hits[0].url == "https://www.nalog.gov.ru/new2026/"
    assert "20 млн рублей" in hits[0].snippet
    assert hits[1].url == "https://example.com/page"


def test_web_search_empty_page_is_no_hits():
    from reeve.tools.web import WebSearchConfig, perform_search

    hits = perform_search(
        "ничем",
        5,
        config=WebSearchConfig(provider="duckduckgo"),
        transport=_ddg_transport("<html><body></body></html>"),
    )
    assert hits == []


def test_web_search_http_error_raises_search_error():
    import httpx

    from reeve.tools.web import SearchError, WebSearchConfig, perform_search

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    with pytest.raises(SearchError, match="не отвечает"):
        perform_search("запрос", 5, config=WebSearchConfig(), transport=httpx.MockTransport(handler))


def test_web_search_unknown_provider_named_in_error():
    from reeve.tools.web import SearchError, WebSearchConfig, perform_search

    with pytest.raises(SearchError, match="Неизвестный поисковый провайдер"):
        perform_search("запрос", 5, config=WebSearchConfig(provider="яндекс"))


# A fragment of the Bing SERP: h2 > a (title link), then b_caption > p (snippet).
_BING_HTML = """<html><body><ol id="b_results">
<li class="b_algo">
  <h2><a href="https://www.nalog.gov.ru/new2026/" h="ID=SERP,1234.1">Налоговая реформа 2026</a></h2>
  <div class="b_caption"><p class="b_lineclamp4">Порог освобождения от НДС на УСН — 20 млн рублей.</p></div>
</li>
<li class="b_algo">
  <h2><a href="https://example.com/page">Второй результат</a></h2>
  <div class="b_caption"><p>Сниппет второй строки.</p></div>
</li>
</ol></body></html>"""


def test_web_search_bing_parses_results_offline():
    from reeve.tools.web import WebSearchConfig, perform_search

    hits = perform_search(
        "ставки НДС", 5, config=WebSearchConfig(provider="bing"), transport=_any_transport(_BING_HTML)
    )
    assert len(hits) == 2
    assert hits[0].title == "Налоговая реформа 2026"
    assert hits[0].url == "https://www.nalog.gov.ru/new2026/"
    assert "20 млн рублей" in hits[0].snippet
    assert hits[1].snippet == "Сниппет второй строки."


def test_format_results_caps_snippet_length():
    from reeve.tools.web import SNIPPET_LIMIT, SearchHit, format_results

    hits = [SearchHit(title="Хит", url="https://e.example/1", snippet="п" * 5000)]
    text = format_results("запрос", hits)
    assert "п" * SNIPPET_LIMIT + "…" in text  # cut with an ellipsis
    assert "п" * 2000 not in text


def test_format_results_caps_total_payload():
    from reeve.tools.web import RESULTS_CHAR_LIMIT, SearchHit, format_results

    long_snippet = "р" * 400
    hits = [SearchHit(title=f"Хит номер {n}", url=f"https://e.example/{n}", snippet=long_snippet) for n in range(40)]
    text = format_results("запрос", hits)
    assert len(text) <= RESULTS_CHAR_LIMIT + 120  # header grew, tail note stays
    assert "показаны первые" in text
    assert "не выдумывайте" in text  # the closing note survives the cut


def test_format_results_single_result_never_blank():
    """Even one oversized hit is rendered (never an empty list under the cap)."""
    from reeve.tools.web import SearchHit, format_results

    hits = [SearchHit(title="Хит", url="https://e.example/1", snippet="с" * 5000)]
    text = format_results("запрос", hits)
    assert "1. Хит" in text


def test_web_search_bing_skips_caption_links_without_h2(tmp_path):
    """Links outside h2 (cite, «похожие») must not become results."""
    from reeve.tools.web import _BingResultParser

    parser = _BingResultParser()
    parser.feed(_BING_HTML)
    assert all(not hit.url.startswith("https://bing.example") for hit in parser.hits)


def test_web_search_bing_unwraps_ck_redirect_links():
    """Bing wraps targets in /ck/a?...u=a1<base64url> — the model must get the real URL."""
    import base64 as b64mod

    from reeve.tools.web import WebSearchConfig, perform_search

    target = "https://www.nalog.gov.ru/new2026/"
    token = b64mod.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    redirect = f"https://www.bing.com/ck/a?!&&p=abc&u=a1{token}&ntb=1"
    html_text = (
        '<li class="b_algo"><h2><a href="' + redirect + '">Заголовок</a></h2>'
        '<div class="b_caption"><p>Суть.</p></div></li>'
    )
    hits = perform_search(
        "q", 5, config=WebSearchConfig(provider="bing"), transport=_any_transport(html_text)
    )
    assert hits[0].url == target


def test_web_search_ddg_antibot_is_search_error():
    import httpx

    from reeve.tools.web import SearchError, WebSearchConfig, perform_search

    challenge = "<html><body><p>If this persists visit anomaly assistance</p></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, text=challenge)

    with pytest.raises(SearchError, match="антибот"):
        perform_search("q", 5, config=WebSearchConfig(provider="duckduckgo"), transport=httpx.MockTransport(handler))


def _any_transport(text: str):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=text)

    return httpx.MockTransport(handler)


def test_web_search_tool_formats_hits(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod

    monkeypatch.setattr(
        web_mod,
        "perform_search",
        lambda query, limit, **kw: [
            web_mod.SearchHit(title="Заголовок", url="https://x.example", snippet="Суть")
        ],
    )
    result = run_tool("web_search", {"query": "погода в Казани"}, tmp_path)
    assert "Результаты поиска по «погода в Казани»" in result
    assert "https://x.example" in result
    assert "Суть" in result


def test_web_search_tool_no_results_is_honest(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod

    monkeypatch.setattr(web_mod, "perform_search", lambda query, limit, **kw: [])
    result = run_tool("web_search", {"query": "редкость"}, tmp_path)
    assert "ничего не найдено" in result


def test_web_search_tool_failure_tells_not_to_invent(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod
    from reeve.tools.web import SearchError

    def boom(query, limit, **kw):
        raise SearchError("Поисковый провайдер не отвечает (ConnectError).")

    monkeypatch.setattr(web_mod, "perform_search", boom)
    result = run_tool("web_search", {"query": "курс"}, tmp_path)
    assert result.startswith("Ошибка")
    assert "не выдумывайте" in result.lower()


def test_web_search_tool_empty_query(tmp_path):
    result = run_tool("web_search", {"query": "   "}, tmp_path)
    assert "пустой поисковый запрос" in result


def test_web_search_tool_clamps_max_results(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod

    seen: list[int] = []

    def record(query, limit, **kw):
        seen.append(limit)
        return []

    monkeypatch.setattr(web_mod, "perform_search", record)
    run_tool("web_search", {"query": "q", "max_results": 99}, tmp_path)
    assert seen == [10]  # HARD_MAX_RESULTS


def test_registry_unknown_tool_and_missing_args(tmp_path):
    registry = build_registry()
    assert "неизвестный инструмент" in registry.execute("абракадабра", {}, tmp_path)
    assert "обязательные аргументы" in registry.execute("write_file", {"path": "x.txt"}, tmp_path)


def test_registry_schemas_respect_enabled_filter():
    registry = build_registry()
    schemas = registry.wire_schemas(["read_file"])
    assert len(schemas) == 1
    assert schemas[0]["function"]["name"] == "read_file"
    assert schemas[0]["type"] == "function"


def test_registry_duplicate_register_raises():
    registry = build_registry()
    with pytest.raises(ValueError, match="уже зарегистрирован"):
        registry.register(registry.get("read_file"))


def test_registry_rejects_non_dict_arguments(tmp_path):
    registry = build_registry()
    result = registry.execute("read_file", ["не", "словарь"], tmp_path)
    assert "должны быть объектом" in result


# ---------------------------------------------------------------- edit_file

def test_edit_file_replaces_exact_fragment(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    result = run_tool("edit_file", {"path": "a.py", "old_string": "return 1", "new_string": "return 42"}, tmp_path)
    assert "заменено 1" in result
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "def f():\n    return 42\n"


def test_edit_file_rejects_ambiguous_fragment(tmp_path):
    (tmp_path / "a.txt").write_text("x\nx\n", encoding="utf-8")
    result = run_tool("edit_file", {"path": "a.txt", "old_string": "x", "new_string": "y"}, tmp_path)
    assert "встречается 2 раз" in result
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x\nx\n"


def test_edit_file_replace_all(tmp_path):
    (tmp_path / "a.txt").write_text("x\nx\n", encoding="utf-8")
    result = run_tool(
        "edit_file", {"path": "a.txt", "old_string": "x", "new_string": "y", "replace_all": True}, tmp_path
    )
    assert "заменено 2" in result
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "y\ny\n"


def test_edit_file_missing_fragment_is_error(tmp_path):
    (tmp_path / "a.txt").write_text("содержимое", encoding="utf-8")
    result = run_tool("edit_file", {"path": "a.txt", "old_string": "нету", "new_string": "y"}, tmp_path)
    assert "не найден" in result
    assert "содержимое" in (tmp_path / "a.txt").read_text(encoding="utf-8")


def test_edit_file_missing_file_and_empty_old(tmp_path):
    assert "не найден" in run_tool("edit_file", {"path": "нет.txt", "old_string": "a", "new_string": "b"}, tmp_path)
    # An empty required argument never reaches the tool — the registry refuses it.
    assert "обязательные аргументы" in run_tool(
        "edit_file", {"path": "a.txt", "old_string": "", "new_string": "b"}, tmp_path
    )


def test_edit_file_outside_workdir_needs_approval(tmp_path):
    from reeve.tools.files import edit_file

    need = edit_file.approval({"path": str(tmp_path.parent / "вне.txt"), "old_string": "a", "new_string": "b"}, tmp_path)
    assert need is not None
    assert edit_file.approval({"path": "внутри.txt", "old_string": "a", "new_string": "b"}, tmp_path) is None


# ---------------------------------------------------------------- web_fetch

_FETCH_HTML = (
    "<html><head><title>Ставки 2026</title>"
    "<style>body{}</style><script>track()</script></head>"
    "<body><h1>НДС</h1><p>Порог   20 млн.</p><p>Второй абзац</p></body></html>"
)


def _fetch_transport(body: bytes, content_type: str, status: int = 200):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-type": content_type}, content=body)

    return httpx.MockTransport(handler)


def test_web_fetch_extracts_text_and_title():
    from reeve.tools.web import perform_fetch

    outcome = perform_fetch(
        "https://example.com/doc", max_chars=15000, transport=_fetch_transport(_FETCH_HTML.encode(), "text/html; charset=utf-8")
    )
    assert outcome.title == "Ставки 2026"
    assert "Порог 20 млн." in outcome.text
    assert "НДС" in outcome.text
    assert "track()" not in outcome.text  # script bodies are dropped
    assert outcome.truncated is False


def test_web_fetch_truncates_at_limit():
    from reeve.tools.web import perform_fetch

    outcome = perform_fetch(
        "https://example.com/long", max_chars=50, transport=_fetch_transport(b"<p>" + b"x" * 500 + b"</p>", "text/html")
    )
    assert outcome.truncated is True
    assert len(outcome.text) == 50


def test_web_fetch_refuses_binary_and_http_error():
    from reeve.tools.web import FetchError, perform_fetch

    with pytest.raises(FetchError, match="не текст"):
        perform_fetch("https://example.com/i.png", max_chars=100, transport=_fetch_transport(b"\x89PNG", "image/png"))
    with pytest.raises(FetchError, match="ошибкой 404"):
        perform_fetch("https://example.com/gone", max_chars=100, transport=_fetch_transport(b"nope", "text/plain", status=404))


def test_web_fetch_refuses_non_http_scheme():
    from reeve.tools.web import FetchError, perform_fetch

    with pytest.raises(FetchError, match="http"):
        perform_fetch("file:///etc/passwd", max_chars=100)


def test_web_fetch_tool_reports_honestly(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod

    def raise_fetch(url, *, max_chars, **kw):
        raise web_mod.FetchError("Страница не отвечает (ConnectError).")

    monkeypatch.setattr(web_mod, "perform_fetch", raise_fetch)
    result = run_tool("web_fetch", {"url": "https://x.example"}, tmp_path)
    assert "Ошибка" in result
    assert "не выдумывайте" in result


def test_web_fetch_tool_formats_page(tmp_path, monkeypatch):
    from reeve.tools import web as web_mod

    monkeypatch.setattr(
        web_mod,
        "perform_fetch",
        lambda url, *, max_chars, **kw: web_mod.FetchOutcome(
            url=url, title="Титул", text="Текст страницы.", truncated=False, content_type="text/html"
        ),
    )
    result = run_tool("web_fetch", {"url": "https://x.example/page"}, tmp_path)
    assert "Текст страницы." in result
    assert "внешние данные" in result  # injection caveat present


def test_web_fetch_tool_empty_url(tmp_path):
    result = run_tool("web_fetch", {"url": "  "}, tmp_path)
    assert "пустой адрес" in result


# ---------------------------------------------------------------- run_command

def test_run_command_executes_in_workdir_and_reports(tmp_path):
    from reeve.tools.terminal import run_command

    (tmp_path / "заметка.txt").write_text("привет", encoding="utf-8")
    result = run_command.run({"command": "cat заметка.txt"}, tmp_path)
    assert result.startswith("[готово]")
    assert "привет" in result


def test_run_command_failure_exit_code_is_honest(tmp_path):
    from reeve.tools.terminal import run_command

    result = run_command.run({"command": "exit 7"}, tmp_path)
    assert result.startswith("[код выхода 7]")


def test_run_command_trims_long_output(tmp_path):
    from reeve.tools.terminal import run_command

    result = run_command.run({"command": "python3 -c \"print('x' * 9000)\""}, tmp_path)
    assert "полный вывод" in result  # head/tail shown, the full stream spilled to a file


def test_run_command_always_needs_approval(tmp_path):
    """Shell is the widest surface: the guard sees every command, everywhere."""
    from reeve.approval import ApprovalNeed
    from reeve.tools.terminal import run_command

    for args in ({"command": "ls"}, {"command": "rm -rf /"}, {"command": "echo внутри папки"}):
        need = run_command.approval(args, tmp_path)
        assert isinstance(need, ApprovalNeed)
        assert args["command"][:50] in need.description


def test_run_command_empty_and_timeout(tmp_path):
    from reeve.tools.terminal import run_command

    assert "пустая команда" in run_command.run({"command": "  "}, tmp_path)
    assert "не уложилась" in run_command.run({"command": "sleep 5", "timeout_seconds": 1}, tmp_path)
    # A timeout above the hard max is clamped (0 → the 1-second floor), not honored.
    assert "не уложилась" in run_command.run({"command": "sleep 5", "timeout_seconds": 0}, tmp_path)


def test_run_command_registered_only_when_enabled(tmp_path, monkeypatch):
    """`[tools] terminal` gates the tool; default config leaves it out."""
    import reeve.runtime as runtime
    from fake_provider import FakeProvider

    import reeve.runtime as rt
    from reeve.approval import Mode
    from reeve.config import Config, Settings

    settings = Settings(config=Config(), config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    loop = runtime.build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert loop._registry.get("run_command") is None

    settings.config.tools.terminal = True
    loop_on = runtime.build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert loop_on._registry.get("run_command") is not None
    assert "run_command" in loop_on._enabled


# ---------------------------------------------------------------- ask_owner

def test_ask_owner_unattended_refuses_honestly(tmp_path):
    from reeve.tools.ask import build_ask_owner_tool

    for mode in ("oneshot", "scheduled"):
        result = build_ask_owner_tool(mode).run({"question": "какой формат отчёта?"}, tmp_path)
        assert "Некого спросить" in result
        assert "Не выдумывайте" in result


def test_ask_owner_roundtrip_with_choices_and_free_text(tmp_path):
    from reeve.tools.ask import build_ask_owner_tool

    answers = iter(["Б", "свой вариант"])
    tool = build_ask_owner_tool("interactive", ask=lambda q, c: next(answers))
    assert "Ответ владельца: Б" in tool.run({"question": "q", "choices": ["А", "Б"]}, tmp_path)
    assert "Ответ владельца: свой вариант" in tool.run({"question": "q"}, tmp_path)


def test_ask_owner_timeout_is_not_an_invented_answer(tmp_path):
    from reeve.tools.ask import build_ask_owner_tool

    tool = build_ask_owner_tool("interactive", ask=lambda q, c: None)
    result = tool.run({"question": "q", "choices": ["А"]}, tmp_path)
    assert "не ответил" in result
    assert "Не приписывайте" in result


def test_ask_owner_caps_and_recommended_marker(tmp_path):
    from reeve.tools.ask import build_ask_owner_tool

    tool = build_ask_owner_tool("interactive", ask=lambda q, c: "ok")
    assert "максимум 4" in tool.run({"question": "q", "choices": ["1", "2", "3", "4", "5"]}, tmp_path)
    assert "пустой вопрос" in tool.run({"question": "  "}, tmp_path)
    assert "choices должен быть массивом" in tool.run({"question": "q", "choices": "нет"}, tmp_path)

    stripping = build_ask_owner_tool("interactive", ask=lambda q, c: c[0])
    result = stripping.run({"question": "q", "choices": ["Вариант (Рекомендуется)", "Другой"]}, tmp_path)
    assert "Ответ владельца: Вариант" in result
    assert "Рекомендуется" not in result.split("Ответ владельца:")[1]


# --------------------------------------------------- write/edit verification

def test_write_and_edit_results_report_verification(tmp_path):
    ok = run_tool("write_file", {"path": "f.txt", "content": "содержимое"}, tmp_path)
    assert "проверено перечитыванием" in ok
    (tmp_path / "a.py").write_text("return 1\n", encoding="utf-8")
    edited = run_tool("edit_file", {"path": "a.py", "old_string": "return 1", "new_string": "return 42"}, tmp_path)
    assert "проверено перечитыванием" in edited
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "return 42\n"


def _lying_write(keep_half: bool, restore_old: bool = False):
    """A disk that does not take the write: truncates it or puts the old text back."""
    real_write = Path.write_bytes

    def write(self, data):
        if keep_half:
            real_write(self, data[: len(data) // 2])
        elif restore_old:
            real_write(self, self.read_text(encoding="utf-8").encode("utf-8"))
        else:
            real_write(self, data)

    return write


def test_a_write_that_does_not_stick_is_reported_not_assumed(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "write_bytes", _lying_write(keep_half=True))
    out = run_tool("write_file", {"path": "усечён.txt", "content": "полное содержимое файла"}, tmp_path)
    assert out.startswith("Ошибка: запись")
    assert "не подтвердилась при перечитывании" in out
    assert "перечитайте" in out
    monkeypatch.setattr(Path, "write_bytes", _lying_write(keep_half=False))


def test_a_lost_edit_is_reported(tmp_path, monkeypatch):
    """A concurrent rewrite puts the old text back: the model must not build on it."""
    (tmp_path / "a.py").write_text("return 1\n", encoding="utf-8")
    monkeypatch.setattr(Path, "write_bytes", _lying_write(keep_half=False, restore_old=True))
    out = run_tool("edit_file", {"path": "a.py", "old_string": "return 1", "new_string": "return 42"}, tmp_path)
    assert out.startswith("Ошибка: правка")
    assert "Перечитайте файл" in out
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "return 1\n"


# ------------------------------------------------------------ syntax check

def test_a_broken_python_write_is_flagged_at_once(tmp_path):
    out = run_tool("write_file", {"path": "сломан.py", "content": "def f(:\n    pass\n"}, tmp_path)
    assert "не собирается" in out and "строка 1" in out
    out = run_tool("write_file", {"path": "цел.py", "content": "def f():\n    pass\n"}, tmp_path)
    assert "не собирается" not in out


def test_an_edit_that_breaks_the_syntax_is_flagged(tmp_path):
    (tmp_path / "m.py").write_text("value = 1\n", encoding="utf-8")
    out = run_tool("edit_file", {"path": "m.py", "old_string": "value = 1", "new_string": "value = ("}, tmp_path)
    assert "не собирается" in out
    # And the fix clears the flag.
    out = run_tool("edit_file", {"path": "m.py", "old_string": "value = (", "new_string": "value = (1)"}, tmp_path)
    assert "не собирается" not in out


def test_a_broken_json_write_is_flagged(tmp_path):
    out = run_tool("write_file", {"path": "конфиг.json", "content": '{"a": 1,'}, tmp_path)
    assert "не собирается" in out
    out = run_tool("write_file", {"path": "ладно.json", "content": '{"a": 1}'}, tmp_path)
    assert "не собирается" not in out


def test_other_suffixes_are_not_checked(tmp_path):
    out = run_tool("write_file", {"path": "заметка.md", "content": "# незакрытая скобка (("}, tmp_path)
    assert "не собирается" not in out
