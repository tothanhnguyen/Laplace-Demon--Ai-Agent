"""Account lifecycle using independent HTTPS clients against one real viewer app."""

import re
from concurrent.futures import ThreadPoolExecutor

import bcrypt
import pytest
from fastapi.testclient import TestClient

from laplace.accounts import Accounts
from laplace.db import init_db, reset_engine_for_tests
from laplace.viewer.app import create_app

ORIGIN = 'https://members.example.test'
HEADERS = {'X-Laplace-Admin': 'isolated-member-test-proxy-token-123456', 'Origin': ORIGIN}
PASSWORD = 'private-test-password'


@pytest.fixture
def viewer(monkeypatch, tmp_path):
    monkeypatch.setenv('LAPLACE_DASHBOARD_AUTH', '1')
    monkeypatch.setenv('LAPLACE_DASHBOARD_USER', 'admin')
    hashed = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4))
    monkeypatch.setenv('LAPLACE_DASHBOARD_HASH', hashed.decode())
    monkeypatch.setenv('LAPLACE_AI_PROXY_TOKEN', HEADERS['X-Laplace-Admin'])
    monkeypatch.setenv('LAPLACE_AI_ORIGIN', ORIGIN)
    for kind in ('ACCOUNTS', 'AI_CONFIG', 'CHATGPT', 'PERSONAL'):
        path = tmp_path / kind
        path.mkdir(mode=0o700)
        monkeypatch.setenv(f'LAPLACE_{kind}_DIR', str(path))
    key = tmp_path / 'ACCOUNTS' / 'vault.key'
    key.write_bytes(bytes(range(32)))
    key.chmod(0o600)
    reset_engine_for_tests('sqlite:///:memory:')
    try:
        init_db()
        yield create_app()
    finally:
        reset_engine_for_tests(None)


def _client(app):
    return TestClient(app, base_url=ORIGIN, headers=HEADERS, follow_redirects=False)


def _csrf(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]


def _signup(client, name):
    token = _csrf(client.get('/register'))
    return client.post('/register', data={'username': name, 'email': f'{name}@example.org',
                                          'password': PASSWORD, 'csrf_token': token})


def _login(client, name):
    token = _csrf(client.get('/login'))
    return client.post('/login', data={'username': name, 'password': PASSWORD,
                                       'next': '/tasks', 'csrf_token': token})


def test_two_members_cannot_share_invites_sessions_or_admin_rights(viewer):
    with _client(viewer) as admin, _client(viewer) as alice, _client(viewer) as bob:
        assert _login(admin, 'admin').status_code == 303
        assert _signup(alice, 'alice').headers['location'] == '/activate'
        assert _signup(bob, 'bob').headers['location'] == '/activate'
        for path in ('/ai', '/tasks', '/stats.csv', '/personal', '/conversations', '/account'):
            assert alice.get(path).headers['location'] == '/activate'
        assert alice.post('/personal/pair').status_code == 403
        assert alice.post('/account/invite').status_code == 403
        auth = _csrf(admin.get('/account'))
        invitation = admin.post('/account/invite', data={'csrf_token': auth})
        code = re.search(r'id="invite-code">([\w-]+)<', invitation.text)[1]
        assert code not in admin.get('/account').text
        first = _csrf(alice.get('/activate'))
        second = _csrf(bob.get('/activate'))
        assert bob.post('/activate', data={'code': code, 'csrf_token': first}).status_code == 403
        result = alice.post('/activate', data={'code': code, 'csrf_token': first})
        assert result.headers['location'] == '/account'
        assert bob.post('/activate', data={'code': code, 'csrf_token': second}).status_code == 400
        assert bob.get('/ai').headers['location'] == '/activate'
        account = alice.get('/account')
        assert 'alice@example.org' in account.text and 'bob@example.org' not in account.text
        assert alice.get('/evals').status_code == 403
        assert alice.post('/account/invite', data={'csrf_token': first}).status_code == 403
        for path in ('/ai', '/personal', '/stats.csv', '/tasks', '/conversations'):
            assert alice.get(path).status_code == 200
        assert admin.post('/account/manage', data={
            'csrf_token': auth, 'action': 'disable', 'target': '2',
        }).status_code == 303
        assert alice.get('/account').headers['location'].startswith('/login')
        assert _login(alice, 'alice').status_code == 401
        admin.post('/account/manage', data={'csrf_token': auth, 'action': 'enable', 'target': '2'})
        assert _login(alice, 'alice').headers['location'] == '/account'
        assert bob.post('/logout', data={'csrf_token': second}).status_code == 303
        assert _login(bob, 'bob').headers['location'] == '/activate'


