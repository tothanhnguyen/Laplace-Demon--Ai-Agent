"""Sprint 8 R1: 'đọc N nguồn' makes the runtime insist on N distinct fetch_page reads."""

import pytest
from sqlalchemy import select

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.llm.mock import MockLLM
from laplace.models import Task, ToolCall
from laplace.services import chat, memory
from laplace.tools.base import ToolPayload

URLS = ("https://example.test/one", "https://example.test/two", "https://example.test/three")


@pytest.fixture(autouse=True)
def _runtime(monkeypatch, tmp_path):
    reset_engine_for_tests(f"sqlite:///{tmp_path / 'r.sqlite'}")
    init_db()
    memory.start_chat_admission()
    monkeypatch.setattr(
        chat, "Settings",
        lambda: Settings(_env_file=None, context_max_chars=12_000, timezone="UTC", max_steps=6),
    )
    yield
    memory.start_chat_admission()
    reset_engine_for_tests(None)


@pytest.mark.parametrize(
    ("text", "reads"),
    [
        ("Tìm trên web lịch sử Python, đọc hai nguồn rồi tóm tắt.", 2),
        ("Tìm trên web: Python 3.14 ra khi nào? Đọc ít nhất một nguồn.", 1),
        ("Search the web for X and read both sources.", 2),
        ("Tìm trên web dự báo thời tiết", 0),
        ("Giải thích cụm 'đọc hai nguồn'", 0),
    ],
)
def test_required_source_reads_is_counted_from_the_request(text, reads) -> None:
    assert chat._required_source_reads(text) == reads
    assert ("fetch_page" in chat._required_web_tools(text)) == (reads >= 1)


def test_pending_fetch_until_two_distinct_urls_attempted() -> None:
    required = frozenset({"web_search", "fetch_page"})
    assert chat._pending_web_tools(required, {"web_search"}, URLS, required_reads=2) == (
        "fetch_page",
    )
    pending = chat._pending_web_tools(
        required, {"web_search", "fetch_page"}, URLS, fetch_attempted_urls=(URLS[0],),
        required_reads=2,
    )
    assert pending == ("fetch_page",)
    action = chat._required_web_action(
        "q", required, {"web_search", "fetch_page"}, URLS, fetch_attempted_urls=(URLS[0],),
        required_reads=2,
    )
    assert action.params["url"] == URLS[1]
    assert chat._pending_web_tools(
        required, {"web_search", "fetch_page"}, URLS, fetch_attempted_urls=URLS[:2],
        required_reads=2,
    ) == ()
    # A single search result cannot satisfy two reads: no infinite forcing.
    assert chat._pending_web_tools(
        required, {"web_search", "fetch_page"}, URLS[:1], fetch_attempted_urls=URLS[:1],
        required_reads=2,
    ) == ()


def test_runtime_forces_second_read_when_two_sources_requested(monkeypatch, faulty_tool):
    def search(args, _context):
        items = [{"title": "t", "url": url, "content": f"Nội dung {url}"} for url in URLS[:2]]
        return ToolPayload(data={"query": args.query, "results": items}, sources=URLS[:2])

    def fetch(args, _context):
        return ToolPayload(
            data={"query": args.query, "results": [{"url": args.url, "content": "Trang"}]},
            sources=(args.url,),
        )

    faulty_tool("web_search", [search])
    faulty_tool("fetch_page", [fetch])
    provider = MockLLM(script=[
        {"action": "tool", "tool": "web_search", "params": {"query": "lịch sử Python"}},
        {"action": "tool", "tool": "fetch_page", "params": {"url": URLS[0], "query": "Python"}},
        {"action": "final", "final_answer": "Tóm tắt sớm."},  # runtime replaces with 2nd read
        {"action": "final", "final_answer": "Tóm tắt đủ hai nguồn."},
    ])
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    text = "Tìm trên web lịch sử Python, đọc hai nguồn rồi tóm tắt."
    reply = chat.handle_message(8201, "r1", text)

    with session_scope() as session:
        task = session.scalar(select(Task))
        fetched = [c for c in session.scalars(select(ToolCall)) if c.tool_name == "fetch_page"]
    assert task.status == "completed"
    assert sorted(c.params_json.count("example.test") for c in fetched) == [1, 1]
    assert {c.params_json.split('"url": "')[1].split('"')[0] for c in fetched} == set(URLS[:2])
    assert "hai nguồn" in reply.text


def test_read_count_is_per_execution_not_per_recorded_url(monkeypatch, faulty_tool):
    """M1: a fetch whose result records a canonical URL variant still counts as one read."""
    canonical = "https://example.test/one?utm=x"

    def search(args, _context):
        items = [{"title": "t", "url": url, "content": "n"} for url in URLS[:2]]
        return ToolPayload(data={"query": args.query, "results": items}, sources=URLS[:2])

    def fetch(args, _context):
        # The service may report a different canonical source than the requested URL.
        return ToolPayload(
            data={"query": args.query, "results": [{"url": canonical, "content": "Trang"}]},
            sources=(canonical,),
        )

    faulty_tool("web_search", [search])
    faulty_tool("fetch_page", [fetch])
    provider = MockLLM(script=[
        {"action": "tool", "tool": "web_search", "params": {"query": "lịch sử Python"}},
        {"action": "tool", "tool": "fetch_page", "params": {"url": URLS[0], "query": "Python"}},
        {"action": "final", "final_answer": "Sớm."},
        {"action": "final", "final_answer": "Đủ hai nguồn."},
    ])
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    chat.handle_message(8202, "r1", "Tìm trên web lịch sử Python, đọc hai nguồn rồi tóm tắt.")

    with session_scope() as session:
        fetched = [c for c in session.scalars(select(ToolCall)) if c.tool_name == "fetch_page"]
    assert len(fetched) == 2
    assert {c.params_json.split('"url": "')[1].split('"')[0] for c in fetched} == set(URLS[:2])
