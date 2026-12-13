"""Card storage (SQLite): create, answer, cancel, expire, supersede.

Guarantees
- An answer is bound to the exact card it was given for: question, options, creator, reply target and action are hashed
  together; the hash is stored with the card and with the answer. If the hash the phone saw differs from the current one,
  the answer is refused.
- Once only: one answer per card, and an action runs at most once per answer (UNIQUE row claimed before running).
- "send" cards: after YES you have `send_grace` seconds to cancel; only then the answer becomes final.
  A YES that runs an action has `action_grace` seconds instead. The server's clock decides, not the phone.
- Cards expire at their due time. Re-asking the same topic closes the older open card (and drops its pending YES).
- Every answer and expiry is queued in the database first, then delivered (at least once; use the "event" key to de-duplicate).
  A failing deliver hook is retried, up to DELIVER_TRIES times.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

DATA = Path(os.environ.get('REVIEW_DECK_DATA', 'data')).resolve()
SEND_GRACE = 60          # seconds a "send" YES can still be cancelled
ACTION_HOOKS: dict[str, str] = {}   # action type -> digest of its configured command (filled from config)
KINDS = ('yesno', 'one', 'many')
DELIVER_TRIES = 5
ACTION_GRACE = 30       # a YES that runs an action can be undone this long (cards that only send keep SEND_GRACE)
UNDO_REANSWER = 600     # after an undo, the card stays open at least this long so it can be answered again
IMAGE_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}
MAX_IMAGES = 12
MAX_IMAGE_BYTES = 8 * 1024 * 1024
VIEWS = ('', 'desktop', 'phone')
SIDES = ('', 'before', 'after')
_IMAGE_NAME = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}){0,3}$')

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE, kind TEXT NOT NULL, question TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '', lines_json TEXT NOT NULL DEFAULT '[]', options_json TEXT NOT NULL DEFAULT '[]',
  send INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL, reply_json TEXT NOT NULL, action_json TEXT NOT NULL DEFAULT 'null',
  topic TEXT NOT NULL DEFAULT '', hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', due_at REAL NOT NULL,
  created_at REAL NOT NULL, closed_at REAL, images_json TEXT NOT NULL DEFAULT '[]'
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
CREATE TABLE IF NOT EXISTS requests (
  req_id TEXT PRIMARY KEY, card_id TEXT NOT NULL REFERENCES cards(id), at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, payload_json TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued', at REAL NOT NULL, result TEXT, tries INTEGER NOT NULL DEFAULT 0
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
    cols = {r['name'] for r in con.execute('PRAGMA table_info(cards)')}
    if 'images_json' not in cols:                       # databases made before cards had images
        try:
            con.execute("ALTER TABLE cards ADD COLUMN images_json TEXT NOT NULL DEFAULT '[]'")
        except sqlite3.OperationalError as e:           # another process added it first
            if 'duplicate column' not in str(e):
                raise
    return con


class _tx:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK. `now` is taken after the write lock is held."""
    def __init__(self, con, now: float | None):
        self.con, self.given = con, now

    def __enter__(self) -> float:
        self.con.execute('BEGIN IMMEDIATE')
        return self.given if self.given is not None else time.time()

    def __exit__(self, et, ev, tb):
        self.con.execute('ROLLBACK' if et else 'COMMIT')
        return False