def test_invite_race_revocation_and_expiration(viewer):
    accounts = Accounts()
    members = [accounts.register(n, f'{n}@example.org', PASSWORD) for n in ('first', 'second')]
    expired = accounts.invite()
    with accounts.transaction() as db:
        db.execute('UPDATE invitations SET expires=0')
    assert not accounts.activate(members[0].id, expired)
    revoked = accounts.invite()
    assert accounts.manage('revoke', accounts.overview(1)['invites'][0]['id'])
    assert not accounts.activate(members[0].id, revoked)
    code = accounts.invite()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda m: accounts.activate(m.id, code), members))
    assert sorted(results) == [False, True]
    assert [accounts.get(m.id).active for m in members] == results
    assert not accounts.manage('disable', 1)


def test_signup_rejects_duplicate_admin_and_bad_csrf(viewer):
    with _client(viewer) as client:
        assert client.post('/register', data={
            'username': 'bob', 'email': 'bob@example.org', 'password': PASSWORD, 'csrf_token': '',
        }).status_code == 403
        assert _signup(client, 'ADMIN').status_code == 400
        assert _signup(client, 'a').status_code == 400
        assert not Accounts().overview(1)['members']


def test_authenticated_members_can_only_open_their_own_bookmarks(viewer):
    from laplace.db import session_scope
    from laplace.models import Conversation, Message, User

    with _client(viewer) as alice, _client(viewer) as bob:
        accounts = Accounts()
        for member_id, client, name in ((2, alice, 'alice'), (3, bob, 'bob')):
            assert _signup(client, name).status_code == 303
            assert accounts.activate(member_id, accounts.invite())
            with accounts.transaction() as db:
                db.execute('UPDATE accounts SET telegram_id=?,linked=1 WHERE id=?',
                           (1000 + member_id, member_id))
            with session_scope() as session:
                session.add(User(id=member_id, telegram_user_id=1000 + member_id))
                session.flush()
                session.add(Conversation(id=member_id, user_id=member_id))
                session.flush()
                session.add(Message(conversation_id=member_id, role='user', content=f'{name}-note'))
        for client, own, other in ((alice, 2, 3), (bob, 3, 2)):
            assert client.get(f'/conversations/{own}').status_code == 200
            assert client.get(f'/conversations/{other}').status_code == 404
        assert 'bob-note' not in alice.get('/conversations').text
        assert 'alice-note' not in bob.get('/conversations').text


