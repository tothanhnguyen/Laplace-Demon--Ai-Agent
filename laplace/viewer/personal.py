"""The personal assistant is only available behind dashboard session authentication."""

import os
import secrets
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from laplace import linking
from laplace.accounts import configured
from laplace.personal.store import Store, config
from laplace.personal.types import TZ
from laplace.viewer.settings_routes import _HEADERS, _form

_FIELDS = {'pair': set(), 'reset': set(), 'policy': {'digest'}}
_MESSAGES = {
    'invalid': 'Chưa lưu. Tải lại trang và kiểm tra kết nối Telegram.',
    'saved': 'Đã lưu thay đổi.',
}


def _redirect(code=''):
    path = '/personal' + (f'?notice={code}' if code in _MESSAGES else '')
    return RedirectResponse(path, 303, headers=_HEADERS)


def _clock(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime('%H:%M · %d/%m/%Y')


def register(app: FastAPI, templates: Jinja2Templates) -> None:
    directory = os.environ.get('LAPLACE_PERSONAL_DIR')
    members = configured()
    if not (members or directory) or os.environ.get('LAPLACE_DASHBOARD_AUTH') != '1':
        return
    legacy = None if members else Store(directory)
    templates.env.globals['personal_enabled'] = True

    def page(request: Request, pairing=''):
        account = request.state.account if members else None
        store = legacy if legacy is not None else linking.personal_store(account)
        with store.transaction(read=True) as db:
            c = config(db)
            mismatch = members and c['owner'] != (account.telegram_id or 0)
            history = []
            if not members or (account.telegram_id and not mismatch):
                history = db.execute(
                    'SELECT * FROM journal ORDER BY rowid DESC LIMIT 12'
                ).fetchall()
        return templates.TemplateResponse(request, 'personal.html', {
            'c': c, 'clock': _clock, 'history': history, 'pairing': pairing,
            'members': members, 'mismatch': mismatch,
            'notice': _MESSAGES.get(request.query_params.get('notice')),
        }, headers=_HEADERS)

    @app.get('/personal')
    def dashboard(request: Request):
        return page(request)

    def change(action, request, fields):
        try:
            if members:
                code = linking.change(request.state.account, action, fields['revision'],
                                      fields.get('digest', ''))
                return page(request, code) if code else _redirect('saved')
            store = legacy
            with store.transaction() as db:
                c = config(db)
                if str(c['revision']) != fields['revision']:
                    raise ValueError
                if action == 'pair':
                    pairing = store.issue(db)
                elif action == 'policy':
                    store.policy(db, fields['digest'])
                elif action == 'reset':
                    store.reset(db)
            return page(request, pairing) if action == 'pair' else _redirect('saved')
        except ValueError:
            return _redirect('invalid')

    @app.post('/personal/{action}')
    async def submit(request: Request, action: str):
        try:
            fields = await _form(request, _FIELDS[action] | {'csrf_token', 'revision'})
            if not secrets.compare_digest(fields['csrf_token'].encode(),
                                          request.state.logout_csrf.encode()):
                raise ValueError
        except (KeyError, ValueError):
            return PlainTextResponse('Yêu cầu không hợp lệ.', 403, headers=_HEADERS)
        return await run_in_threadpool(change, action, request, fields)
