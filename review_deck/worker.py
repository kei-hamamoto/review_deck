"""Background jobs: take card requests from the inbox, finalise "send" answers, expire cards,
run an answer's action once, and deliver the answer to whoever asked.

- Card requests are JSON files dropped in <data>/inbox/<id>.json (any program, any language, a local LLM agent...).
  The result is written to <data>/made/<id>.json as {"card": "K-0012"} or {"error": "..."}.
- Every answer is appended to <data>/outbox.jsonl. If hooks.deliver is set, it is also run once per answer
  with the answer as JSON on stdin (post it to Discord, Slack, a file, back to your agent...).
- An action (hooks.actions.<type>) runs at most once per YES, before delivery. Its stdout becomes "result".
- Answer text and notes are data. Whoever reads them must not treat them as instructions.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import store

Hook = Callable[[dict], str]


def log(msg: str) -> None:
    p = store.DATA / 'worker.log'
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, 'a', encoding='utf-8') as f:
        f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}\n')


def command_hook(cmd: list[str], timeout: int = 600) -> Hook:
    """Run `cmd` with the payload as JSON on stdin. Non-zero exit raises; stdout is the result."""
    def run(payload: dict) -> str:
        p = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
                           encoding='utf-8', timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(f'exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}')
        return p.stdout.strip()[:500]
    return run


def ingest(con, inbox: Path | None = None) -> int:
    inbox = inbox or store.DATA / 'inbox'
    made_dir, bad_dir = inbox.parent / 'made', inbox.parent / 'bad'
    for d in (inbox, made_dir, bad_dir):
        d.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in sorted(inbox.glob('*.json')):
        rid = f.stem
        try:
            cid = store.create(con, json.loads(f.read_text(encoding='utf-8')))
            (made_dir / f'{rid}.json').write_text(json.dumps({'card': cid}), encoding='utf-8')
            f.unlink()
            n += 1
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            (made_dir / f'{rid}.json').write_text(json.dumps({'error': str(e)[:300]}, ensure_ascii=False), encoding='utf-8')
            f.replace(bad_dir / f.name)
            log(f'rejected request {rid}: {e}')
    return n


def answer_text(card: dict[str, Any], pick: list) -> str:
    if card['kind'] == 'yesno':
        return 'yes' if pick == ['yes'] else 'no'
    return ' / '.join(f'{n}. {card["options"][n - 1]}' for n in pick)


def _outbox(payload: dict) -> None:
    with open(store.DATA / 'outbox.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps(payload, ensure_ascii=False) + '\n')


def _deliver_one(con, key: str, payload: dict, deliver: Hook | None) -> None:
    if not store.claim_delivery(con, key):     # once per answer, even if the hook fails
        return
    _outbox(payload)
    if deliver is None:
        con.execute('UPDATE deliveries SET result = ? WHERE key = ?', ('outbox', key))
        return
    try:
        deliver(payload)
        con.execute('UPDATE deliveries SET result = ? WHERE key = ?', ('ok', key))
    except Exception as e:
        con.execute('UPDATE deliveries SET result = ? WHERE key = ?', (f'failed {type(e).__name__}', key))
        log(f'deliver failed {payload["card"]["id"]}: {type(e).__name__}: {e}')


def deliver(con, deliver_hook: Hook | None = None, actions: dict[str, Hook] | None = None) -> int:
    actions = actions or {}
    n = 0
    rows = con.execute("""SELECT a.id AS aid, a.pick_json, a.note, a.by, a.at, a.hash AS ahash, c.* FROM answers a
                          JOIN cards c ON c.id = a.card_id WHERE a.state = 'final' ORDER BY a.id""").fetchall()
    for r in rows:
        key = f'answer:{r["aid"]}'
        if con.execute('SELECT 1 FROM deliveries WHERE key = ?', (key,)).fetchone():
            continue
        card = store.row_to_card(r)
        pick = json.loads(r['pick_json'])
        result = None
        act = card['action']
        if act and pick == ['yes'] and r['ahash'] == card['hash']:
            hook = actions.get(act['type'])
            if hook is None:
                result = 'not run: no hook configured for this action'
            elif store.claim_action(con, r['aid'], card['id']):   # claimed before running: never twice
                try:
                    result = hook({'card': card, 'answer': {'pick': pick, 'note': r['note'], 'by': r['by'], 'at': r['at']}})
                except Exception as e:                            # a crash is not retried
                    result = f'failed: {type(e).__name__}: {str(e)[:200]}'
                store.finish_action(con, r['aid'], result)
            else:
                got = con.execute('SELECT result FROM actions WHERE answer_id = ?', (r['aid'],)).fetchone()
                result = (got['result'] if got else None) or 'already run (see the log)'
        _deliver_one(con, key, {
            'type': 'answer', 'card': card, 'pick': pick, 'answer_text': answer_text(card, pick), 'note': r['note'],
            'by': r['by'], 'at': r['at'], 'action_result': result}, deliver_hook)
        n += 1
    for r in con.execute("SELECT * FROM cards WHERE status = 'expired' AND told = 0").fetchall():
        con.execute('UPDATE cards SET told = 1 WHERE id = ?', (r['id'],))
        _deliver_one(con, f'expired:{r["id"]}', {'type': 'expired', 'card': store.row_to_card(r)}, deliver_hook)
    return n


def tick(con, deliver_hook: Hook | None = None, actions: dict[str, Hook] | None = None) -> None:
    ingest(con)
    store.finalize_due(con)
    store.expire_due(con)
    deliver(con, deliver_hook, actions)
