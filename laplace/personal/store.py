"""Single-owner state shared by the authenticated viewer and the bot, not the trace DB."""

import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER DEFAULT 0,
    owner INTEGER DEFAULT 0, pairing TEXT DEFAULT '', expires INTEGER DEFAULT 0,
    digest INTEGER DEFAULT 0, sent TEXT DEFAULT ''
);
INSERT OR IGNORE INTO config(id) VALUES(1);
CREATE TABLE IF NOT EXISTS agenda (
    title TEXT NOT NULL, begins INTEGER NOT NULL, ends INTEGER NOT NULL CHECK(ends > begins),
    location TEXT NOT NULL, all_day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    key TEXT PRIMARY KEY, code TEXT UNIQUE, preview INTEGER, expires INTEGER,
    event TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS journal (stamp INTEGER, note TEXT);
"""


def config(db: sqlite3.Connection) -> sqlite3.Row:
    return db.execute('SELECT * FROM config').fetchone()


def log(db: sqlite3.Connection, note: str) -> None:
    # Only fixed outcome descriptions; never include provider errors or message contents.
    db.execute('INSERT INTO journal VALUES (?, ?)', (int(time.time()), note))
    db.execute('DELETE FROM journal WHERE rowid <= (SELECT max(rowid)-50 FROM journal)')


class Store:
    def __init__(self, directory: str):
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise PermissionError('Private agenda requires an owner-only directory')
        self.path = root / 'assistant.sqlite'
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            self.path.chmod(0o600)
            db.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA)
            # Old approvals and remote subscriptions cannot authorize local changes.
            if 'watch' in {row[1] for row in db.execute('PRAGMA table_info(config)')}:
                db.execute('DROP TABLE IF EXISTS mail')
                db.execute('DELETE FROM actions')
                db.execute('''UPDATE config SET digest=0, sent='', pairing='', expires=0,
                              revision=revision+1''')
                for column in ('watch', 'trusted', 'since', 'cursor', 'started',
                               'last_scan', 'checked'):
                    db.execute(f'ALTER TABLE config DROP COLUMN {column}')
            db.commit()

    @contextmanager
    def transaction(self, *, read=False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN' if read else 'BEGIN IMMEDIATE')
            yield db

    def issue(self, db: sqlite3.Connection) -> str:
        if config(db)['owner']:
            raise ValueError
        code = secrets.token_urlsafe(16)
        db.execute('UPDATE config SET pairing=?, expires=?', (code, int(time.time()) + 600))
        return code

    def pair(self, owner: int, code: str) -> bool:
        with self.transaction() as db:
            c = config(db)
            if (owner <= 0 or c['owner'] or not code or c['expires'] <= time.time()
                    or not secrets.compare_digest(c['pairing'].encode(), code.encode())):
                return False
            db.execute("UPDATE config SET owner=?, pairing='', revision=revision+1", (owner,))
            log(db, 'Đã ghép Telegram riêng')
            return True

    def policy(self, db: sqlite3.Connection, digest: str) -> None:
        if not config(db)['owner'] or digest not in ('on', 'off'):
            raise ValueError
        db.execute('UPDATE config SET digest=?, revision=revision+1', (digest == 'on',))
        log(db, 'Đã bật bản tin sáng' if digest == 'on' else 'Đã tắt bản tin sáng')

    def reset(self, db: sqlite3.Connection) -> None:
        revision = config(db)['revision'] + 1
        for table in ('config', 'journal', 'agenda', 'actions'):
            db.execute(f'DELETE FROM {table}')
        db.execute('INSERT INTO config(id, revision) VALUES (1, ?)', (revision,))
