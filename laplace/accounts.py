"""Dashboard identities and Telegram reservations shared by the viewer and the bot."""

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import bcrypt

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email TEXT UNIQUE COLLATE NOCASE, password_hash BLOB,
    active INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0,
    telegram_id INTEGER UNIQUE CHECK (telegram_id > 0), linked INTEGER NOT NULL DEFAULT 0,
    pairing TEXT UNIQUE, expires INTEGER NOT NULL DEFAULT 0,
    CHECK (linked = 0 OR telegram_id IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS invitations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, digest BLOB UNIQUE NOT NULL, expires INTEGER NOT NULL,
    redeemed_by INTEGER UNIQUE REFERENCES accounts(id)
);
"""
_INVITE_TTL = 7 * 86400
_DIRS = {'ai': 'AI_CONFIG', 'chatgpt': 'CHATGPT', 'personal': 'PERSONAL'}


@dataclass(frozen=True, slots=True)
class Account:
    id: int
    username: str
    email: str
    admin: bool
    active: bool
    telegram_id: int | None
    disabled: bool = False


_current: ContextVar[Account | None] = ContextVar('laplace_account', default=None)


def current_account() -> Account | None:
    return _current.get()


@contextmanager
def account_scope(account: Account) -> Iterator[None]:
    token = _current.set(account)
    try:
        yield
    finally:
        _current.reset(token)


def configured() -> bool:
    return bool(os.environ.get('LAPLACE_ACCOUNTS_DIR'))


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError('Account directory must be private (0700)')
    return path


def account_directory(kind: str, account: Account) -> str:
    if (not account.active or account.disabled or account.id < 1
            or account.admin != (account.id == 1) or kind not in _DIRS):
        raise PermissionError('Account not active')
    if account.admin:
        return os.environ[f'LAPLACE_{_DIRS[kind]}_DIR']
    root = _private(Path(os.environ['LAPLACE_ACCOUNTS_DIR']))
    return str(_private(_private(root / str(account.id)) / kind))


@lru_cache(maxsize=4)
def _initialize(root: Path) -> Path:
    path = _private(root) / 'accounts.sqlite'
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        path.chmod(0o600)
        db.executescript(_SCHEMA)
        # The bot has no dashboard credentials. Only the viewer can name the reserved row.
        db.execute("INSERT OR IGNORE INTO accounts(id,username,active) VALUES(1,'',1)")
        if name := os.environ.get('LAPLACE_DASHBOARD_USER'):
            db.execute('UPDATE accounts SET username=? WHERE id=1', (name,))
    return path


def _account(row: sqlite3.Row | None) -> Account | None:
    if row is None:
        return None
    return Account(row['id'], row['username'], row['email'] or '', row['id'] == 1,
                   bool(row['active'] and not row['disabled']),
                   row['telegram_id'] if row['linked'] else None, bool(row['disabled']))


class Accounts:
    def __init__(self):
        self.path = _initialize(Path(os.environ['LAPLACE_ACCOUNTS_DIR']))

    @contextmanager
    def transaction(self, *, read=False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN' if read else 'BEGIN IMMEDIATE')
            yield db

    def get(self, account_id: int) -> Account | None:
        with self.transaction(read=True) as db:
            row = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
            return _account(row)

    def by_telegram(self, telegram_id: int) -> Account | None:
        with self.transaction(read=True) as db:
            return _account(db.execute('''SELECT * FROM accounts WHERE telegram_id=?
                AND active=1 AND linked=1 AND disabled=0''', (telegram_id,)).fetchone())

    def linked_accounts(self) -> list[Account]:
        with self.transaction(read=True) as db:
            return [_account(row) for row in db.execute(
                'SELECT * FROM accounts WHERE active=1 AND linked=1 AND disabled=0')]

    def register(self, username: str, email: str, password: str) -> Account:
        username, email = username.strip(), email.strip().lower()
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{2,31}', username):
            raise ValueError('Tên đăng nhập từ 3–32 ký tự, dùng chữ không dấu, số, dấu . _ -')
        if (len(email) > 254 or not email.isascii() or not email.isprintable()
                or not re.fullmatch(r'[^\s@]{1,64}@[a-z0-9.-]+\.[a-z]{2,}', email)):
            raise ValueError('Địa chỉ email không hợp lệ.')
        if len(password) < 10 or len(password.encode()) > 72 or not password.strip():
            raise ValueError('Mật khẩu cần ít nhất 10 ký tự và tối đa 72 byte.')
        hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt())
        try:
            with self.transaction() as db:
                row = db.execute('''INSERT INTO accounts(username,email,password_hash)
                    VALUES(?,?,?) RETURNING *''', (username, email, hashed)).fetchone()
                return _account(row)
        except sqlite3.IntegrityError:
            raise ValueError('Tên đăng nhập hoặc email đã được sử dụng.') from None

    def authenticate(self, username: str, password: bytes, admin_hash: bytes) -> Account | None:
        with self.transaction(read=True) as db:
            row = db.execute('SELECT * FROM accounts WHERE username=?', (username,)).fetchone()
        # Unknown names take the same bcrypt path. A member can never use the admin hash.
        expected = admin_hash if not row or row['id'] == 1 else row['password_hash']
        if not 0 < len(password) <= 72 or not expected or not bcrypt.checkpw(password, expected):
            return None
        return _account(row) if row and not row['disabled'] else None

    def invite(self) -> str:
        code = secrets.token_urlsafe(18)
        now = int(time.time())
        with self.transaction() as db:
            db.execute('DELETE FROM invitations WHERE redeemed_by IS NULL AND expires<=?', (now,))
            db.execute('INSERT INTO invitations(digest,expires) VALUES(?,?)',
                       (hashlib.sha256(code.encode()).digest(), now + _INVITE_TTL))
        return code

    def activate(self, account_id: int, code: str) -> bool:
        digest = hashlib.sha256(code.strip().encode()).digest()
        with self.transaction() as db:
            changed = db.execute('''UPDATE invitations SET redeemed_by=? WHERE digest=?
                AND redeemed_by IS NULL AND expires>? AND EXISTS (
                    SELECT 1 FROM accounts WHERE id=? AND active=0 AND disabled=0 AND id>1
                )''', (account_id, digest, int(time.time()), account_id))
            if not changed.rowcount:
                return False
            db.execute('UPDATE accounts SET active=1 WHERE id=?', (account_id,))
            return True

    def manage(self, action: str, target: int) -> bool:
        with self.transaction() as db:
            if action == 'revoke':
                return bool(db.execute('DELETE FROM invitations WHERE id=? AND redeemed_by IS NULL',
                                       (target,)).rowcount)
            if action not in ('disable', 'enable'):
                raise ValueError
            return bool(db.execute('''UPDATE accounts SET disabled=?, pairing=NULL, expires=0
                WHERE id=? AND id>1''', (action == 'disable', target)).rowcount)

    def overview(self, page: int) -> dict:
        with self.transaction(read=True) as db:
            members = db.execute('''SELECT id,username,email,active,disabled,linked FROM accounts
                WHERE id>1 ORDER BY id DESC LIMIT 26 OFFSET ?''', ((page - 1) * 25,)).fetchall()
            invites = db.execute('''SELECT id,expires FROM invitations WHERE redeemed_by IS NULL
                AND expires>? ORDER BY id DESC''', (int(time.time()),)).fetchall()
        return {'members': members[:25], 'more': len(members) > 25,
                'page': page, 'invites': invites}