def command_digest(cmd: list[str]) -> str:
    return hashlib.sha256(json.dumps(cmd, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def card_hash(c: dict[str, Any]) -> str:
    """Hash of everything an answer depends on. Any change means a different card."""
    body = {k: c.get(k) for k in ('kind', 'question', 'detail', 'lines', 'options', 'send', 'created_by', 'reply_to', 'action')}
    if c.get('images'):                                 # cards without images keep the hash they always had
        body['images'] = c['images']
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
    try:
        due_h = float(c.get('due_hours') or 24)
    except (OverflowError, TypeError, ValueError):
        raise ValueError('due_hours must be a number') from None
    if not (0.05 <= due_h <= 24 * 14):
        raise ValueError('due_hours must be 0.05-336')
    action = c.get('action')
    if action is not None:
        if not (isinstance(action, dict) and action.get('type') in ACTION_HOOKS and len(json.dumps(action)) <= 2000):
            raise ValueError(f'action.type must be one of the configured actions {sorted(ACTION_HOOKS)}')
        if kind != 'yesno':
            raise ValueError('action is only for yesno cards')
        # the command that will run is part of the card: if the config changes, the old YES does not run the new command
        action = {**action, 'hook': ACTION_HOOKS[action['type']]}
        send = True                                     # a YES that runs something always gets the undo window
    images = _check_images(c.get('images'))
    out = {'kind': kind, 'question': q, 'detail': str(c.get('detail') or '').strip()[:600], 'lines': lines, 'options': options,
           'send': send, 'created_by': by, 'reply_to': reply_to,
           'action': action, 'topic': str(c.get('topic') or '').strip()[:120], 'due_hours': due_h, 'images': images}
    if not utf8_ok(json.dumps(out, ensure_ascii=False)):
        raise ValueError('text must be valid Unicode (no lone surrogates)')
    return out


def image_dir() -> Path:
    return (DATA / 'images').resolve()


def _image_file(name: str) -> Path:
    """The file for an image name, only inside <data>/images (ValueError otherwise)."""
    if not isinstance(name, str) or not _IMAGE_NAME.match(name) or '..' in name.split('/'):
        raise ValueError('images: file must be a relative path under the images folder (letters, digits, . _ - /)')
    if Path(name).suffix.lower() not in IMAGE_TYPES:
        raise ValueError(f'images: file must be one of {sorted(IMAGE_TYPES)}')
    root = image_dir()
    if root != DATA.resolve() / 'images':                # the images folder itself must not be a link to somewhere else
        raise ValueError('images: the images folder must be a real folder inside the data folder')
    p = (root / name).resolve()
    if not p.is_relative_to(root):
        raise ValueError('images: file must be inside the images folder')
    return p


def _sniff(data: bytes) -> str | None:
    """The image type from the file's first bytes (not from its name)."""
    if data[:8] == b'\x89PNG\r\n\x1a\n' and data[12:16] == b'IHDR' and data[-8:-4] == b'IEND':
        return 'image/png'
    if data[:3] == b'\xff\xd8\xff' and data[-2:] == b'\xff\xd9':
        return 'image/jpeg'
    if (data[:4] == b'RIFF' and data[8:12] == b'WEBP' and data[12:16] in (b'VP8 ', b'VP8L', b'VP8X') and len(data) >= 30
            and int.from_bytes(data[4:8], 'little') + 8 == len(data)):      # the RIFF size covers the whole file
        return 'image/webp'
    return None


def _read_image(p: Path) -> tuple[bytes, str]:
    """Read at most the size limit (+1 byte to notice a bigger file) and check the contents are an image of the named type."""
    with open(p, 'rb') as f:
        data = f.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f'images: {p.name} is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
    kind = _sniff(data)
    if kind is None or kind != IMAGE_TYPES.get(p.suffix.lower()):
        raise ValueError(f'images: {p.name} is not a PNG, JPEG or WebP file matching its name')
    return data, kind


_SEEN: dict[str, tuple[int, int, str]] = {}   # file -> (mtime_ns, size, sha): avoid re-hashing unchanged files every refresh


def image_current(im: dict[str, Any], fresh: bool = False) -> bool:
    """Is the file still exactly what was hashed into the card? fresh=True always re-reads (used before accepting an answer)."""
    try:
        p = _image_file(im['file'])
        st = p.stat()
        key = str(p)
        got = _SEEN.get(key)
        if got and not fresh and got[:2] == (st.st_mtime_ns, st.st_size):
            return got[2] == im['sha']
        data, _ = _read_image(p)
        sha = hashlib.sha256(data).hexdigest()
        _SEEN[key] = (st.st_mtime_ns, st.st_size, sha)
        return sha == im['sha']
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _check_images(raw: Any) -> list[dict[str, str]]:
    """Screenshots for the card: files under <data>/images. Their contents are hashed into the card."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_IMAGES:
        raise ValueError(f'images must be a list of at most {MAX_IMAGES} items')
    out = []
    for im in raw:
        if not isinstance(im, dict):
            raise ValueError('images: each item must be an object with "file"')
        p = _image_file(im.get('file'))
        if not p.is_file():
            raise ValueError(f'images: no such file {im.get("file")}')
        view, side = str(im.get('view') or ''), str(im.get('side') or '')
        if view not in VIEWS or side not in SIDES:
            raise ValueError('images: view must be "desktop" or "phone", side must be "before" or "after" (or leave them out)')
        try:
            data, _ = _read_image(p)
        except OSError as e:
            raise ValueError(f'images: cannot read {im.get("file")}: {e}') from None
        out.append({'file': im['file'], 'label': str(im.get('label') or '').strip()[:60], 'view': view, 'side': side,
                    'sha': hashlib.sha256(data).hexdigest()})
    return out


def image(card: dict[str, Any], n: int) -> tuple[bytes, str]:
    """The n-th image (1-based) of a card, only if the file is still what was hashed into the card."""
    ims = card.get('images') or []
    if not 1 <= n <= len(ims):
        raise Refused('No such image')
    im = ims[n - 1]
    try:
        p = _image_file(im['file'])
        if not p.is_file():
            raise Refused('The image is gone')
        data, kind = _read_image(p)
    except (OSError, ValueError):
        raise Refused('The image has changed. Ask again') from None
    if hashlib.sha256(data).hexdigest() != im['sha']:
        raise Refused('The image has changed. Ask again')
    return data, kind


def utf8_ok(s: str) -> bool:
    try:
        s.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def row_to_card(r: sqlite3.Row) -> dict[str, Any]:
    return {'id': r['id'], 'kind': r['kind'], 'question': r['question'], 'detail': r['detail'], 'lines': json.loads(r['lines_json']),
            'options': json.loads(r['options_json']), 'send': bool(r['send']), 'created_by': r['created_by'],
            'reply_to': json.loads(r['reply_json']), 'action': json.loads(r['action_json']), 'topic': r['topic'], 'hash': r['hash'],
            'status': r['status'], 'due_at': r['due_at'], 'created_at': r['created_at'],
            'images': json.loads(r['images_json'] or '[]')}


def _event(con, key: str, payload: dict, now: float) -> None:
    con.execute('INSERT OR IGNORE INTO events (key, payload_json, at) VALUES (?,?,?)',
                (key, json.dumps({'event': key, **payload}, ensure_ascii=False), now))


def _expire(con, row: sqlite3.Row, now: float) -> None:
    con.execute("UPDATE cards SET status = 'expired', closed_at = ? WHERE id = ?", (now, row['id']))
    card = row_to_card(row)
    card['status'] = 'expired'
    _event(con, f'expired:{row["id"]}', {'type': 'expired', 'card': card}, now)


def _drop_pending(con, cid: str, by: str, now: float) -> None:
    a = con.execute("SELECT * FROM answers WHERE card_id = ? AND state = 'pending'", (cid,)).fetchone()
    if a:
        con.execute('INSERT INTO cancelled (card_id, hash, pick_json, by, at) VALUES (?,?,?,?,?)', (cid, a['hash'], a['pick_json'], by, now))
        con.execute('DELETE FROM answers WHERE id = ?', (a['id'],))


def create(con: sqlite3.Connection, req: dict[str, Any], now: float | None = None, req_id: str | None = None) -> str:
    """Create a card. An open card with the same creator and topic is closed (re-ask). Returns the card id.
    The same req_id always returns the same card (safe to retry)."""
    if req_id:                                          # a retried request gets its card back, before any re-validation
        got = con.execute('SELECT card_id FROM requests WHERE req_id = ?', (req_id,)).fetchone()
        if got:
            return got['card_id']
    c = validate(req)
    h = card_hash(c)
    with _tx(con, now) as now:
        if req_id:                                      # again under the write lock: two writers, one card
            got = con.execute('SELECT card_id FROM requests WHERE req_id = ?', (req_id,)).fetchone()
            if got:
                return got['card_id']
        cid = _create(con, c, h, now)
        if req_id:
            con.execute('INSERT OR IGNORE INTO requests (req_id, card_id, at) VALUES (?,?,?)', (req_id, cid, now))
        return cid


def _create(con, c: dict[str, Any], h: str, now: float) -> str:
    due = now + c['due_hours'] * 3600
    if c['topic']:
        same = con.execute("SELECT * FROM cards WHERE created_by = ? AND topic = ? AND status = 'open'",
                           (c['created_by'], c['topic'])).fetchall()
        # only this creator + topic: a YES whose cancel window had passed when the request came in stays a YES
        _finalize(con, now, c['created_by'], c['topic'])
        same = con.execute("SELECT * FROM cards WHERE created_by = ? AND topic = ? AND status = 'open'",
                           (c['created_by'], c['topic'])).fetchall()
        for r in same:
            answered = con.execute('SELECT 1 FROM answers WHERE card_id = ?', (r['id'],)).fetchone()
            if r['due_at'] <= now and not answered:
                _expire(con, r, now)                       # it ran out before the re-ask: report that first
            elif r['hash'] == h:
                # identical re-submit is not a re-ask: keep the card (and any pending YES on it), extend its due time
                con.execute('UPDATE cards SET due_at = MAX(due_at, ?) WHERE id = ?', (due, r['id']))
                return r['id']
        same = con.execute("SELECT * FROM cards WHERE created_by = ? AND topic = ? AND status = 'open'",
                           (c['created_by'], c['topic'])).fetchall()
        for r in same:
            _drop_pending(con, r['id'], 're-asked', now)   # still cancellable: the re-ask cancels it
            con.execute("UPDATE cards SET status = 'closed', closed_at = ? WHERE id = ? AND status = 'open'", (now, r['id']))
    seq = con.execute('SELECT COALESCE(MAX(seq), 0) + 1 FROM cards').fetchone()[0]
    cid = f'K-{seq:04d}'
    con.execute("""INSERT INTO cards (id, seq, kind, question, detail, lines_json, options_json, send, created_by,
                   reply_json, action_json, topic, hash, due_at, created_at, images_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, seq, c['kind'], c['question'], c['detail'], json.dumps(c['lines'], ensure_ascii=False),
                 json.dumps(c['options'], ensure_ascii=False), int(c['send']), c['created_by'],
                 json.dumps(c['reply_to'], ensure_ascii=False), json.dumps(c['action'], ensure_ascii=False), c['topic'], h, due, now,
                 json.dumps(c['images'], ensure_ascii=False)))
    return cid


def get(con, cid: str) -> dict[str, Any] | None:
    r = con.execute('SELECT * FROM cards WHERE id = ?', (cid,)).fetchone()
    return row_to_card(r) if r else None


def open_cards(con, now: float | None = None) -> list[dict[str, Any]]:
    """Cards to show: unanswered cards not yet due, and pending "send" answers until they become final."""
    now = now if now is not None else time.time()
    out = []
    for r in con.execute("SELECT * FROM cards WHERE status = 'open' ORDER BY seq"):
        c = row_to_card(r)
        a = con.execute('SELECT * FROM answers WHERE card_id = ?', (c['id'],)).fetchone()
        if a is None and c['due_at'] > now:
            out.append(c)
        elif a is not None and a['state'] == 'pending':
            c['pending'] = {'answer_id': a['id'], 'left': max(0.0, a['final_at'] - now), 'pick': json.loads(a['pick_json'])}
            out.append(c)
    return out


def recently_final(con, now: float | None = None, within: float = 600) -> list[int]:
    """Answers that waited for their undo window and became final in the last `within` seconds (the phone says "done")."""
    now = now if now is not None else time.time()
    # counted from when it really became final (the card's closed_at), not the planned time: a late finalize is still reported
    return [r[0] for r in con.execute(
        """SELECT a.id FROM answers a JOIN cards c ON c.id = a.card_id
           WHERE a.state = 'final' AND a.final_at > a.at AND c.closed_at > ? AND c.closed_at <= ?""", (now - within, now))]


def _check_pick(c: dict[str, Any], pick: Any) -> list:
    if c['kind'] == 'yesno':
        if pick not in (['yes'], ['no']):
            raise Refused('Choose yes or no')
        return pick
    if not isinstance(pick, list) or any(not isinstance(n, int) or isinstance(n, bool) for n in pick):
        raise Refused('Choose an option')
    if not pick and c['kind'] == 'one':
        raise Refused('Choose exactly one')
    n_opt = len(c['options'])
    if len(set(pick)) != len(pick) or any(not 1 <= n <= n_opt for n in pick):
        raise Refused('No such option')
    if c['kind'] == 'one' and len(pick) != 1:
        raise Refused('Choose exactly one')
    return sorted(pick)                                   # "many" may be empty: none of them apply


def answer(con, cid: str, seen_hash: str, pick: Any, note: str, by: str, now: float | None = None) -> dict[str, Any]:
    """Accept an answer, only if the card the phone saw (seen_hash) is the current card, and only once."""
    with _tx(con, now) as now:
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
        if not all(image_current(im, fresh=True) for im in c['images']):        # a picture swapped after the card was asked
            raise Refused('An image on this card has changed. Ask again')
        act = c['action']
        if act and act.get('hook') != ACTION_HOOKS.get(act.get('type')):
            raise Refused('The action behind this card has changed. Ask again')
        if not utf8_ok(str(note or '')):
            raise Refused('The note has characters that cannot be saved')
        if con.execute('SELECT 1 FROM answers WHERE card_id = ?', (cid,)).fetchone():
            raise Refused('Already answered')
        p = _check_pick(c, pick)
        sending = c['send'] and p == ['yes']
        state = 'pending' if sending else 'final'
        grace = ACTION_GRACE if c['action'] else SEND_GRACE
        final_at = now + grace if sending else now
        cur = con.execute('INSERT INTO answers (card_id, hash, pick_json, note, by, at, state, final_at) VALUES (?,?,?,?,?,?,?,?)',
                          (cid, c['hash'], json.dumps(p), str(note or '')[:500], by, now, state, final_at))
        if not sending:
            con.execute("UPDATE cards SET status = 'answered', closed_at = ? WHERE id = ?", (now, cid))
        return {'answer_id': cur.lastrowid, 'state': state, 'left': float(grace) if sending else 0.0}


def cancel(con, cid: str, answer_id: int, by: str, now: float | None = None) -> None:
    """Cancel a "send" YES inside the grace window. Only the answer the phone showed (answer_id). The card goes back to open."""
    with _tx(con, now) as now:
        a = con.execute('SELECT * FROM answers WHERE card_id = ?', (cid,)).fetchone()
        if a is None or a['id'] != answer_id or a['state'] != 'pending' or a['final_at'] <= now:
            raise Refused('Nothing to cancel, or the cancel window has passed')
        _drop_pending(con, cid, by, now)
        # the card comes back to be answered again: if its own due time ran out meanwhile, give it a little time
        con.execute('UPDATE cards SET due_at = MAX(due_at, ?) WHERE id = ?', (now + UNDO_REANSWER, cid))


def finalize_due(con, now: float | None = None) -> list[str]:
    """Make "send" answers final once their cancel window has passed (only while the card is still open)."""
    with _tx(con, now) as now:
        return _finalize(con, now)


def _finalize(con, now: float, created_by: str | None = None, topic: str | None = None) -> list[str]:
    q = """SELECT a.id, a.card_id FROM answers a JOIN cards c ON c.id = a.card_id
           WHERE a.state = 'pending' AND a.final_at <= ? AND c.status = 'open'"""
    args: list[Any] = [now]
    if created_by is not None:
        q += ' AND c.created_by = ? AND c.topic = ?'
        args += [created_by, topic]
    rows = con.execute(q, args).fetchall()
    for r in rows:
        con.execute("UPDATE answers SET state = 'final' WHERE id = ?", (r['id'],))
        con.execute("UPDATE cards SET status = 'answered', closed_at = ? WHERE id = ?", (now, r['card_id']))
    return [r['card_id'] for r in rows]


def expire_due(con, now: float | None = None) -> list[str]:
    """Mark unanswered cards past their due time as expired, and queue the notice in the same transaction."""
    with _tx(con, now) as now:
        rows = con.execute("""SELECT * FROM cards WHERE status = 'open' AND due_at <= ?
                              AND id NOT IN (SELECT card_id FROM answers)""", (now,)).fetchall()
        for r in rows:
            _expire(con, r, now)
        return [r['id'] for r in rows]


def claim_action(con, answer_id: int, card_id: str, now: float | None = None) -> bool:
    """Claim the right to run an answer's action (once per answer). True only for the first caller."""
    try:
        con.execute('INSERT INTO actions (answer_id, card_id, started_at) VALUES (?,?,?)', (answer_id, card_id, now or time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def finish_action(con, answer_id: int, result: str) -> None:
    con.execute('UPDATE actions SET result = ? WHERE answer_id = ?', (result[:500], answer_id))


def queue_answer(con, key: str, payload: dict, now: float | None = None) -> None:
    _event(con, key, payload, now or time.time())


def queued(con) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM events WHERE state = 'queued' ORDER BY id").fetchall()


def mark_event(con, eid: int, state: str, result: str) -> None:
    con.execute('UPDATE events SET state = ?, result = ?, tries = tries + 1 WHERE id = ?', (state, result[:300], eid))


def retry_or_fail(con, eid: int, result: str, max_tries: int) -> str:
    """A failed delivery stays queued until it has failed max_tries times."""
    con.execute("""UPDATE events SET tries = tries + 1, result = ?,
                   state = CASE WHEN tries + 1 >= ? THEN 'failed' ELSE 'queued' END WHERE id = ?""", (result[:300], max_tries, eid))
    return con.execute('SELECT state FROM events WHERE id = ?', (eid,)).fetchone()['state']
