"""IdentityRateLimitMiddleware: identity injection, command exemption, quota refusal."""

import asyncio
from datetime import UTC, datetime

from aiogram.types import CallbackQuery, Chat, Message, User

from laplace.bot.middleware import IdentityRateLimitMiddleware
from laplace.bot.ratelimit import TokenBucket


def _message(text: str, user_id: int = 7) -> Message:
    return Message.model_construct(
        message_id=1, date=datetime.now(UTC),
        chat=Chat.model_construct(id=user_id, type="private"),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="t", username="tn"),
        text=text,
    )


def test_identity_is_injected_and_commands_bypass_quota(monkeypatch) -> None:
    bucket = TokenBucket()
    allowances = iter([True, False, True])
    monkeypatch.setattr(bucket, "allow", lambda _user_id: next(allowances))
    monkeypatch.setattr(bucket, "retry_after", lambda _user_id: 3.0)
    middleware = IdentityRateLimitMiddleware(bucket)
    seen = []

    async def handler(event, data):
        seen.append((data["telegram_user_id"], data["username"], event.text))
        return "ok"

    answers = []

    async def answer(self, text):
        answers.append(text)

    monkeypatch.setattr(Message, "answer", answer)
    assert asyncio.run(middleware(handler, _message("xin chào"), {})) == "ok"
    assert asyncio.run(middleware(handler, _message("xin chào"), {})) is None  # quota used
    assert answers and "chờ" in answers[0]
    assert asyncio.run(middleware(handler, _message("/cancel"), {})) == "ok"  # commands free
    assert [s[2] for s in seen] == ["xin chào", "/cancel"] and seen[0][:2] == (7, "tn")


def test_callbacks_pass_through_and_anonymous_events_are_dropped() -> None:
    middleware = IdentityRateLimitMiddleware(TokenBucket())
    seen = []

    async def handler(event, data):
        seen.append(data["telegram_user_id"])

    callback = CallbackQuery.model_construct(
        id="1", chat_instance="c",
        from_user=User.model_construct(id=9, is_bot=False, first_name="t"), data="x",
    )
    asyncio.run(middleware(handler, callback, {}))
    assert seen == [9]
    anonymous = Message.model_construct(message_id=2, date=datetime.now(UTC),
                                        chat=Chat.model_construct(id=1, type="private"),
                                        from_user=None, text="hi")
    assert asyncio.run(middleware(handler, anonymous, {})) is None and seen == [9]
