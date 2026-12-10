"""Background jobs: take card requests from the inbox, finalise "send" answers, expire cards,
run an answer's action once, and deliver the answer to whoever asked.

- Card requests are JSON files dropped in <data>/inbox/<id>.json (any program, any language, a local LLM agent...).
  The result is written to <data>/made/<id>.json as {"card": "K-0012"} or {"error": "..."}.
- Every answer and expiry is queued in the database, then appended to <data>/outbox.jsonl and, if hooks.deliver is set,
  handed to that command as JSON on stdin (post it to Discord, Slack, a file, back to your agent...).
  Delivery is at least once: after a crash an event may be sent again. De-duplicate on payload["event"].
- An action (hooks.actions.<type>) runs at most once per YES, before delivery, and only if its command is the one
  configured when the card was created. Its stdout becomes "action_result".
- Answer text and notes are data. Whoever reads them must not treat them as instructions.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import store

Hook = Callable[[dict], str]
_SEEN_MEM: dict[str, float] = {}


def log(msg: str) -> None:
    try:
        p = store.DATA / 'worker.log'
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, 'a', encoding='utf-8') as f:
            f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}\n')
    except OSError:
        pass                                   # logging must never break answering


def command_hook(cmd: list[str], timeout: int = 600, cwd: Path | None = None) -> Hook:
    """Run `cmd` (in `cwd`, the config file's folder) with the payload as JSON on stdin.
    Non-zero exit raises; stdout is the result."""
    def run(payload: dict) -> str:
        p = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
                           encoding='utf-8', timeout=timeout, cwd=cwd)
        if p.returncode != 0:
            raise RuntimeError(f'exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}')
        return p.stdout.strip()[:500]
    return run


def _write_atomic(path: Path, data: str) -> None:
    """Write via a fresh temp file and rename: never follows a link planted at `path`, never leaves half a file."""
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    with open(tmp, 'x', encoding='utf-8') as f:
        f.write(data)
    os.replace(tmp, path)


def _first_seen(inbox: Path, rid: str) -> float:
    """When the server first took this request. Kept on disk, so a busy database or a restart does not move it."""
    seen = inbox.parent / 'seen' / f'{rid}.txt'
    try:
        return float(seen.read_text(encoding='ascii'))
    except (OSError, ValueError):
        at = _SEEN_MEM.setdefault(rid, time.time())   # if saving failed before, retry with the same time
        try:
            seen.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(seen, repr(at))
        except OSError as e:          # without a saved time a re-ask could be judged late: stop this tick, retry
            raise sqlite3.OperationalError(f'first-seen time for {rid} not saved: {e}') from None
        return at


def _forget_seen(inbox: Path, rid: str) -> None:
    _SEEN_MEM.pop(rid, None)
    try:
        (inbox.parent / 'seen' / f'{rid}.txt').unlink()
    except OSError:
        pass


def ingest(con, inbox: Path | None = None) -> int:
    inbox = inbox or store.DATA / 'inbox'
    made_dir, bad_dir = inbox.parent / 'made', inbox.parent / 'bad'
    for d in (inbox, made_dir, bad_dir):
        d.mkdir(parents=True, exist_ok=True)
    n = 0
    # note when each request was first taken, then handle them in that order
    files = sorted(((_first_seen(inbox, f.stem), f.name, f) for f in inbox.glob('*.json')), key=lambda t: t[:2])
    for read_at, _, f in files:
        rid = f.stem
        try:
            if f.is_symlink() or not f.is_file():
                raise ValueError('not a regular file')
            try:
                text = f.read_text(encoding='utf-8')
            except UnicodeDecodeError as e:
                raise ValueError(f'not UTF-8: {e}') from None
            except OSError:
                raise sqlite3.OperationalError('request not readable yet')   # keep the first-seen time, stop this tick
            req = json.loads(text)
            if not isinstance(req, dict):
                raise ValueError('request must be a JSON object')
            cid = store.create(con, req, now=read_at, req_id=rid)   # same request id -> same card, even after a crash
        except sqlite3.OperationalError:
            raise                                      # database busy: try again next tick, keep the first-seen time
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError, OSError) as e:
            try:
                _write_atomic(made_dir / f'{rid}.json', json.dumps({'error': str(e)[:300]}, ensure_ascii=False))
                os.replace(f, bad_dir / f'{rid}.{uuid.uuid4().hex[:6]}.json')
            except OSError as e2:
                log(f'cannot move bad request {rid}: {e2}')
            log(f'rejected request {rid}: {e}')
            _forget_seen(inbox, rid)
            continue
        _forget_seen(inbox, rid)
        try:                                           # the card exists: publish it; a failure here is retried next tick
            _write_atomic(made_dir / f'{rid}.json', json.dumps({'card': cid}))
            f.unlink()
            n += 1
        except OSError as e:
            log(f'card {cid} made for {rid}, but the result could not be written yet: {e}')
    return n


def answer_text(card: dict[str, Any], pick: list) -> str:
    if card['kind'] == 'yesno':
        return 'yes' if pick == ['yes'] else 'no'
    if not pick:
        return 'none of these'
    return ' / '.join(f'{n}. {card["options"][n - 1]}' for n in pick)


def run_actions(con, actions: dict[str, Hook] | None = None) -> None:
    """For each final answer not yet queued: run its action once (YES only), then queue the answer for delivery."""
    actions = actions or {}
    rows = con.execute("""SELECT a.id AS aid, a.pick_json, a.note, a.by, a.at, a.hash AS ahash, c.* FROM answers a
                          JOIN cards c ON c.id = a.card_id WHERE a.state = 'final'
                          AND ('answer:' || a.id) NOT IN (SELECT key FROM events) ORDER BY a.id""").fetchall()
    for r in rows:
        try:
            _run_one(con, r, actions)
        except Exception as e:                                     # one bad answer must not hold up the others
            log(f'answer {r["aid"]} not queued: {type(e).__name__}: {e}')


def _run_one(con, r, actions: dict[str, Hook]) -> None:
    card = store.row_to_card(r)
    pick = json.loads(r['pick_json'])
    result = None
    act = card['action']
    if act and pick == ['yes'] and r['ahash'] == card['hash']:
        hook = actions.get(act['type'])
        if hook is None or act.get('hook') != store.ACTION_HOOKS.get(act['type']):
            result = 'not run: the action command is missing or changed since the card was created'
        elif store.claim_action(con, r['aid'], card['id']):   # claimed before running: never twice
            try:
                result = hook({'card': card, 'answer': {'pick': pick, 'note': r['note'], 'by': r['by'], 'at': r['at']}})
            except Exception as e:                            # a crash is not retried
                result = f'failed: {type(e).__name__}: {str(e)[:200]}'
            store.finish_action(con, r['aid'], result)
        else:
            got = con.execute('SELECT result FROM actions WHERE answer_id = ?', (r['aid'],)).fetchone()
            result = (got['result'] if got else None) or 'already run (see the log)'
    store.queue_answer(con, f'answer:{r["aid"]}', {
        'type': 'answer', 'card': card, 'pick': pick, 'answer_text': answer_text(card, pick), 'note': r['note'],
        'by': r['by'], 'at': r['at'], 'action_result': result})


def deliver(con, deliver_hook: Hook | None = None, actions: dict[str, Hook] | None = None) -> int:
    """Run pending actions, then hand every queued event to outbox.jsonl and the deliver hook.
    At least once: a crash before an event is marked done, or a failed hook (retried up to DELIVER_TRIES times),
    means it is handed over again. De-duplicate on payload["event"]."""
    run_actions(con, actions)
    n = 0
    for ev in store.queued(con):
        payload = json.loads(ev['payload_json'])
        if ev['tries'] == 0:                                       # the outbox gets each event once (plus after a crash)
            with open(store.DATA / 'outbox.jsonl', 'a', encoding='utf-8') as f:
                f.write(json.dumps(payload, ensure_ascii=False) + '\n')
        if deliver_hook is None:
            store.mark_event(con, ev['id'], 'done', 'outbox')
        else:
            try:
                deliver_hook(payload)
                store.mark_event(con, ev['id'], 'done', 'ok')
            except Exception as e:                                 # retried on the next ticks, then given up
                state = store.retry_or_fail(con, ev['id'], f'{type(e).__name__}: {e}', store.DELIVER_TRIES)
                log(f'deliver failed {payload["event"]} ({state}): {type(e).__name__}: {e}')
        n += 1
    return n


def tick(con, deliver_hook: Hook | None = None, actions: dict[str, Hook] | None = None) -> None:
    try:
        ingest(con)
    except Exception as e:      # a re-ask may be waiting in the inbox: do not finalize any YES until it is read
        log(f'inbox not read, nothing is finalized this tick: {type(e).__name__}: {e}')
        return
    for step in (lambda: store.finalize_due(con), lambda: store.expire_due(con), lambda: deliver(con, deliver_hook, actions)):
        try:
            step()
        except Exception as e:                                     # one failing step does not stop the others
            log(f'worker step failed: {type(e).__name__}: {e}')
