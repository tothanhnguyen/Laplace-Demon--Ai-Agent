"""One-use dashboard challenges and private Telegram ownership of an agenda."""

import hashlib
import secrets
import sqlite3
import time
from functools import lru_cache

from laplace.accounts import Account, Accounts, account_directory, current_account
from laplace.personal.store import Store, config, log

# Store holds only a path; transactions always open their own connection. Avoid
# taking a schema write lock on every dashboard read and every scheduler tick.
_store = lru_cache(maxsize=128)(Store)


def personal_store(account: Account) -> Store:
    return _store(account_directory('personal', account))


def still_linked(owner: int) -> bool:
    """Recheck after deferred work, without trusting the dispatch-time snapshot."""
    account = current_account()
    return bool(
        account and account.telegram_id == owner and Accounts().by_telegram(owner) == account
    )


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _attach(db: sqlite3.Connection, store: Store) -> None:
    # The account and its Store must commit or roll back together. Store operations
    # use config, actions, agenda and journal, all unique to the attached database.
    db.execute('ATTACH DATABASE ? AS personal', (str(store.path),))


def change(account: Account, action: str, revision: str, digest: str = '') -> str:
    """Apply a dashboard form against the current account AND agenda revision."""
    store = personal_store(account)
    with Accounts().transaction() as db:
        row = db.execute('SELECT linked, telegram_id FROM accounts '
                         'WHERE id=? AND active=1 AND disabled=0',
                         (account.id,)).fetchone()
        if not row:
            raise ValueError
        _attach(db, store)
        c = config(db)
        if str(c['revision']) != revision:
            raise ValueError
        if action == 'reset':
            # Keep the reservation: old chat history must never move to another login.
            db.execute('UPDATE accounts SET linked=0, pairing=NULL, expires=0 WHERE id=?',
                       (account.id,))
            store.reset(db)
        elif action == 'policy' and row['linked'] and c['owner'] == row['telegram_id']:
            store.policy(db, digest)
        elif action == 'pair' and not row['linked'] and not c['owner']:
            code = secrets.token_urlsafe(24)
            db.execute('UPDATE accounts SET pairing=?, expires=? WHERE id=?',
                       (_hash(code), int(time.time()) + 600, account.id))
            db.execute("UPDATE personal.config SET pairing='', expires=0, revision=revision+1")
            return code
        else:
            raise ValueError
    return ''


def pair(owner: int, code: str) -> bool:
    """Only the verified Telegram sender can supply owner; never read it from a form."""
    if owner <= 0 or not code:
        return False
    accounts = Accounts()
    challenge = _hash(code)
    with accounts.transaction(read=True) as db:
        row = db.execute('SELECT id FROM accounts WHERE pairing=? AND expires>? AND linked=0 '
                         'AND active=1 AND disabled=0', (challenge, time.time())).fetchone()
    if not row:
        return False
    account = accounts.get(row['id'])
    if not account or not account.active or account.disabled:
        return False
    store = personal_store(account)
    with accounts.transaction() as db:
        _attach(db, store)
        if config(db)['owner']:
            return False
        # Repeat every check after opening the Store: a reset, new code, another
        # sender or an admin disabling the account may have won in the meantime.
        bound = db.execute('''
            UPDATE accounts SET telegram_id=?, linked=1, pairing=NULL, expires=0
             WHERE id=? AND active=1 AND disabled=0 AND linked=0 AND pairing=? AND expires>?
               AND (telegram_id IS NULL OR telegram_id=?)
               AND NOT EXISTS (SELECT 1 FROM accounts WHERE telegram_id=? AND id<>?)
        ''', (owner, account.id, challenge, time.time(), owner, owner, account.id))
        if not bound.rowcount:
            return False
        db.execute("UPDATE personal.config SET owner=?, pairing='', expires=0, "
                   "revision=revision+1", (owner,))
        log(db, 'Đã ghép Telegram riêng')
    return True
