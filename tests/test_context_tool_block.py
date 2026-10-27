"""Sprint 8 C1: the AVAILABLE TOOLS block lists only tools the current turn can use."""

import pytest

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests
from laplace.llm.mock import MockLLM
from laplace.services import chat, memory


@pytest.fixture(autouse=True)
def _runtime(monkeypatch, tmp_path):
    reset_engine_for_tests(f"sqlite:///{tmp_path / 'r.sqlite'}")
    init_db()
    memory.start_chat_admission()
    monkeypatch.setattr(
        chat, "Settings",
        lambda: Settings(_env_file=None, context_max_chars=12_000, timezone="UTC", max_steps=5),
    )
    monkeypatch.setattr(
        chat.approvals, "Settings", lambda: Settings(_env_file=None, approval_timeout_seconds=900)
    )
    yield
    chat.interrupt_paused_turns()
    memory.start_chat_admission()
    reset_engine_for_tests(None)


def _system_of_first_call(monkeypatch, text, *, attachments=None, script=None):
    provider = MockLLM(script=script or [{"action": "final", "final_answer": "ok"}])
    monkeypatch.setattr(chat, "get_provider", lambda: provider)
    chat.handle_message(8401, "c1", text, attachments=attachments)
    return provider.calls[0]["messages"][0]["content"]


def test_plain_request_offers_web_tools_only(monkeypatch) -> None:
    system = _system_of_first_call(monkeypatch, "Hôm nay bạn thấy thế nào?")
    assert '"name":"web_search"' in system and '"name":"fetch_page"' in system
    for name in ("create_reminder", "update_reminder", "cancel_reminder", "read_document"):
        assert f'"name":"{name}"' not in system


def test_remind_directive_adds_reminder_tools(monkeypatch) -> None:
    script = [
        {"action": "tool", "tool": "create_reminder",
         "params": {"message": "họp", "delay_seconds": 600}},
    ]
    system = _system_of_first_call(monkeypatch, "/remind nhắc tôi họp sau 10 phút", script=script)
    assert '"name":"create_reminder"' in system and '"name":"read_document"' not in system


def test_attachment_adds_read_document(monkeypatch, tmp_path) -> None:
    note = tmp_path / "note.txt"
    note.write_text("x", encoding="utf-8")
    system = _system_of_first_call(monkeypatch, "đọc file", attachments={"note.txt": note})
    assert '"name":"read_document"' in system and '"name":"create_reminder"' not in system


def test_unlisted_reminder_proposal_is_still_refused_by_the_gateway(monkeypatch) -> None:
    script = [
        {"action": "tool", "tool": "create_reminder",
         "params": {"message": "lén", "delay_seconds": 600}},
    ]
    provider = MockLLM(script=script)
    monkeypatch.setattr(chat, "get_provider", lambda: provider)
    reply = chat.handle_message(8402, "c1", "tạo nhắc nhở giúp")
    assert "/remind" in reply.text and len(provider.calls) == 1


def test_offered_tools_size_difference_is_material() -> None:
    from laplace.prompts import system_message

    full = len(system_message({})["content"])
    web_only = len(system_message({}, tool_names=chat.WEB_TOOLS)["content"])
    assert full - web_only > 2_000
