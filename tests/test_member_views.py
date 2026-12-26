"""Observation pages must follow verified Telegram ownership, not dashboard IDs or roles."""

import csv
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from laplace.accounts import Account, account_scope
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.models import Conversation, LLMCall, Message, Step, Task, ToolCall, Trace, User
from laplace.viewer.app import create_app

_MEMBER = Account(2, "alice", "alice@test.example", False, True, 71357)
_ADMIN = Account(1, "admin", "admin@test.example", True, True, 82468)


def _history(session, account, owner, status):
    day = datetime(2026, 1, owner)
    session.add(User(id=owner, telegram_user_id=account.telegram_id))
    session.flush()
    session.add(Conversation(id=owner, user_id=owner))
    session.flush()
    session.add_all([
        Message(id=10 * owner, conversation_id=owner, role="user", content=f"ask-{owner}"),
        Message(id=10 * owner + 1, conversation_id=owner, role="assistant",
                content=f"answer-{owner}"),
    ])
    session.flush()
    session.add(Task(id=owner, user_id=owner, conversation_id=owner, request_message_id=10 * owner,
                     goal=f"goal-{owner}", status=status, created_at=day))
    session.flush()
    session.add_all([
        Step(task_id=owner, step_index=0, name=f"step-{owner}"),
        Trace(task_id=owner, conversation_id=owner, step_index=0,
              payload_json=f'{{"event":"trace-{owner}"}}'),
        ToolCall(task_id=owner, tool_name=f"tool-{owner}"),
        LLMCall(task_id=owner, user_id=owner, provider=f"model-{owner}", purpose="agent",
                prompt_tokens=owner, cost_usd=owner, created_at=day),
        LLMCall(task_id=owner, provider="legacy", purpose="agent", cost_usd=0.25, created_at=day),
        LLMCall(user_id=owner, provider="chat", purpose="chat", cost_usd=0.5, created_at=day),
    ])


@pytest.fixture
def client(tmp_path, monkeypatch):
    reset_engine_for_tests("sqlite:///:memory:")
    try:
        init_db()
        with session_scope() as session:
            _history(session, _MEMBER, 1, "completed")
            _history(session, _ADMIN, 2, "failed")
            # These foreign keys are individually valid, but their owners disagree.
            session.add_all([
                Task(id=99, user_id=1, conversation_id=1, request_message_id=20, goal="mixed"),
                Trace(task_id=1, conversation_id=2, step_index=1,
                      payload_json='{"event":"foreign-trace"}'),
                LLMCall(task_id=1, user_id=2, provider="foreign-model", purpose="agent",
                        cost_usd=100),
                LLMCall(provider="unattributed", purpose="chat", cost_usd=200),
            ])
        # Exercise the real routes with the same ContextVar that login middleware sets.
        with TestClient(create_app()) as browser:
            monkeypatch.setenv("LAPLACE_ACCOUNTS_DIR", str(tmp_path / "accounts"))
            monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(tmp_path / "admin-ai"))
            yield browser
    finally:
        reset_engine_for_tests(None)


@pytest.mark.parametrize(("account", "owner", "other", "status"), [
    (_MEMBER, 1, 2, "completed"), (_ADMIN, 2, 1, "failed"),
])
def test_private_tasks_and_conversation_bookmarks(client, account, owner, other, status):
    with account_scope(account):
        listing = client.get("/tasks")
        assert listing.context["total"] == 1 and listing.context["statuses"] == [status]
        assert f"goal-{owner}" in listing.text and f"goal-{other}" not in listing.text
        detail = client.get(f"/tasks/{owner}")
        assert detail.status_code == 200
        for marker in ("goal", "ask", "answer", "trace", "model", "tool"):
            assert f"{marker}-{owner}" in detail.text
            assert f"{marker}-{other}" not in detail.text
        assert "foreign-trace" not in detail.text and "foreign-model" not in detail.text
        assert client.get(f"/tasks/{other}").status_code == 404
        assert client.get("/tasks/99").status_code == 404
        chats = client.get("/conversations")
        assert chats.context["total"] == 1 and f"ask-{owner}" in chats.text
        assert f"answer-{other}" not in chats.text
        assert f'href="/tasks/{owner}"' in chats.text
        assert client.get(f"/conversations/{other}?page=2&before=99").status_code == 404
        assert f"answer-{owner}" in client.get(f"/conversations/{owner}?page=2").text


@pytest.mark.parametrize(("account", "owner"), [(_MEMBER, 1), (_ADMIN, 2)])
def test_stats_and_csv_include_only_owned_usage(client, account, owner):
    with account_scope(account):
        stats = client.get("/stats").context
        assert stats["total"] == 1 and stats["avg_steps"] == 1
        assert stats["tools"] == [(f"tool-{owner}", 1, 0, 0.0)]
        assert stats["llm"]["calls"] == 3 and stats["llm"]["prompt_tokens"] == owner
        assert stats["llm"]["cost_usd"] == owner + 0.75
        rows = list(csv.DictReader(client.get("/stats.csv").text.splitlines()))
        assert len(rows) == 1 and rows[0]["day"] == f"2026-01-0{owner}"
        assert rows[0]["tasks"] == "1" and float(rows[0]["llm_cost_usd"]) == owner + 0.25


@pytest.mark.parametrize("account", [
    None, replace(_MEMBER, telegram_id=None), replace(_ADMIN, telegram_id=None),
    replace(_MEMBER, telegram_id=90000), replace(_MEMBER, active=False),
    replace(_MEMBER, disabled=True),
])
def test_missing_or_unverified_ownership_fails_closed(client, account):
    with account_scope(account) if account else nullcontext():
        tasks = client.get("/tasks").context
        assert tasks["total"] == 0 and tasks["statuses"] == []
        assert client.get("/tasks/1").status_code == 404
        assert client.get("/conversations").context["current"] is None
        assert client.get("/conversations/1").status_code == 404
        stats = client.get("/stats").context
        assert stats["total"] == stats["llm"]["calls"] == 0
        assert client.get("/stats.csv").text.splitlines() == [
            "day,tasks,completed,completion_rate,llm_cost_usd"
        ]
