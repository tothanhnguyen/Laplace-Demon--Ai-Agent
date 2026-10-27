"""Sprint 8 R4: the fourth web_search in a turn is refused and the turn answers from evidence."""

import pytest
from sqlalchemy import select

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.llm.mock import MockLLM
from laplace.models import Step, Task, ToolCall, Trace
from laplace.services import chat, memory
from laplace.tools.base import ToolPayload

URL = "https://example.test/evidence"


@pytest.fixture(autouse=True)
def _runtime(monkeypatch, tmp_path):
    reset_engine_for_tests(f"sqlite:///{tmp_path / 'r.sqlite'}")
    init_db()
    memory.start_chat_admission()
    monkeypatch.setattr(
        chat, "Settings",
        lambda: Settings(_env_file=None, context_max_chars=12_000, timezone="UTC", max_steps=8),
    )
    yield
    memory.start_chat_admission()
    reset_engine_for_tests(None)


def test_fourth_search_is_refused_and_turn_finishes_from_existing_results(
    monkeypatch, faulty_tool
):
    def search(args, _context):
        return ToolPayload(
            data={"query": args.query, "results": [{"title": "t", "url": URL, "content": "x"}]},
            sources=(URL,),
        )

    faulty_tool("web_search", [search])
    searches = [
        {"action": "tool", "tool": "web_search", "params": {"query": f"truy vấn {i}"}}
        for i in range(4)
    ]
    provider = MockLLM(script=[
        *searches,
        {"action": "final", "final_answer": "Trả lời từ ba lần tìm kiếm."},
    ])
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    reply = chat.handle_message(8301, "r4", "tìm thử nhiều lần")

    with session_scope() as session:
        task = session.scalar(select(Task))
        calls = list(session.scalars(select(ToolCall)))
        last = session.scalars(select(Step).order_by(Step.id.desc())).first()
        events = [t.payload_json for t in session.scalars(select(Trace))]
    assert task.status == "completed" and len(calls) == 3
    assert '"stop_reason": "final_after_search_limit"' in last.detail
    assert any('"event": "search_limit"' in e for e in events)
    # 4 proposals + 1 final-only decision that saw no tools and the search_limit reason
    assert len(provider.calls) == 5
    system = provider.calls[-1]["messages"][0]["content"]
    assert '"final_only_reason": "search_limit"' in system and "AVAILABLE TOOLS: []" in system
    assert "3 lượt tìm kiếm" in reply.text


def test_cap_keeps_required_reminder_effect_reachable(monkeypatch, faulty_tool):
    """H1: after the cap, a /remind turn must still be able to propose the reminder."""
    from laplace.config import Settings
    from laplace.services import approvals

    monkeypatch.setattr(
        approvals, "Settings", lambda: Settings(_env_file=None, approval_timeout_seconds=900)
    )

    def search(args, _context):
        return ToolPayload(
            data={"query": args.query, "results": [{"title": "t", "url": URL, "content": "x"}]},
            sources=(URL,),
        )

    faulty_tool("web_search", [search])
    searches = [
        {"action": "tool", "tool": "web_search", "params": {"query": f"giờ họp {i}"}}
        for i in range(4)
    ]
    provider = MockLLM(script=[
        *searches,
        {"action": "tool", "tool": "create_reminder",
         "params": {"message": "Họp nhóm", "delay_seconds": 600}},
    ])
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    reply = chat.handle_message(8302, "r4", "/remind nhắc tôi họp sau khi tìm trên web giờ họp")

    assert reply.pause is not None  # the reminder proposal reached the approval gate
    system = provider.calls[-1]["messages"][0]["content"]
    assert '"name":"create_reminder"' in system and '"name":"web_search"' not in system
    assert "\"final_only_reason\":" not in system
    chat.cancel_paused_turn(8302)


def test_repeated_cap_refusals_terminate_even_with_missing_effect(monkeypatch, faulty_tool):
    from laplace.config import Settings
    from laplace.services import approvals

    monkeypatch.setattr(
        approvals, "Settings", lambda: Settings(_env_file=None, approval_timeout_seconds=900)
    )

    def search(args, _context):
        return ToolPayload(data={"query": args.query, "results": []}, sources=())

    faulty_tool("web_search", [search])
    proposals = [
        {"action": "tool", "tool": "web_search", "params": {"query": f"q {i}"}} for i in range(6)
    ]
    provider = MockLLM(script=proposals + [{"action": "final", "final_answer": "bỏ cuộc"}] * 3)
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    reply = chat.handle_message(8303, "r4", "/remind nhắc tôi sau khi tìm web")

    with session_scope() as session:
        task = session.scalar(select(Task))
        calls = list(session.scalars(select(ToolCall)))
    assert task.status == "failed" and len(calls) == 3
    assert reply.pause is None and len(provider.calls) <= 9
