"""Authenticated self-service activation and administrator-only access controls."""

import secrets
from collections.abc import Callable
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from laplace.accounts import Accounts
from laplace.personal.types import TZ
from laplace.viewer.settings_routes import _HEADERS, _form


async def _checked(request: Request, fields: set[str], *, admin=False) -> dict[str, str]:
    if admin and not request.state.account.admin:
        raise HTTPException(status_code=403)
    try:
        data = await _form(request, fields | {'csrf_token'})
    except ValueError:
        raise HTTPException(status_code=400) from None
    if not secrets.compare_digest(data.pop('csrf_token').encode(),
                                  request.state.logout_csrf.encode()):
        raise HTTPException(status_code=403)
    return data


def register_members(app: FastAPI, templates: Jinja2Templates, accounts: Accounts,
                     invalidate: Callable[[int], None]) -> None:
    def activation(request, *, invalid=False):
        if request.state.account.active:
            return RedirectResponse('/account', 303, headers=_HEADERS)
        return templates.TemplateResponse(request, 'account.html', {'invalid': invalid},
                                          status_code=400 if invalid else 200, headers=_HEADERS)

    @app.get('/activate')
    async def pending(request: Request):
        return activation(request)

    @app.post('/activate')
    async def redeem(request: Request):
        data = await _checked(request, {'code'})
        if not await run_in_threadpool(accounts.activate, request.state.account.id, data['code']):
            return activation(request, invalid=True)
        return RedirectResponse('/account', 303, headers=_HEADERS)

    def profile(request: Request, page=1, code=''):
        data = accounts.overview(page) if request.state.account.admin else {}
        return templates.TemplateResponse(request, 'account.html', {
            **data, 'code': code,
            'expires_at': lambda stamp: datetime.fromtimestamp(stamp, TZ).strftime('%H:%M · %d/%m'),
        }, headers=_HEADERS)

    @app.get('/account')
    def account(request: Request, page: int = Query(1, ge=1, le=1_000_000)):
        return profile(request, page)

    @app.post('/account/invite')
    async def issue(request: Request):
        await _checked(request, set(), admin=True)
        code = await run_in_threadpool(accounts.invite)
        return await run_in_threadpool(profile, request, 1, code)

    @app.post('/account/manage')
    async def manage(request: Request):
        data = await _checked(request, {'action', 'target'}, admin=True)
        if not data['target'].isascii() or not data['target'].isdigit() or len(data['target']) > 18:
            raise HTTPException(status_code=400)
        target = int(data['target'])
        action = data['action']
        if action not in ('revoke', 'disable', 'enable'):
            raise HTTPException(status_code=400)
        if not await run_in_threadpool(accounts.manage, action, target):
            raise HTTPException(status_code=409, detail='Tải lại danh sách và thử lại.')
        if action == 'disable':
            invalidate(target)
        return RedirectResponse('/account', 303, headers=_HEADERS)
