"""Local calendar approvals and daily Telegram delivery."""

import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from laplace import repo
from laplace.accounts import current_account
from laplace.config import Settings
from laplace.db import session_scope
from laplace.linking import personal_store
from laplace.personal import calendar
from laplace.personal.detect import detect
from laplace.personal.document import document_text
from laplace.personal.store import Store, config, log
from laplace.personal.types import Detection, Event, Source
from laplace.services.chat import _agent_provider

_RESULT = {
    'created': 'Đã thêm vào lịch Laplace.',
    'duplicate': 'Lịch này đã có, không thêm lại.',
    'conflict': 'Trùng giờ với lịch khác, không thêm.',
    'rejected': 'Đã bỏ qua.',
    'pending': 'Đã gửi đề xuất chờ duyệt',
}
_STALE = 'Đề xuất không còn hiệu lực.'


def _extract(owner: int, item: Source) -> Detection:
    with session_scope() as session:
        pk = repo.get_or_create_user(session, owner, None).id
    provider = _agent_provider(Settings().for_agent(), owner, 'telegram', True, owner)
    return detect(item, provider, pk)


def _pack(event: Event) -> str:
    return json.dumps([event.title, event.start.isoformat(), event.end.isoformat(),
                       event.location, event.all_day], ensure_ascii=False)


def _unpack(data: str) -> Event:
    title, start, end, location, all_day = json.loads(data)
    return Event(title, datetime.fromisoformat(start), datetime.fromisoformat(end),
                 location, all_day)


def _details(event: Event) -> str:
    end = event.end - timedelta(days=1) if event.all_day else event.end
    fmt = '%d/%m/%Y' if event.all_day else '%H:%M %d/%m/%Y'
    slot = f'{event.start:{fmt}} – {end:{fmt}}' + (' (cả ngày)' if event.all_day else ' (VN)')
    return f'{event.title}\n{slot}' + (f'\nĐịa điểm: {event.location}' if event.location else '')


class Worker:
    def __init__(
        self, store: Store | None, send: Callable[[int, str, str], int], *,
        extractor: Callable[[int, Source], Detection] | None = None,
    ):
        self._store = store
        self.send = send
        self._extractor = extractor

    @property
    def store(self) -> Store:
        if self._store is not None:
            return self._store
        account = current_account()
        if not account or not account.telegram_id:
            raise PermissionError('Telegram not linked')
        return personal_store(account)

    def today(self, owner: int, now: datetime, *, scheduled=False) -> None:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day = start.date().isoformat()
        with self.store.transaction() as db:
            c = config(db)
            if not owner or c['owner'] != owner:
                raise ValueError
            if scheduled and (now.hour < 7 or not c['digest'] or c['sent'] == day):
                return
            events = calendar.list_events(db, start, start + timedelta(days=1))
            self.send(owner, calendar.format_day(events, start.date()), '')
            if scheduled:
                db.execute('UPDATE config SET sent=?', (day,))
            log(db, 'Đã gửi lịch buổi sáng' if scheduled else 'Đã gửi lịch theo yêu cầu')

    def decide(self, owner: int, message: int, code: str, accept: bool) -> str:
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM actions WHERE code=? AND status='pending'", (code,)
                             ).fetchone()
            if (not owner or owner != config(db)['owner'] or not row or row['preview'] != message
                    or row['expires'] <= time.time()):
                return _STALE
            event = _unpack(row['event'])
            if event.end.timestamp() <= time.time():
                return _STALE
            status = calendar.create_event(db, event) if accept else 'rejected'
            db.execute('DELETE FROM actions WHERE code=?', (code,))
            log(db, _RESULT[status])
            return _RESULT[status]

    def _propose(self, db: sqlite3.Connection, owner: int, found: Detection) -> None:
        if found.unclear:
            self.send(owner, 'Tài liệu có thể thiếu dữ liệu hoặc có thay đổi lịch. '
                      'Hãy đối chiếu bản gốc trước khi duyệt.', '')
            log(db, 'Cần kiểm tra tài liệu gốc')
        elif not found.candidates:
            self.send(owner, 'Không tìm thấy lịch sắp tới trong tài liệu.', '')
        for candidate in found.candidates:
            event = candidate.event
            data = _pack(event)
            key = hashlib.sha256(data.encode()).hexdigest()
            existing = db.execute('SELECT 1 FROM actions WHERE key=? AND expires>?',
                                  (key, time.time())).fetchone()
            if existing:
                self.send(owner, 'Lịch này đang chờ duyệt.', '')
                continue
            status = calendar.inspect_event(db, event)
            summary = _details(event)
            if status == 'free':
                status = 'pending'
                code = secrets.token_urlsafe(18)
                warning = '' if candidate.certain else 'Kiểm tra lại thời gian. '
                preview = self.send(owner, f'{summary}\n\n{warning}Thêm vào lịch Laplace? '
                                    'Đề xuất hết hạn sau 15 phút.', code)
                db.execute('INSERT OR REPLACE INTO actions VALUES (?,?,?,?,?,?)',
                           (key, code, preview, int(time.time()) + 900, data, status))
            else:
                self.send(owner, f'{_RESULT[status]}\n{summary}', '')
            log(db, _RESULT[status])

    def document(self, owner: int, path: Path) -> bool:
        store = self.store
        with store.transaction(read=True) as db:
            c = config(db)
            if owner != c['owner'] or not owner:
                return False
        text, partial = document_text(path)
        if not text.strip():
            self.send(owner, 'Không đọc được tệp. Gửi TXT, PDF, DOCX hoặc ICS tối đa 5 MB.', '')
            return True
        source = Source('', text, int(time.time()), partial)
        found = (self._extractor or _extract)(owner, source)
        with store.transaction() as db:
            if config(db)['revision'] != c['revision']:
                return False
            self._propose(db, owner, found)
            return True

    def tick(self, now: datetime) -> None:
        stamp = int(now.timestamp())
        with self.store.transaction() as db:
            c = config(db)
            account = current_account()
            if not c['owner'] or (account and account.telegram_id != c['owner']):
                return
            db.execute('DELETE FROM actions WHERE expires <= ?', (stamp,))
        if c['digest'] and now.hour >= 7 and c['sent'] != now.date().isoformat():
            self.today(c['owner'], now, scheduled=True)
