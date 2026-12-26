"""Read-only session browser over persisted chat, independent of tasks and memory summaries."""

from __future__ import annotations

from collections import defaultdict

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from laplace.db import session_scope
from laplace.models import Conversation, Message, Task, User
from laplace.viewer.common import PAGE_SIZE
from laplace.viewer.queries import ViewerScope

_SESSIONS_PER_PAGE = 10
_MAX_ID = 2**63 - 1
_CHAT_ROLES = ("user", "assistant")


def _sessions(session: Session, page: int, conversation_id: int | None):
    # Message IDs define transcript order, as in repo.conversation_messages. Never
    # let an internal message become a preview or affect a session's position.
    scope = ViewerScope(session)
    bounds = (
        select(
            Message.conversation_id,
            func.min(Message.id).label("first_id"),
            func.max(Message.id).label("last_id"),
            func.count().label("size"),
        )
        .where(Message.role.in_(_CHAT_ROLES), scope.conversation(Message.conversation_id))
        .group_by(Message.conversation_id)
        .subquery()
    )
    query = (
        select(
            Conversation.id, Conversation.user_id, User.telegram_user_id,
            bounds.c.first_id, bounds.c.last_id, bounds.c.size,
            Message.created_at, Message.role, Message.content,
            func.count().over().label("total"),
        )
        .select_from(bounds)
        .join(Conversation, Conversation.id == bounds.c.conversation_id)
        .join(User, User.id == Conversation.user_id)
        .join(Message, Message.id == bounds.c.last_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
    )
    rows = session.execute(
        query.offset((page - 1) * _SESSIONS_PER_PAGE).limit(_SESSIONS_PER_PAGE)
    ).all()
    if conversation_id is None:
        return rows, rows[0] if rows else None
    current = next((row for row in rows if row.id == conversation_id), None)
    if current is None:
        # A bookmarked conversation can move to another page as users chat.
        current = session.execute(query.where(Conversation.id == conversation_id)).one_or_none()
        if current is None:
            raise HTTPException(status_code=404, detail="conversation not found")
    return rows, current


def _transcript(session: Session, current, before: int | None, after: int | None):
    # Cursor pages stay stable when the bot appends another reply mid-browse.
    query = select(Message).join(Conversation).where(
        Conversation.user_id == current.user_id, Message.conversation_id == current.id,
        Message.role.in_(_CHAT_ROLES),
    )
    if before is not None:
        query = query.where(Message.id < before)
    if after is not None:
        query = query.where(Message.id > after)
    query = query.order_by(Message.id if after is not None else Message.id.desc())
    messages = session.scalars(query.limit(PAGE_SIZE)).all()
    if after is None:
        messages.reverse()

    # A task is optional, and multiple tasks must not duplicate a message or
    # consume its neighbours' slots on the page.
    requests = [message.id for message in messages if message.role == "user"]
    tasks = defaultdict(list)
    if requests:
        for task in session.execute(
            select(Task.id, Task.request_message_id, Task.status)
            .where(
                Task.user_id == current.user_id,
                Task.conversation_id == current.id,
                Task.request_message_id.in_(requests),
            )
            .order_by(Task.id)
        ):
            tasks[task.request_message_id].append(task)
    return messages, tasks


def register(app: FastAPI, templates: Jinja2Templates) -> None:
    @app.get("/conversations")
    @app.get("/conversations/{conversation_id}")
    def conversations(
        request: Request,
        conversation_id: int | None = None,
        page: int = Query(1, ge=1, le=_MAX_ID // _SESSIONS_PER_PAGE),
        before: int | None = Query(None, ge=1, le=_MAX_ID),
        after: int | None = Query(None, ge=1, le=_MAX_ID),
    ):
        if conversation_id is not None and not 0 < conversation_id <= _MAX_ID:
            raise HTTPException(status_code=404, detail="conversation not found")
        if before is not None and after is not None:
            raise HTTPException(status_code=400, detail="use either before or after")
        with session_scope() as session:
            rows, current = _sessions(session, page, conversation_id)
            messages, tasks = _transcript(session, current, before, after) if current else ([], {})
        total = rows[0].total if rows else 0
        return templates.TemplateResponse(
            request, "conversations.html",
            {
                "sessions": rows, "current": current, "messages": messages, "tasks": tasks,
                "page": page, "pages": -(-total // _SESSIONS_PER_PAGE), "total": total,
                "forward": after is not None,
            },
            headers={"Cache-Control": "no-store"},
        )
