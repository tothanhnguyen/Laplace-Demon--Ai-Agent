import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from laplace.bot import personal
from laplace.personal import worker
from laplace.personal.store import Store
from laplace.personal.types import TZ, Candidate, Detection, Event

OWNER = 1234
NOW = datetime(2099, 1, 1, 7, tzinfo=TZ)
EVENT = Event('Họp nhóm', NOW + timedelta(hours=2), NOW + timedelta(hours=3))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = Store(str(tmp_path / 'personal'))
    with store.transaction() as db:
        code = store.issue(db)
    assert not store.pair(25, code + 'x')
    assert store.pair(OWNER, code)
    assert not store.pair(25, code)
    with store.transaction() as db:
        store.policy(db, 'on')
    sent = []
    agent = worker.Worker(store, lambda *args: sent.append(args) or len(sent))
    detected = Detection((Candidate(EVENT, '09:00', True),))
    monkeypatch.setattr(worker, '_extract', lambda *_: detected)
    path = tmp_path / 'meeting.txt'
    path.write_text('Họp nhóm 2099-01-01 09:00-10:00 ICT')
    return agent, sent, path


def test_morning_once_across_restart_and_catchup(setup):
    agent, sent, _ = setup
    with agent.store.transaction() as db:
        worker.calendar.create_event(db, EVENT)
    agent.tick(NOW - timedelta(seconds=1))
    assert not sent
    agent.tick(NOW)
    restarted = worker.Worker(agent.store, agent.send)
    restarted.tick(NOW + timedelta(hours=4))
    assert len(sent) == 1 and sent[0][0] == OWNER and '09:00' in sent[0][1]
    restarted.tick(NOW + timedelta(days=1, hours=2))
    assert len(sent) == 2 and 'không có sự kiện' in sent[-1][1]


def test_preview_is_bound_to_message_owner_expiry_and_single_use(setup):
    agent, sent, path = setup
    assert not agent.document(25, path) and not sent
    assert agent.document(OWNER, path)
    owner, _, code = sent[0]
    assert code and owner == OWNER
    agent.decide(25, 1, code, True)
    agent.decide(OWNER, 2, code, True)
    agent.today(OWNER, NOW)
    assert 'không có sự kiện' in sent[-1][1]
    agent.decide(OWNER, 1, code, True)
    agent.decide(OWNER, 1, code, True)
    agent.today(OWNER, NOW)
    assert sent[-1][1].count(EVENT.title) == 1


def test_unpairing_clears_calendar_and_invalidates_pending_actions(setup):
    agent, sent, path = setup
    agent.document(OWNER, path)
    with agent.store.transaction() as db:
        worker.calendar.create_event(db, EVENT)
        agent.store.reset(db)
        code = agent.store.issue(db)
    assert agent.store.pair(25, code)
    agent.decide(OWNER, 1, sent[0][2], True)
    agent.today(25, NOW)
    assert 'không có sự kiện' in sent[-1][1]
    with pytest.raises(ValueError):
        agent.today(OWNER, NOW)


def test_expiry_and_conflict_race_never_overwrite_agenda(setup):
    agent, sent, path = setup
    agent.document(OWNER, path)
    with agent.store.transaction() as db:
        db.execute('UPDATE actions SET expires=1')
    agent.decide(OWNER, 1, sent[0][2], True)
    agent.document(OWNER, path)
    assert sent[1][2]
    with agent.store.transaction() as db:
        other = Event('Khám bệnh', EVENT.start, EVENT.end)
        assert worker.calendar.create_event(db, other) == 'created'
    assert 'Trùng giờ' in agent.decide(OWNER, 2, sent[1][2], True)
    agent.today(OWNER, NOW)
    assert other.title in sent[-1][1] and EVENT.title not in sent[-1][1]


def test_telegram_transport_sends_private_inline_approval(tmp_path):
    sent = []

    async def send_message(*args, **kwargs):
        sent.append((args, kwargs))
        return SimpleNamespace(message_id=12)

    async def scenario():
        _, agent = personal.build(SimpleNamespace(send_message=send_message), str(tmp_path / 'bot'))
        return await asyncio.to_thread(agent.send, OWNER, 'meeting', 'test-code')

    assert asyncio.run(scenario()) == 12
    args, options = sent[0]
    buttons = options['reply_markup'].inline_keyboard[0]
    assert args[0] == OWNER and options['protect_content']
    assert [button.callback_data for button in buttons] == ['cal:yes:test-code', 'cal:no:test-code']
