"""Card storage (SQLite): create, answer, cancel, expire, supersede.

Guarantees
- An answer is bound to the exact card it was given for: question, options, creator, reply target and action are hashed
  together; the hash is stored with the card and with the answer. If the hash the phone saw differs from the current one,
  the answer is refused.
- Once only: one answer per card, and an action runs at most once per answer (UNIQUE row claimed before running).
- "send" cards: after YES you have `send_grace` seconds to cancel; only then the answer becomes final.
- Cards expire at their due time. Re-asking the same topic closes the older open card.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DATA = Path(os.environ.get('REVIEW_DECK_DATA', 'data')).resolve()
SEND_GRACE = 60          # seconds a "send" YES can still be cancelled
ACTION_TYPES: set[str] = set()   # filled from config (hooks.actions)
KINDS = ('yesno', 'one', 'many')

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE, kind TEXT NOT NULL, question TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
  lines_json TEXT NOT NULL DEFAULT '[]', options_json TEXT NOT NULL DEFAULT '[]', send INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL, reply_json TEXT NOT NULL, action_json TEXT NOT NULL DEFAULT 'null', topic TEXT NOT NULL DEFAULT '',
  hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', due_at REAL NOT NULL, created_at REAL NOT NULL, closed_at REAL,
  told INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS answers (
  id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL UNIQUE REFERENCES cards(id), hash TEXT NOT NULL,
  pick_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', by TEXT NOT NULL, at REAL NOT NULL,
  state TEXT NOT NULL, final_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cancelled (
  id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL, hash TEXT NOT NULL, pick_json TEXT NOT NULL, by TEXT NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
  answer_id INTEGER PRIMARY KEY REFERENCES answers(id), card_id TEXT NOT NULL, started_at REAL NOT NULL, result TEXT
);
CREATE TABLE IF NOT EXISTS deliveries (
  key TEXT PRIMARY KEY, at REAL NOT NULL, result TEXT
);
"""


class Refused(Exception):
    """An answer or cancel was refused (the message is shown on the phone)."""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DATA / 'review_deck.db'
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA foreign_keys=ON')
    con.executescript(SCHEMA)
    return con


def card_hash(c: dict[str, Any]) -> str:
    """Hash of everything an answer depends on. Any change means a different card."""
    body = {k: c.get(k) for k in ('kind', 'question', 'detail', 'lines', 'options', 'send', 'created_by', 'reply_to', 'action')}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def validate(c: dict[str, Any]) -> dict[str, Any]:
    """Validate a card request and normalise it (ValueError if malformed)."""
    kind = c.get('kind')
    if kind not in KINDS:
        raise ValueError(f'kind must be one of {KINDS}')
    q = str(c.get('question') or '').strip()
    if not q or len(q) > 300:
        raise ValueError('question must be 1-300 characters')
    options = [str(o).strip() for o in (c.get('options') or [])]
    if kind == 'yesno':
        options = []
    elif not (2 <= len(options) <= 12) or any(not o or len(o) > 120 for o in options):
        raise ValueError('options: 2-12 items, each 1-120 characters')
    lines = [[str(k)[:20], str(v)[:200]] for k, v in (c.get('lines') or [])][:8]
    reply_to = c.get('reply_to')
    if reply_to is None:
        reply_to = {}
    if not isinstance(reply_to, dict) or len(json.dumps(reply_to)) > 2000:
        raise ValueError('reply_to must be a JSON object (max 2000 chars); it is fixed when the card is created')
    by = str(c.get('created_by') or '').strip()
    if not by or len(by) > 40:
        raise ValueError('created_by must be 1-40 characters')
    send = bool(c.get('send'))
    if send and kind != 'yesno':
        raise ValueError('send is only for yesno cards')
    due_h = float(c.get('due_hours') or 24)
    if not (0.05 <= due_h <= 24 * 14):
        raise ValueError('due_hours must be 0.05-336')
    action = c.get('action')
    if action is not None and not (isinstance(action, dict) and action.get('type') in ACTION_TYPES
                                   and len(json.dumps(action)) <= 2000):
        raise ValueError(f'action.type must be one of the configured actions {sorted(ACTION_TYPES)}')
    return {'kind': kind, 'question': q, 'detail': str(c.get('detail') or '').strip()[:600], 'lines': lines, 'options': options,
            'send': send, 'created_by': by, 'reply_to': reply_to,
            'action': action, 'topic': str(c.get('topic') or '').strip()[:120], 'due_hours': due_h}


