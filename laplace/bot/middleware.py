"""Authenticate Telegram senders before any router, then enforce turn quotas."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from laplace import linking
from laplace.accounts import Accounts, account_scope, configured
from laplace.bot.ratelimit import TokenBucket

_SETUP = (
    "Đăng nhập Laplace và kích hoạt tài khoản bằng mã mời của quản trị viên. "
    "Trong mục Trợ lý cá nhân, tạo mã ghép rồi gửi /pair <mã> trong chat riêng với bot."
)


async def _pair(message: Message, owner: int, code: str) -> None:
    if not code or message.forward_origin:
        await message.answer(_SETUP)
        return
    if await asyncio.to_thread(linking.pair, owner, code):
        await message.answer(
            "Đã ghép Telegram. Gửi /help để xem hướng dẫn hoặc /today để xem lịch."
        )
    else:
        await message.answer(
            "Không thể ghép. Kiểm tra mã và tài khoản Telegram. "
            "Nếu đã từng ghép, hãy dùng lại đúng tài khoản Telegram đó."
        )


class IdentityRateLimitMiddleware(BaseMiddleware):
    """Gắn identity vào ``data`` và áp token bucket cho message tốn tài nguyên.

    Lệnh (text bắt đầu bằng ``/``) không bị tính quota vì chúng rẻ và người
    dùng đang bị chặn vẫn cần ``/cancel`` hay ``/status``; chỉ tin nhắn tạo
    việc cho agent (văn bản thường, tài liệu) mới trừ token.
    """

    def __init__(self, bucket: TokenBucket | None = None) -> None:
        self.bucket = bucket or TokenBucket()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Bổ sung identity, kiểm tra quota rồi mới chuyển tiếp cho handler."""
        if not isinstance(event, (Message, CallbackQuery)) or event.from_user is None:
            return None

        user_id = event.from_user.id
        data["telegram_user_id"] = user_id
        data["username"] = event.from_user.username

        account = None
        if configured():
            message = event.message if isinstance(event, CallbackQuery) else event
            if (
                not isinstance(message, Message)
                or message.chat.type != "private"
                or message.chat.id != user_id
                or user_id <= 0
                or event.from_user.is_bot
                or (isinstance(event, CallbackQuery) and event.inline_message_id is not None)
            ):
                await event.answer("Chỉ dùng Laplace trong chat riêng với bot.")
                return None

            # Consume /pair here, never exempt an unverified sender from the gate
            # by passing a command prefix, document caption or callback to a router.
            if isinstance(event, Message) and event.text:
                parts = event.text.split(maxsplit=1)
                if parts and parts[0] == "/pair":
                    if self.bucket.allow(user_id):
                        await _pair(event, user_id, parts[1].strip() if len(parts) == 2 else "")
                    else:
                        await event.answer("Bạn gửi mã quá nhanh. Vui lòng thử lại sau.")
                    return None

            account = await asyncio.to_thread(lambda: Accounts().by_telegram(user_id))
            if account is None:
                await event.answer(_SETUP)
                return None

        # Consent decisions must remain usable even when new-turn quota is exhausted.
        if (
            isinstance(event, Message)
            and not (event.text or "").startswith("/")
            and not self.bucket.allow(user_id)
        ):
            wait_s = int(self.bucket.retry_after(user_id))
            await event.answer(
                f"Bạn đang gửi hơi nhanh. Vui lòng chờ khoảng {wait_s} giây rồi thử lại nhé."
            )
            return None

        if account is None:
            return await handler(event, data)
        with account_scope(account):
            return await handler(event, data)
