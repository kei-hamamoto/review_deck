"""Put a card on the deck from the command line (or import `put` from Python).

    python -m review_deck.ask --by my-agent --kind one --question "Which region first?" \
        --option Osaka --option Kobe [--detail ...] [--line "Why=..."] [--topic region] [--hours 24] [--send] \
        [--reply-to '{"channel": "..."}'] [--image file=shots/top-pc-before.png,view=desktop,side=before,label=Top]

Drops the request into <data>/inbox and prints the card id (e.g. K-0012) once the server has taken it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path


def put(req: dict, data: str | Path | None = None, wait: float = 20) -> str:
    """Queue a card request and wait for its id. ValueError if the server rejected it."""
    data = Path(data or os.environ.get('REVIEW_DECK_DATA', 'data'))
    rid = time.strftime('%Y%m%d%H%M%S') + '-' + uuid.uuid4().hex[:8]
    inbox = data / 'inbox'
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f'{rid}.tmp'
    tmp.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
    tmp.replace(inbox / f'{rid}.json')            # appears only when complete
    made = data / 'made' / f'{rid}.json'
    end = time.time() + wait
    while time.time() < end:
        if made.exists():
            got = json.loads(made.read_text(encoding='utf-8'))
            if 'error' in got:
                raise ValueError(got['error'])
            return got['card']
        time.sleep(0.5)
    raise TimeoutError(f'request {rid} is queued but the server has not taken it (is it running?)')


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--by', required=True, help='who is asking (shown on the card)')
    ap.add_argument('--kind', choices=('yesno', 'one', 'many'), required=True)
    ap.add_argument('--question', required=True)
    ap.add_argument('--detail', default='')
    ap.add_argument('--option', action='append', default=[])
    ap.add_argument('--line', action='append', default=[], help='label=text (short facts shown under the question)')
    ap.add_argument('--topic', default='', help='asking again with the same topic closes the older card')
    ap.add_argument('--hours', type=float, default=24, help='expires after this many hours')
    ap.add_argument('--send', action='store_true', help='yesno only: YES can be cancelled for a short time')
    ap.add_argument('--reply-to', default='{}', help='JSON object passed to your deliver hook')
    ap.add_argument('--image', action='append', default=[],
                    help='file=<path under <data>/images>[,view=desktop|phone][,side=before|after][,label=...]')
    ap.add_argument('--data', default=None)
    a = ap.parse_args(argv)
    req = {'kind': a.kind, 'question': a.question, 'detail': a.detail, 'options': a.option,
           'lines': [ln.split('=', 1) for ln in a.line if '=' in ln], 'created_by': a.by,
           'reply_to': json.loads(a.reply_to), 'topic': a.topic, 'due_hours': a.hours, 'send': a.send}
    if a.image:
        req['images'] = [dict(kv.split('=', 1) for kv in im.split(',') if '=' in kv) for im in a.image]
    try:
        print(put(req, a.data))
    except (ValueError, TimeoutError) as e:
        sys.exit(f'card not created: {e}')


if __name__ == '__main__':
    main()