def create(con: sqlite3.Connection, req: dict[str, Any], now: float | None = None) -> str:
    """Create a card. An open card with the same creator and topic is closed (re-ask). Returns the card id."""
    c = validate(req)
    now = now or time.time()
    h = card_hash(c)
    con.execute('BEGIN IMMEDIATE')
    try:
        if c['topic']:
            same = con.execute("SELECT id, hash FROM cards WHERE created_by = ? AND topic = ? AND status = 'open'",
                               (c['created_by'], c['topic'])).fetchall()
            if any(r['hash'] == h for r in same):          # identical re-submit: keep the existing card
                con.execute('COMMIT')
                return next(r['id'] for r in same if r['hash'] == h)
            for r in same:
                con.execute("UPDATE cards SET status = 'closed', closed_at = ? WHERE id = ? AND status = 'open'", (now, r['id']))
        seq = (con.execute('SELECT COALESCE(MAX(seq), 0) + 1 FROM cards').fetchone()[0])
        cid = f'K-{seq:04d}'
        con.execute("""INSERT INTO cards (id, seq, kind, question, detail, lines_json, options_json, send, created_by, reply_json,
                       action_json, topic, hash, due_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid, seq, c['kind'], c['question'], c['detail'], json.dumps(c['lines'], ensure_ascii=False),
                     json.dumps(c['options'], ensure_ascii=False), int(c['send']), c['created_by'], json.dumps(c['reply_to'], ensure_ascii=False),
                     json.dumps(c['action'], ensure_ascii=False), c['topic'], h, now + c['due_hours'] * 3600, now))
        con.execute('COMMIT')
        return cid
    except Exception:
        con.execute('ROLLBACK')
        raise


def row_to_card(r: sqlite3.Row) -> dict[str, Any]:
    return {'id': r['id'], 'kind': r['kind'], 'question': r['question'], 'detail': r['detail'], 'lines': json.loads(r['lines_json']),
            'options': json.loads(r['options_json']), 'send': bool(r['send']), 'created_by': r['created_by'],
            'reply_to': json.loads(r['reply_json']), 'action': json.loads(r['action_json']), 'topic': r['topic'], 'hash': r['hash'],
            'status': r['status'], 'due_at': r['due_at'], 'created_at': r['created_at']}


def get(con, cid: str) -> dict[str, Any] | None:
    r = con.execute('SELECT * FROM cards WHERE id = ?', (cid,)).fetchone()
    return row_to_card(r) if r else None


def open_cards(con, now: float | None = None) -> list[dict[str, Any]]:
    """Cards to show: open (not yet due) cards, and "send" answers still inside the cancel window."""
    now = now or time.time()
    out = []
    for r in con.execute("SELECT * FROM cards WHERE status = 'open' AND due_at > ? ORDER BY seq", (now,)):
        c = row_to_card(r)
        a = con.execute('SELECT * FROM answers WHERE card_id = ?', (c['id'],)).fetchone()
        if a is None:
            out.append(c)
        elif a['state'] == 'pending':
            c['pending'] = {'answer_id': a['id'], 'left': max(0, int(a['final_at'] - now)), 'pick': json.loads(a['pick_json'])}
            out.append(c)
    return out


def _check_pick(c: dict[str, Any], pick: Any) -> list:
    if c['kind'] == 'yesno':
        if pick not in (['yes'], ['no']):
            raise Refused('Choose yes or no')
        return pick
    if not isinstance(pick, list) or not pick or any(not isinstance(n, int) or isinstance(n, bool) for n in pick):
        raise Refused('Choose an option')
    n_opt = len(c['options'])
    if len(set(pick)) != len(pick) or any(not 1 <= n <= n_opt for n in pick):
        raise Refused('No such option')
    if c['kind'] == 'one' and len(pick) != 1:
        raise Refused('Choose exactly one')
    return sorted(pick)


def answer(con, cid: str, seen_hash: str, pick: Any, note: str, by: str, now: float | None = None) -> dict[str, Any]:
    """Accept an answer, only if the card the phone saw (seen_hash) is the current card, and only once."""
    now = now or time.time()
    con.execute('BEGIN IMMEDIATE')
    try:
        r = con.execute('SELECT * FROM cards WHERE id = ?', (cid,)).fetchone()
        if r is None:
            raise Refused('No such card')
        c = row_to_card(r)
        if c['status'] != 'open':
            raise Refused('This card is closed (re-asked or expired)')
        if c['due_at'] <= now:
            raise Refused('This card has expired')
        if seen_hash != c['hash']:
            raise Refused('The card has changed. Reload and look again')
        if con.execute('SELECT 1 FROM answers WHERE card_id = ?', (cid,)).fetchone():
            raise Refused('Already answered')
        p = _check_pick(c, pick)
        sending = c['send'] and p == ['yes']
        state = 'pending' if sending else 'final'
        final_at = now + SEND_GRACE if sending else now
        cur = con.execute('INSERT INTO answers (card_id, hash, pick_json, note, by, at, state, final_at) VALUES (?,?,?,?,?,?,?,?)',
                          (cid, c['hash'], json.dumps(p), str(note or '')[:500], by, now, state, final_at))
        if not sending:
            con.execute("UPDATE cards SET status = 'answered', closed_at = ? WHERE id = ?", (now, cid))
        con.execute('COMMIT')
        return {'answer_id': cur.lastrowid, 'state': state, 'left': SEND_GRACE if sending else 0}
    except Exception:
        con.execute('ROLLBACK')
        raise


def cancel(con, cid: str, by: str, now: float | None = None) -> None:
    """Cancel a "send" YES inside the grace window. The card goes back to open."""
    now = now or time.time()
    con.execute('BEGIN IMMEDIATE')
    try:
        a = con.execute('SELECT * FROM answers WHERE card_id = ?', (cid,)).fetchone()
        if a is None or a['state'] != 'pending' or a['final_at'] <= now:
            raise Refused('Nothing to cancel, or the cancel window has passed')
        con.execute('INSERT INTO cancelled (card_id, hash, pick_json, by, at) VALUES (?,?,?,?,?)', (cid, a['hash'], a['pick_json'], by, now))
        con.execute('DELETE FROM answers WHERE id = ?', (a['id'],))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise


def finalize_due(con, now: float | None = None) -> list[str]:
    """Make "send" answers final once their cancel window has passed."""
    now = now or time.time()
    con.execute('BEGIN IMMEDIATE')
    try:
        rows = con.execute("SELECT id, card_id FROM answers WHERE state = 'pending' AND final_at <= ?", (now,)).fetchall()
        for r in rows:
            con.execute("UPDATE answers SET state = 'final' WHERE id = ?", (r['id'],))
            con.execute("UPDATE cards SET status = 'answered', closed_at = ? WHERE id = ?", (now, r['card_id']))
        con.execute('COMMIT')
        return [r['card_id'] for r in rows]
    except Exception:
        con.execute('ROLLBACK')
        raise


def expire_due(con, now: float | None = None) -> list[str]:
    """Mark unanswered cards past their due time as expired."""
    now = now or time.time()
    con.execute('BEGIN IMMEDIATE')
    try:
        rows = con.execute("""SELECT id FROM cards WHERE status = 'open' AND due_at <= ?
                              AND id NOT IN (SELECT card_id FROM answers)""", (now,)).fetchall()
        for r in rows:
            con.execute("UPDATE cards SET status = 'expired', closed_at = ? WHERE id = ?", (now, r['id']))
        con.execute('COMMIT')
        return [r['id'] for r in rows]
    except Exception:
        con.execute('ROLLBACK')
        raise


def claim_action(con, answer_id: int, card_id: str, now: float | None = None) -> bool:
    """Claim the right to run an answer's action (once per answer). True only for the first caller."""
    try:
        con.execute('INSERT INTO actions (answer_id, card_id, started_at) VALUES (?,?,?)', (answer_id, card_id, now or time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def finish_action(con, answer_id: int, result: str) -> None:
    con.execute('UPDATE actions SET result = ? WHERE answer_id = ?', (result[:500], answer_id))


def claim_delivery(con, key: str, now: float | None = None) -> bool:
    try:
        con.execute('INSERT INTO deliveries (key, at) VALUES (?,?)', (key, now or time.time()))
        return True
    except sqlite3.IntegrityError:
        return False
