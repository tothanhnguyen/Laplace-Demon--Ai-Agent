"""Private Telegram transport for the local agenda."""

import asyncio
import logging
from datetime import datetime
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from laplace.accounts import Account, Accounts, account_scope, configured
from laplace.linking import still_linked
from laplace.personal.store import Store, log
from laplace.personal.types import TZ
from laplace.personal.worker import Worker

logger = logging.getLogger(__name__)
_SETUP = 'Kiểm tra kết nối Telegram trong mục Trợ lý trên dashboard.'


def _private(message: Message, owner: int) -> bool:
    return message.chat.type == 'private' and message.chat.id == owner and owner > 0


def build(bot: Bot, directory: str | None) -> tuple[Router, Worker]:
    loop = asyncio.get_running_loop()
    router = Router(name='personal')

    def send(owner: int, text: str, code: str) -> int:
        if configured() and not still_linked(owner):
            raise PermissionError('Telegram not linked')
        keyboard = None
        if code:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='Thêm lịch', callback_data=f'cal:yes:{code}'),
                InlineKeyboardButton(text='Bỏ qua', callback_data=f'cal:no:{code}'),
            ]])

        async def deliver():
            return await bot.send_message(
                owner, text, reply_markup=keyboard, disable_web_page_preview=True,
                protect_content=True, request_timeout=12,
            )

        future = asyncio.run_coroutine_threadsafe(deliver(), loop)
        try:
            return future.result(timeout=15).message_id
        except TimeoutError:
            future.cancel()
            raise

    worker = Worker(None if configured() else Store(directory), send)

    # Multi-account pairing is consumed by the gate before router dispatch.
    async def pair(message: Message, command: CommandObject, telegram_user_id: int):
        if not _private(message, telegram_user_id):
            await message.answer('Chỉ ghép trong chat riêng. Hãy tạo mã mới trên dashboard.')
            return
        ok = await asyncio.to_thread(worker.store.pair, telegram_user_id, command.args or '')
        await message.answer('Đã ghép Telegram. Gửi /today để xem lịch Laplace.' if ok
                             else 'Mã không đúng, đã hết hạn hoặc đã ghép.')

    if not configured():
        router.message.register(pair, Command('pair'))

    @router.message(Command('today'))
    async def today(message: Message, telegram_user_id: int):
        if not _private(message, telegram_user_id):
            await message.answer('Hãy mở chat riêng với bot để xem lịch.')
            return
        try:
            await asyncio.to_thread(worker.today, telegram_user_id, datetime.now(TZ))
        except Exception:
            await message.answer(_SETUP)

    @router.callback_query(F.data.startswith('cal:'))
    async def decide(query: CallbackQuery, telegram_user_id: int):
        message = query.message
        fields = (query.data or '').split(':')
        if (not isinstance(message, Message) or not _private(message, telegram_user_id)
                or len(fields) != 3 or fields[1] not in ('yes', 'no')):
            await query.answer('Không thể duyệt ở đây.')
            return
        await query.answer()
        try:
            result = await asyncio.to_thread(worker.decide, telegram_user_id, message.message_id,
                                             fields[2], fields[1] == 'yes')
        except Exception:
            await message.answer('Chưa lưu được lịch. Vui lòng thử lại.')
            return
        await message.edit_text(f'{message.text}\n\n{result}', disable_web_page_preview=True)

    return router, worker


async def document(worker: Worker, message: Message, owner: int, path: Path) -> None:
    if not _private(message, owner):
        return
    try:
        if not await asyncio.to_thread(worker.document, owner, path):
            await message.answer(_SETUP)
    except Exception:
        await message.answer('Không thể lấy lịch từ tài liệu. Kiểm tra kết nối và model AI.')


def _tick(worker: Worker, now: datetime) -> None:
    try:
        worker.tick(now)
    except Exception:
        logger.warning('Chưa thể gửi lịch cá nhân')
        try:
            with worker.store.transaction() as db:
                log(db, 'Chưa thể gửi bản tin. Kiểm tra Telegram.')
        except Exception:
            logger.warning('Không thể ghi nhật ký lịch cá nhân')


def _tick_account(worker: Worker, account: Account, now: datetime) -> None:
    with account_scope(account):
        if account.telegram_id and still_linked(account.telegram_id):
            _tick(worker, now)


async def tick_all(worker: Worker, now: datetime) -> None:
    if not configured():
        await asyncio.to_thread(_tick, worker, now)
        return
    for account in await asyncio.to_thread(lambda: Accounts().linked_accounts()):
        await asyncio.to_thread(_tick_account, worker, account, now)


async def run(worker: Worker) -> None:
    while True:
        try:
            await tick_all(worker, datetime.now(TZ))
        except Exception:
            logger.warning('Không thể kiểm tra tài khoản gửi lịch')
        await asyncio.sleep(30)
