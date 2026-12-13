"""The phone page and the answer API, plus the background worker, in one process. Standard library only.

    python -m review_deck.server [--config path/to/config.json]

Listen on 127.0.0.1 and put something that authenticates in front of it (e.g. `tailscale serve`), or use token mode.
Every answer and cancel is also appended to <data>/answers.jsonl.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as config_mod
from . import store, worker

STATIC = Path(__file__).resolve().parent / 'static'
CARD_PATH = re.compile(r'^/api/cards/(K-\d{4,})/(answer|cancel)$')
IMAGE_PATH = re.compile(r'^/api/cards/(K-\d{4,})/images/(\d{1,2})$')
TICK_SEC = 5
_lock = threading.Lock()
CFG = config_mod.Config()


def allowed(headers, cfg: config_mod.Config | None = None) -> str | None:
    """Who is asking, if they may answer; otherwise None."""
    cfg = cfg or CFG
    if cfg.auth_mode == 'token':
        auth = headers.get('Authorization') or ''
        given = auth[7:].strip() if auth.startswith('Bearer ') else ''
        for secret, name in cfg.tokens.items():
            if given and hmac.compare_digest(given.encode(), secret.encode()):
                return f'token:{name}'
        return None
    user = (headers.get(cfg.user_header) or '').strip()
    addr = (headers.get(cfg.addr_header) or '').split(',')[-1].strip()
    if not user or user not in cfg.users:
        return None
    if cfg.devices:
        return f'{user}@{cfg.devices[addr]}' if addr in cfg.devices else None
    return user


def record(row: dict) -> None:
    """Extra audit log. The database is the record; a failure here must not turn a saved answer into an error."""
    try:
        with _lock, open(store.DATA / 'answers.jsonl', 'a', encoding='utf-8') as f:
            f.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%S'), **row}, ensure_ascii=False) + '\n')
    except OSError as e:
        worker.log(f'answers.jsonl not written: {e}')


def public(c: dict) -> dict:
    """What the phone gets (no reply target, no action details)."""
    out = {k: c[k] for k in ('id', 'kind', 'question', 'detail', 'lines', 'options', 'send', 'created_by', 'hash', 'due_at')}
    out['action_type'] = (c.get('action') or {}).get('type')     # a YES that runs something says what it runs
    # images are fetched one by one from /api/cards/<id>/images/<n> (n from 1); the phone never sees file names
    out['images'] = [{'label': im['label'], 'view': im['view'], 'side': im['side'], 'ok': store.image_current(im)}
                     for im in c.get('images') or []]
    if 'pending' in c:
        out['pending'] = c['pending']
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _send(self, code: int, data: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "frame-ancestors 'none'")   # no clickjacking from another site
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def do_GET(self):
        if self.path in ('/', '/index.html') or self.path.startswith('/?'):
            return self._send(200, (STATIC / 'index.html').read_bytes(), 'text/html; charset=utf-8')
        if self.path == '/api/cards':
            if not allowed(self.headers):
                return self._json(401 if CFG.auth_mode == 'token' else 403, {'error': 'not allowed from this device', 'auth': CFG.auth_mode})
            con = store.connect()
            try:
                return self._json(200, {'cards': [public(c) for c in store.open_cards(con)], 'final': store.recently_final(con),
                                        'now': time.time()})
            finally:
                con.close()
        m = IMAGE_PATH.match(self.path)
        if m:
            if not allowed(self.headers):
                return self._json(401 if CFG.auth_mode == 'token' else 403, {'error': 'not allowed from this device', 'auth': CFG.auth_mode})
            con = store.connect()
            try:
                card = store.get(con, m.group(1))
            finally:
                con.close()
            if card is None:
                return self._json(404, {'error': 'No such card'})
            try:
                data, ctype = store.image(card, int(m.group(2)))
            except store.Refused as e:
                return self._json(404 if 'No such' in str(e) else 409, {'error': str(e)})
            return self._send(200, data, ctype)
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        m = CARD_PATH.match(self.path)
        if not m:
            return self._json(404, {'error': 'not found'})
        who = allowed(self.headers)
        if not who:
            worker.log(f'refused {self.path}')
            return self._json(401 if CFG.auth_mode == 'token' else 403, {'error': 'not allowed from this device', 'auth': CFG.auth_mode})
        # Only our own page can post: it sends a custom header and JSON. A browser will not send either cross-site
        # without a CORS preflight, which this server never approves.
        ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if self.headers.get('X-Review-Deck') != '1' or ctype != 'application/json':
            return self._json(403, {'error': 'bad request origin'})
        if 'chunked' in (self.headers.get('Transfer-Encoding') or '').lower():
            return self._json(411, {'error': 'length required'})
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n > 10000:
                return self._json(413, {'error': 'too large'})
            body = json.loads(self.rfile.read(n) or b'{}')
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {'error': 'bad json'})
        cid, what = m.group(1), m.group(2)
        con = store.connect()
        try:
            if what == 'answer':
                res = store.answer(con, cid, str(body.get('hash') or ''), body.get('pick'), str(body.get('note') or ''), who)
                record({'card': cid, 'hash': body.get('hash'), 'pick': body.get('pick'), 'note': str(body.get('note') or '')[:500],
                        'by': who, 'step': 'answer', 'state': res['state']})
                return self._json(200, res)
            aid = body.get('answer_id')
            if not isinstance(aid, int) or isinstance(aid, bool):
                return self._json(400, {'error': 'answer_id required'})
            store.cancel(con, cid, aid, who)
            record({'card': cid, 'answer_id': aid, 'by': who, 'step': 'cancel'})
            return self._json(200, {'ok': True})
        except store.Refused as e:
            return self._json(409, {'error': str(e)})
        finally:
            con.close()


def loop(cfg: config_mod.Config) -> None:
    hook = worker.command_hook(cfg.deliver_hook, cfg.hook_timeout, cfg.hook_dir) if cfg.deliver_hook else None
    actions = {k: worker.command_hook(v, cfg.hook_timeout, cfg.hook_dir) for k, v in cfg.action_hooks.items()}
    while True:
        con = store.connect()
        try:
            worker.tick(con, hook, actions)
        except Exception as e:
            worker.log(f'worker error: {type(e).__name__}: {e}')
        finally:
            con.close()
        time.sleep(TICK_SEC)


_LOCK_FILE = None


def single_instance(data_dir: Path) -> None:
    """One server (one worker) per data folder: two would race on re-asks and finalizing."""
    global _LOCK_FILE
    _LOCK_FILE = open(data_dir / 'server.lock', 'a+')
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(_LOCK_FILE.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_LOCK_FILE.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f'another review_deck server is already using {data_dir}') from None


def main(argv=None) -> None:
    global CFG
    ap = argparse.ArgumentParser()
    ap.add_argument('--config')
    CFG = config_mod.load(ap.parse_args(argv).config)
    store.DATA.mkdir(parents=True, exist_ok=True)
    single_instance(store.DATA)
    worker.log(f'start on {CFG.host}:{CFG.port}')
    threading.Thread(target=loop, args=(CFG,), daemon=True).start()
    ThreadingHTTPServer((CFG.host, CFG.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
