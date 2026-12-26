"""The private sender, not a form field, owns each account's Telegram data."""

import asyncio
import hashlib
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import bcrypt
import pytest
from aiogram import Dispatcher, Router
from aiogram.types import CallbackQuery, Chat, Document, Message, User
from fastapi import FastAPI
from fastapi.testclient import TestClient

from laplace import linking
from laplace.accounts import Accounts, account_scope, current_account
from laplace.bot import handlers, personal
from laplace.bot.middleware import IdentityRateLimitMiddleware
from laplace.config import Settings
from laplace.personal import calendar
from laplace.personal.store import config
from laplace.personal.types import TZ, Event
from laplace.viewer import login
from laplace.viewer import personal as dashboard
from laplace.viewer.common import build_templates
from tests.test_viewer_login import GET, ORIGIN, POST, PROXY, _field, _form

NOW = datetime(2099, 1, 1, 7, tzinfo=TZ)
PASSWORD = 'test-only-member'


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    monkeypatch.setenv('LAPLACE_ACCOUNTS_DIR', str(tmp_path / 'accounts'))
    monkeypatch.setenv('LAPLACE_PERSONAL_DIR', str(tmp_path / 'admin'))
    monkeypatch.setenv('LAPLACE_DASHBOARD_USER', 'owner')
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    return Accounts()


def _member(accounts, name='alice'):
    account = accounts.register(name, f'{name}@test.example', PASSWORD)
    assert accounts.activate(account.id, accounts.invite())
    return accounts.get(account.id)


def _change(account, action, digest=''):
    with linking.personal_store(account).transaction(read=True) as db:
        revision = str(config(db)['revision'])
    return linking.change(account, action, revision, digest)


def _message(owner, text=None, chat_type='private', **kwargs):
    return Message(
        message_id=1, date=NOW, chat=Chat(id=owner, type=chat_type),
        from_user=User(id=owner, is_bot=False, first_name='A'), text=text, **kwargs,
    )


def _callback(message, data='cal:yes:key'):
    return CallbackQuery(id='1', chat_instance='test', from_user=message.from_user,
                         message=message, data=data)


@pytest.fixture
def answers(monkeypatch):
    replies = []

    async def answer(self, text):
        replies.append(text)

    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(CallbackQuery, 'answer', answer)
    return replies


def test_dashboard_challenge_only_after_activation_and_only_private_sender(
    accounts, monkeypatch, answers,
):
    alice = accounts.register('alice', 'alice@test.example', PASSWORD)
    monkeypatch.setenv('LAPLACE_DASHBOARD_AUTH', '1')
    admin_hash = bcrypt.hashpw(b'test', bcrypt.gensalt(4)).decode()
    monkeypatch.setenv('LAPLACE_DASHBOARD_HASH', admin_hash)
    monkeypatch.setenv('LAPLACE_AI_ORIGIN', ORIGIN)
    monkeypatch.setenv('LAPLACE_AI_PROXY_TOKEN', PROXY)
    app = FastAPI()
    templates = build_templates()
    dashboard.register(app, templates)
    login.register(app, templates)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        form = {**_form(client), 'username': 'alice', 'password': PASSWORD}
        assert client.post('/login', headers=POST, data=form).status_code == 303
        assert client.get('/personal', headers=GET).headers['location'] == '/activate'
        assert client.post('/personal/pair', headers=POST, data={}).status_code == 403
        assert accounts.activate(alice.id, accounts.invite())
        page = client.get('/personal', headers=GET)
        fields = {k: _field(page, k) for k in ('csrf_token', 'revision')}
        bad = client.post('/personal/pair', headers=POST, data={**fields, 'telegram_id': 42})
        assert bad.status_code == 403
        response = client.post('/personal/pair', headers=POST, data=fields)
        code = re.search(r'/pair ([\w-]+)', response.text)[1]
        assert response.headers['cache-control'] == 'no-store'
        assert code not in client.get('/personal', headers=GET).text
        with accounts.transaction(read=True) as db:
            row = db.execute('SELECT pairing, expires FROM accounts WHERE id=?',
                             (alice.id,)).fetchone()
            assert row['pairing'] == hashlib.sha256(code.encode()).hexdigest()
            assert 590 < row['expires'] - time.time() <= 600
        gate = IdentityRateLimitMiddleware()
        for chat_type in ('group', 'private'):
            event = _message(1234, f'/pair {code}', chat_type)
            asyncio.run(gate(None, event, {}))  # Pairing must never dispatch to a handler.
            assert bool(accounts.by_telegram(1234)) == (chat_type == 'private')
        assert 'Đã ghép' in answers[-1]
        assert '1234' in client.get('/personal', headers=GET).text
        assert not linking.pair(4321, code)


