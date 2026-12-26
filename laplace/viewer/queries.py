"""Read-only task queries and ownership predicates shared by the observation pages."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import false, func, or_, select, true
from sqlalchemy.orm import Session

from laplace.accounts import configured, current_account
from laplace.models import (
    Conversation,
    LLMCall,
    Message,
    Step,
    Task,
    ToolApproval,
    ToolCall,
    Trace,
    User,
)
from laplace.viewer.common import PAGE_SIZE, parse_json


class ViewerScope:
    """Scope live data by owner. A separate benchmark DB has only synthetic users."""

    def __init__(self, session: Session):
        account = current_account()
        self.legacy = account is None and not configured()
        self.user_id = None
        if account and account.admin and session.info.get("isolated_evaluation"):
            self.legacy = True
            return
        if account and account.active and not account.disabled and account.telegram_id is not None:
            self.user_id = session.scalar(
                select(User.id).where(User.telegram_user_id == account.telegram_id)
            )

    def owns(self, user_id):
        if self.legacy:
            return true()
        return user_id == self.user_id if self.user_id is not None else false()

    def conversation(self, conversation_id):
        if self.legacy:
            return true()
        return conversation_id.in_(select(Conversation.id).where(self.owns(Conversation.user_id)))

    def _request(self, message_id):
        return or_(
            message_id.is_(None),
            select(Message.id).where(
                Message.id == message_id, self.conversation(Message.conversation_id)
            ).exists(),
        )

    def tasks(self):
        if self.legacy:
            return true()
        return (
            self.owns(Task.user_id)
            & or_(Task.conversation_id.is_(None), self.conversation(Task.conversation_id))
            & self._request(Task.request_message_id)
        )

    def llm_calls(self):
        if self.legacy:
            return true()
        # Plain chat has a direct owner; historical calls may have only a task.
        # Where both are present they must agree. Never count unowned calls.
        owned_task = LLMCall.task_id.in_(select(Task.id).where(self.tasks()))
        return (
            or_(LLMCall.user_id.is_(None), self.owns(LLMCall.user_id))
            & or_(owned_task, LLMCall.task_id.is_(None) & self.owns(LLMCall.user_id))
            & self._request(LLMCall.request_message_id)
        )

    def tool_calls(self):
        if self.legacy:
            return true()
        return or_(
            ToolCall.approval_id.is_(None),
            select(ToolApproval.id).where(
                ToolApproval.id == ToolCall.approval_id,
                ToolApproval.task_id == ToolCall.task_id,
                self.owns(ToolApproval.user_id),
            ).exists(),
        )


def list_tasks(
    session: Session, *, status: str | None, date_from: datetime | None,
    date_to: datetime | None, page: int,
) -> dict[str, Any]:
    visible = ViewerScope(session).tasks()
    conditions = [visible]
    if status:
        conditions.append(Task.status == status)
    if date_from:
        conditions.append(Task.created_at >= date_from)
    if date_to:
        conditions.append(Task.created_at < date_to)
    total = session.scalar(select(func.count(Task.id)).where(*conditions)) or 0
    rows = session.execute(
        select(Task, User.username, User.telegram_user_id)
        .join(User, User.id == Task.user_id).where(*conditions)
        .order_by(Task.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
    ).all()
    tasks = [{"task": task, "username": username, "telegram_user_id": telegram_id}
             for task, username, telegram_id in rows]
    statuses = session.scalars(
        select(Task.status).where(visible).distinct().order_by(Task.status)
    ).all()
    return {"tasks": tasks, "total": total, "page": page,
            "pages": max(1, -(-total // PAGE_SIZE)), "statuses": statuses}


def _step_view(step: Step) -> dict[str, Any]:
    detail = parse_json(step.detail) or {}
    action = detail.get("action") if isinstance(detail, dict) else None
    return {
        "row": step,
        "action": action if isinstance(action, dict) else None,
        "observation": detail.get("observation") if isinstance(detail, dict) else None,
        "stop_reason": detail.get("stop_reason") if isinstance(detail, dict) else None,
        "task_state": detail.get("task_state") if isinstance(detail, dict) else None,
        "event": detail.get("event") if isinstance(detail, dict) else None,
    }


def task_detail(session: Session, task_id: int) -> dict[str, Any] | None:
    scope = ViewerScope(session)
    visible = select(Task).where(Task.id == task_id, scope.tasks())
    task = session.scalar(visible)
    if task is None:
        return None
    user = session.get(User, task.user_id)
    # SQLite may reuse IDs after a memory wipe. Keep the owner check on child reads.
    task_ids = visible.with_only_columns(Task.id)
    steps = session.scalars(
        select(Step).where(Step.task_id.in_(task_ids)).order_by(Step.id)
    ).all()
    tool_calls = session.scalars(
        select(ToolCall).where(ToolCall.task_id.in_(task_ids), scope.tool_calls())
        .order_by(ToolCall.id)
    ).all()
    llm_calls = session.scalars(
        select(LLMCall).where(LLMCall.task_id == task_id, scope.llm_calls()).order_by(LLMCall.id)
    ).all()
    traces = session.scalars(
        select(Trace).where(
            Trace.task_id.in_(task_ids),
            or_(Trace.conversation_id.is_(None), scope.conversation(Trace.conversation_id)),
        ).order_by(Trace.id)
    ).all()
    request = None
    if task.request_message_id:
        request = session.scalar(select(Message).where(
            Message.id == task.request_message_id, scope.conversation(Message.conversation_id)
        ))
    reply = None
    if request is not None:
        reply = session.scalars(
            select(Message).where(
                Message.conversation_id == request.conversation_id, Message.id > request.id,
                Message.role == "assistant", scope.conversation(Message.conversation_id),
            ).order_by(Message.id)
        ).first()
    verification = parse_json(task.verification_json) or {}
    return {
        "task": task, "user": user, "request_message": request, "reply_message": reply,
        "steps": [_step_view(step) for step in steps],
        "tool_calls": tool_calls, "llm_calls": llm_calls,
        "traces": [{"row": trace, "payload": parse_json(trace.payload_json)} for trace in traces],
        "verification_checks": verification.get("checks", []) if isinstance(verification, dict)
        else [],
        "llm_cost": sum(call.cost_usd for call in llm_calls),
        "llm_tokens": sum(call.prompt_tokens + call.completion_tokens for call in llm_calls),
    }
