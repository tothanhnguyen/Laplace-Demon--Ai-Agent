"""Integration coverage for the read-only Telegram conversation browser."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.models import Conversation, Message, Task, User
from laplace.viewer import common, conversations
from laplace.viewer.app import create_app

_SECRET = "private-configured-value"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(common, "configured_secrets", lambda: (_SECRET,))
    reset_engine_for_tests("sqlite:///:memory:")
    try:
        init_db()
        with session_scope() as session:
            session.add(User(id=1, telegram_user_id=7654321, username="private_handle"))
            session.add(User(id=2, telegram_user_id=111, username="another_handle"))
            session.flush()
            session.add(Conversation(id=1, user_id=1, summary="internal memory"))
            session.add(Conversation(id=2, user_id=2))
        with TestClient(create_app()) as test_client:
            yield test_client
    finally:
        reset_engine_for_tests(None)


def _message(role, content, conversation=1):
    return Message(
        conversation_id=conversation, role=role, content=content,
        created_at=datetime(2026, 1, 12, 8, 4, 3),
    )


def test_empty_and_internal_only_conversations_are_not_browsable(client):
    assert "Chưa có hội thoại" in client.get("/conversations").text
    with session_scope() as session:
        session.add(_message("system", "do not render"))
        session.add(_message("tool", "private tool output", 2))
    text = client.get("/conversations").text
    assert "Chưa có hội thoại" in text
    assert "do not render" not in text and "private tool output" not in text
    for number in (1, 2, 999):
        assert client.get(f"/conversations/{number}").status_code == 404
    assert client.post("/conversations").status_code == 405
    assert client.get("/conversations?page=0").status_code == 422
    assert client.get("/conversations/1?before=2&after=1").status_code == 400
    assert client.get(f"/conversations/1?after={2**63}").status_code == 422


def test_latest_visible_session_opens_with_full_redacted_taskless_chat(client):
    long_text = "dòng đầu\n" + "đ" * 5100 + "\ndòng cuối"
    reply = f"<script>alert(9)</script> {_SECRET} email@example.com"
    with session_scope() as session:
        session.add_all([
            _message("user", "other conversation", 2),
            _message("user", long_text),
            _message("assistant", reply),
            _message("system", "internal system text", 2),
        ])
    response = client.get("/conversations")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    text = response.text
    assert text.index("/conversations/1?") < text.index("/conversations/2?")
    assert "Telegram …4321" in text and "2 tin nhắn" in text
    assert "2026-01-12 08:04:03" in text and "UTC" in text
    assert "Người dùng" in text and "Bot Laplace" in text
    assert text.index(long_text) < text.rindex("&lt;script&gt;")
    assert text.count("[REDACTED]") >= 2
    for hidden in ("<script>", _SECRET, "email@example.com", "private_handle", "7654321",
                   "another_handle", "Telegram 111", "internal memory", "internal system text"):
        assert hidden not in text
    other = client.get("/conversations/2").text
    assert "1 tin nhắn" in other and long_text not in other and _SECRET not in other
    with session_scope() as session:
        assert session.get(Message, 3).content == reply


def test_links_only_matching_requests_without_pairing_or_duplicating_messages(client):
    with session_scope() as session:
        session.add_all([
            _message("user", "failed request"),
            _message("assistant", "error reply"),
            _message("user", "no reply yet"),
        ])
        session.flush()
        for task_id, owner, conversation, request in [
            (11, 1, 1, 1), (12, 1, 1, 1), (13, 1, 2, 1), (14, 2, 1, 1),
            (15, 1, 1, 2), (16, 1, 1, None),
        ]:
            session.add(Task(
                id=task_id, user_id=owner, conversation_id=conversation,
                request_message_id=request, goal="private task goal", status="failed",
            ))
    text = client.get("/conversations/1").text
    assert text.count("failed request") == 1
    assert text.index("failed request") < text.index('href="/tasks/11"') < text.index("error reply")
    assert 'href="/tasks/12"' in text and "Thất bại" in text
    assert text.count('href="/tasks/') == 2 and "private task goal" not in text
    assert text.index("error reply") < text.rindex("no reply yet")


def test_cursor_pages_ignore_internal_rows_and_are_stable_during_new_turns(client, monkeypatch):
    monkeypatch.setattr(conversations, "PAGE_SIZE", 2)
    with session_scope() as session:
        session.add_all([
            _message("user", "first"), _message("assistant", "second"),
            _message("tool", "internal"), _message("user", "third"),
            _message("assistant", "fourth"),
        ])
    latest = client.get("/conversations/1").text
    assert "4 tin nhắn" in latest and "before=4" in latest and "after=" not in latest
    assert ">second</p>" not in latest
    assert latest.index(">third</p>") < latest.index(">fourth</p>")
    with session_scope() as session:
        session.add(_message("user", "fifth"))
    oldest = client.get("/conversations/1?before=4").text
    assert "after=2" in oldest and "before=" not in oldest
    assert oldest.index(">first</p>") < oldest.index(">second</p>")
    assert ">third</p>" not in oldest
    middle = client.get("/conversations/1?after=2").text
    assert "before=4" in middle and "after=5" in middle
    assert middle.index(">third</p>") < middle.index(">fourth</p>")
    assert "Tin mới nhất" in client.get("/conversations/1?before=1").text


def test_older_sessions_and_bookmarks_stay_accessible(client, monkeypatch):
    monkeypatch.setattr(conversations, "_SESSIONS_PER_PAGE", 1)
    with session_scope() as session:
        session.add_all([_message("user", "older session"), _message("user", "newer session", 2)])
    first = client.get("/conversations").text
    assert "newer session" in first and "older session" not in first and "page=2" in first
    second = client.get("/conversations?page=2").text
    assert "older session" in second and "newer session" not in second
    assert "older session" in client.get("/conversations/1").text
    assert "Về trang đầu" in client.get("/conversations?page=3").text