def test_expiry_reset_and_permanent_reservation(accounts):
    alice = _member(accounts)
    bob = _member(accounts, 'bob')
    expired = _change(alice, 'pair')
    with accounts.transaction() as db:
        db.execute('UPDATE accounts SET expires=1 WHERE id=?', (alice.id,))
    assert not linking.pair(100, expired)
    replaced = _change(alice, 'pair')
    reset = _change(alice, 'pair')
    assert not linking.pair(100, replaced)
    _change(alice, 'reset')
    assert not linking.pair(100, reset)
    with pytest.raises(ValueError):
        linking.change(alice, 'pair', '0')
    assert linking.pair(100, _change(alice, 'pair'))
    bob_code = _change(bob, 'pair')
    assert not linking.pair(100, bob_code)
    _change(alice, 'reset')
    assert accounts.by_telegram(100) is None
    assert not linking.pair(100, bob_code)
    assert linking.pair(200, bob_code)
    again = _change(alice, 'pair')
    assert not linking.pair(300, again)
    assert linking.pair(100, again)
    assert accounts.by_telegram(100).id == alice.id


def test_atomic_pairing_rolls_back_and_only_one_sender_wins(accounts):
    alice = _member(accounts)
    code = _change(alice, 'pair')
    store = linking.personal_store(alice)
    with store.transaction() as db:
        db.execute("CREATE TRIGGER fail BEFORE UPDATE ON config "
                   "BEGIN SELECT RAISE(ABORT, 'disk error'); END")
    with pytest.raises(sqlite3.IntegrityError):
        linking.pair(1234, code)
    assert accounts.by_telegram(1234) is None
    with store.transaction() as db:
        db.execute('DROP TRIGGER fail')
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda owner: linking.pair(owner, code), [1234, 4321]))
    assert sum(outcomes) == 1
    with store.transaction(read=True) as db:
        assert config(db)['owner'] == accounts.get(alice.id).telegram_id
        assert config(db)['pairing'] == ''


def test_gate_blocks_before_nested_routers_and_scopes_callbacks_and_threads(accounts, answers):
    alice = _member(accounts)
    event = _message(1234, '/memory')
    seen = []
    dispatcher = Dispatcher()
    gate = IdentityRateLimitMiddleware()
    dispatcher.message.outer_middleware(gate)
    dispatcher.callback_query.outer_middleware(gate)
    child = Router()
    dispatcher.include_router(child)

    @child.callback_query()
    @child.message()
    async def show(update, telegram_user_id):
        assert current_account().telegram_id == telegram_user_id
        seen.append(await asyncio.create_task(asyncio.to_thread(current_account)))

    async def dispatch(update):
        kind = 'message' if isinstance(update, Message) else 'callback_query'
        await dispatcher.propagate_event(update_type=kind, event=update)
        assert current_account() is None

    for update in (event, _callback(event), _message(1234, '/help'),
                   _message(1234, caption='/pair fake', document=Document(
                       file_id='a', file_unique_id='b'))):
        asyncio.run(dispatch(update))
    assert not seen and '/pair' in answers[-1]
    assert linking.pair(1234, _change(alice, 'pair'))
    group = _message(1234, '/memory', 'group')
    for update in (group, _callback(group), _callback(event, 'ap:a:key'), event):
        asyncio.run(dispatch(update))
    assert seen == [accounts.get(alice.id)] * 2
    assert accounts.manage('disable', alice.id)
    asyncio.run(dispatch(event))
    asyncio.run(dispatch(_callback(event)))
    assert len(seen) == 2


def test_missing_model_stops_before_chat_and_download(accounts, answers):
    alice = _member(accounts)
    assert linking.pair(1234, _change(alice, 'pair'))
    with account_scope(accounts.get(alice.id)):
        asyncio.run(handlers.handle_text(_message(1234, 'Xin chào'), 1234, None))
        doc = Document(file_id='a', file_unique_id='b', file_size=10)
        asyncio.run(handlers.handle_document(_message(1234, document=doc), 1234))
    assert len(answers) == 2 and all('model AI' in reply for reply in answers)


def test_daily_tick_isolated_and_revocation_stops_delivery(accounts):
    sent = []

    async def send_message(owner, text, **kwargs):
        sent.append((current_account().telegram_id, owner, text))
        return SimpleNamespace(message_id=len(sent))

    alice = _member(accounts)
    for account, owner in ((alice, 100), (accounts.get(1), 200)):
        assert linking.pair(owner, _change(account, 'pair'))
        _change(account, 'policy', 'on')
        with linking.personal_store(account).transaction() as db:
            calendar.create_event(db, Event(account.username, NOW, NOW + timedelta(hours=1)))

    async def scenario():
        _, worker = personal.build(SimpleNamespace(send_message=send_message), None)
        await personal.tick_all(worker, NOW)
        await personal.tick_all(worker, NOW)
        assert len(sent) == 2
        assert accounts.manage('disable', alice.id)
        await personal.tick_all(worker, NOW + timedelta(days=1))

    asyncio.run(scenario())
    assert all(scoped == owner for scoped, owner, _ in sent)
    messages = {owner: text for _, owner, text in sent[:2]}
    assert 'alice' in messages[100] and 'owner' not in messages[100]
    assert 'owner' in messages[200] and 'alice' not in messages[200]
    assert len(sent) == 3 and sent[-1][1] == 200