def test_admin_benchmark_isolated_from_live_tasks_and_members(viewer):
    import io
    import os
    import time

    from pypdf import PdfReader
    from sqlalchemy import select

    from laplace.db import session_scope
    from laplace.evals import dashboard, models
    from laplace.models import Task
    from laplace.settings_store import SettingsStore

    store = SettingsStore.for_agent(os.environ['LAPLACE_AI_CONFIG_DIR'])
    store.save_llm(revision=store.snapshot()['revision'], provider='openai', model='gpt-4o',
                   api_key='private-benchmark-canary')
    with _client(viewer) as admin, _client(viewer) as member:
        _login(admin, 'admin')
        _signup(member, 'member')
        accounts = Accounts()
        assert accounts.activate(2, accounts.invite())
        page = admin.get('/evals')
        assert 'openai:gpt-4o-mini' in page.text and 'private-benchmark-canary' not in page.text
        token = _csrf(page)
        assert admin.post('/evals/start', data={
            'model': 'mock', 'csrf_token': 'bad',
        }).status_code == 403
        paid = {'model': 'openai:gpt-4o-mini', 'csrf_token': token}
        assert admin.post('/evals/start', data=paid).headers['location'].endswith('notice=confirm')
        assert admin.post('/evals/start', data={
            **paid, 'model': 'gemini:unavailable', 'confirm': 'yes',
        }).headers['location'].endswith('notice=model')
        provider, _ = models.prepare(paid['model'])
        assert provider.name == 'openai' and store.snapshot()['model'] == 'gpt-4o'
        form = {'model': 'mock', 'csrf_token': token}
        assert member.post('/evals/start', data=form).status_code == 403
        assert admin.post('/evals/start', data=form).headers['location'] == '/evals'
        assert admin.post('/evals/start', data=form).headers['location'].endswith('notice=busy')
        deadline = time.monotonic() + 60
        while (state := admin.get('/evals/status').json())['state'] == 'running':
            assert time.monotonic() < deadline, state
            time.sleep(.15)
        assert state['state'] == 'done' and state['completed'] == state['passed'] == 26, state
        path = '/evals/' + state['run_id']
        listing = admin.get('/evals')
        assert path in listing.text and '22 / 22' in listing.text
        assert dashboard.history()[1][0]['total'] == 22
        detail = admin.get(path)
        assert '[REDACTED]' not in listing.text
        assert 'lệnh nhắc việc' in detail.text
        trace = re.search(r'href="(/evals/[^"]+/tasks/[0-9]+)"', detail.text)[1]
        assert admin.get(trace).status_code == 200
        assert 'p03-morning-digest' in admin.get(path + '.csv').text
        pdf = PdfReader(io.BytesIO(admin.get(path + '.pdf').content))
        text = '\n'.join(page.extract_text() for page in pdf.pages)
        assert len(pdf.pages) > 1 and 'Báo cáo đánh giá' in text
        assert 'p04-mute-digest' in text and 'private-benchmark-canary' not in text
        for url in ('/evals/status', path, path + '.pdf', path + '.csv', trace):
            assert member.get(url).status_code == 403
        with session_scope() as session:
            assert session.scalar(select(Task.id)) is None


def test_token_comparison_export_is_private_and_not_a_model_score(viewer):
    import csv
    import io
    import time

    from pypdf import PdfReader

    from laplace.evals import dashboard

    with _client(viewer) as admin, _client(viewer) as member:
        _login(admin, 'admin')
        _signup(member, 'member')
        accounts = Accounts()
        assert accounts.activate(2, accounts.invite())
        form = {'csrf_token': _csrf(admin.get('/evals')), 'model': 'mock', 'mode': 'tokens'}
        assert admin.post('/evals/start', data={**form, 'mode': 'bad'}).status_code == 400
        paid = admin.post('/evals/start', data={**form, 'model': 'openai:gpt-4o'})
        assert paid.headers['location'].endswith('notice=confirm')
        assert admin.post('/evals/start', data=form).headers['location'] == '/evals'
        deadline = time.monotonic() + 120
        while (state := admin.get('/evals/status').json())['state'] == 'running':
            assert time.monotonic() < deadline, state
            time.sleep(.25)
        assert state['state'] == 'done' and state['completed'] == state['total'], state
        runs, scores = dashboard.history()
        assert not scores and all(row['tokens'] is None for row in runs[0]['rows'])
        path = '/evals/' + state['run_id']
        for url in (path, path + '.pdf', path + '.csv'):
            assert member.get(url).status_code == 403
        assert path in admin.get('/evals').text and admin.get(path).status_code == 200
        samples = list(csv.DictReader(io.StringIO(admin.get(path + '.csv').text)))
        assert len(samples) == state['total']
        assert all(not s['input_tokens'] and not s['output_tokens'] for s in samples)
        assert sum(s['case_id'] == 'n09-long-recall' for s in samples) == 9
        assert not any(s['case_id'].startswith('p0') for s in samples)
        pdf = PdfReader(io.BytesIO(admin.get(path + '.pdf').content))
        text = ' '.join(page.extract_text() for page in pdf.pages)
        assert all(row['label'] in text for row in runs[0]['rows'])
