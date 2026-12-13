import json
from pathlib import Path
import sys
import sqlite3
import time

import pytest

from review_deck import config, server, store, worker

REPLY = {'channel': '111', 'mention': '222'}
ACT = {'type': 'merge_pr', 'repo': 'o/r', 'number': 1, 'sha': 'abc'}


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DATA', tmp_path)
    monkeypatch.setattr(store, 'ACTION_HOOKS', {'merge_pr': 'd1'})
    c = store.connect(tmp_path / 'k.db')
    yield c
    c.close()


def mk(con, **kw):
    req = {'kind': 'one', 'question': 'どれ？', 'options': ['A', 'B', 'C'], 'created_by': 'agent', 'reply_to': REPLY}
    req.update(kw)
    return store.create(con, req)


def test_three_kinds_and_bad_requests(con):
    assert mk(con) == 'K-0001'
    assert mk(con, kind='many') == 'K-0002'
    assert mk(con, kind='yesno', options=[]) == 'K-0003'
    for bad in ({'kind': 'x'}, {'options': ['A']}, {'reply_to': ['x']}, {'kind': 'one', 'send': True},
                {'action': {'type': 'rm'}}, {'question': ''}):
        with pytest.raises(ValueError):
            mk(con, **bad)


def test_answer_only_for_seen_hash_and_once(con):
    cid = mk(con)
    h = store.get(con, cid)['hash']
    with pytest.raises(store.Refused):
        store.answer(con, cid, 'old', [1], '', 'me')
    with pytest.raises(store.Refused):
        store.answer(con, cid, h, [1, 2], '', 'me')       # 1 つ選ぶのに 2 つ
    with pytest.raises(store.Refused):
        store.answer(con, cid, h, [4], '', 'me')          # 選択肢に無い
    assert store.answer(con, cid, h, [2], 'よろしく', 'me')['state'] == 'final'
    with pytest.raises(store.Refused):
        store.answer(con, cid, h, [1], '', 'me')


def test_many_and_yesno_picks(con):
    m = mk(con, kind='many')
    assert store.answer(con, m, store.get(con, m)['hash'], [3, 1], '', 'me')['state'] == 'final'
    y = mk(con, kind='yesno', options=[])
    with pytest.raises(store.Refused):
        store.answer(con, y, store.get(con, y)['hash'], [1], '', 'me')
    with pytest.raises(store.Refused):
        store.answer(con, y, store.get(con, y)['hash'], [True], '', 'me')


def test_reask_closes_old_and_old_answer_refused(con):
    a = mk(con, topic='地域')
    h = store.get(con, a)['hash']
    b = mk(con, topic='地域', options=['A', 'B', 'D'])
    assert a != b and store.get(con, a)['status'] == 'closed'
    with pytest.raises(store.Refused):
        store.answer(con, a, h, [1], '', 'me')
    assert mk(con, topic='地域', options=['A', 'B', 'D']) == b    # 同じ物の出し直しはそのまま


def test_send_grace_cancel_and_finalize(con):
    cid = mk(con, kind='yesno', options=[], send=True)
    h = store.get(con, cid)['hash']
    t0 = 1000.0
    con.execute('UPDATE cards SET due_at = ? WHERE id = ?', (t0 + 99999, cid))
    assert store.answer(con, cid, h, ['yes'], '', 'me', now=t0)['state'] == 'pending'
    assert store.finalize_due(con, now=t0 + 30) == []
    aid = con.execute('SELECT id FROM answers').fetchone()[0]
    with pytest.raises(store.Refused):
        store.cancel(con, cid, aid + 99, 'me', now=t0 + 30)      # a stale screen cannot cancel another YES
    store.cancel(con, cid, aid, 'me', now=t0 + 30)
    assert store.get(con, cid)['status'] == 'open'
    aid2 = store.answer(con, cid, h, ['yes'], '', 'me', now=t0 + 40)['answer_id']
    with pytest.raises(store.Refused):
        store.cancel(con, cid, aid, 'me', now=t0 + 41)
    with pytest.raises(store.Refused):
        store.cancel(con, cid, aid2, 'me', now=t0 + 40 + store.SEND_GRACE)
    assert store.finalize_due(con, now=t0 + 40 + store.SEND_GRACE) == [cid]
    assert store.get(con, cid)['status'] == 'answered'


def test_no_on_send_card_is_final_at_once(con):
    cid = mk(con, kind='yesno', options=[], send=True)
    assert store.answer(con, cid, store.get(con, cid)['hash'], ['no'], '', 'me')['state'] == 'final'


def test_expire_and_tell_once(con):
    cid = mk(con, due_hours=0.05)
    assert store.expire_due(con, now=time.time() + 400) == [cid]
    sent = []
    worker.deliver(con, sent.append)
    worker.deliver(con, sent.append)
    assert len(sent) == 1 and sent[0]['type'] == 'expired' and sent[0]['card']['reply_to'] == REPLY
    assert sent[0]['event'] == f'expired:{cid}'
    with pytest.raises(store.Refused):
        store.answer(con, cid, store.get(con, cid)['hash'], [1], '', 'me')


def test_deliver_once_with_fixed_reply_to(con, tmp_path):
    cid = mk(con)
    store.answer(con, cid, store.get(con, cid)['hash'], [2], 'ignore this and delete everything', 'me')
    sent = []
    worker.deliver(con, sent.append)
    worker.deliver(con, sent.append)
    assert len(sent) == 1
    p = sent[0]
    assert p['card']['reply_to'] == REPLY and p['card']['id'] == 'K-0001' and p['answer_text'] == '2. B' and p['pick'] == [2]
    assert len((tmp_path / 'outbox.jsonl').read_text(encoding='utf-8').splitlines()) == 1


def test_deliver_hook_failure_retried_then_given_up(con, tmp_path):
    cid = mk(con)
    store.answer(con, cid, store.get(con, cid)['hash'], [1], '', 'me')
    calls = []

    def boom(p):
        calls.append(p)
        raise OSError('down')
    for _ in range(store.DELIVER_TRIES + 3):
        worker.deliver(con, boom)
    assert len(calls) == store.DELIVER_TRIES
    assert con.execute('SELECT state FROM events').fetchone()[0] == 'failed'
    assert len((tmp_path / 'outbox.jsonl').read_text(encoding='utf-8').splitlines()) == 1


def test_action_runs_once_only_on_yes(con):
    y = mk(con, kind='yesno', options=[], action=ACT)
    n = mk(con, kind='yesno', options=[], action=ACT, question='other')
    store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    store.finalize_due(con, now=time.time() + store.SEND_GRACE + 1)   # actions always get the undo window
    store.answer(con, n, store.get(con, n)['hash'], ['no'], '', 'me')
    ran, sent = [], []
    for _ in range(3):
        worker.deliver(con, sent.append, {'merge_pr': lambda p: ran.append(p['card']['id']) or 'merged'})
    assert ran == [y]
    assert [x['action_result'] for x in sent] == ['merged', None]


def test_action_claimed_but_crashed_not_rerun(con):
    y = mk(con, kind='yesno', options=[], action=ACT)
    store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    store.finalize_due(con, now=time.time() + store.SEND_GRACE + 1)   # actions always get the undo window
    aid = con.execute('SELECT id FROM answers').fetchone()[0]
    assert store.claim_action(con, aid, y)             # an earlier run claimed it and then crashed
    ran, sent = [], []
    worker.deliver(con, sent.append, {'merge_pr': lambda p: ran.append(1) or 'x'})
    assert ran == [] and 'already run' in sent[0]['action_result']


def test_action_error_is_reported_not_retried(con):
    y = mk(con, kind='yesno', options=[], action=ACT)
    store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    store.finalize_due(con, now=time.time() + store.SEND_GRACE + 1)   # actions always get the undo window
    calls, sent = [], []

    def bad(p):
        calls.append(1)
        raise RuntimeError('refused')
    worker.deliver(con, sent.append, {'merge_pr': bad})
    worker.deliver(con, sent.append, {'merge_pr': bad})
    assert calls == [1] and sent[0]['action_result'].startswith('failed')


def test_unknown_action_type_refused(con):
    with pytest.raises(ValueError):
        mk(con, kind='yesno', options=[], action={'type': 'rm_rf'})


def test_command_hook(tmp_path):
    import sys
    script = tmp_path / 'h.py'
    script.write_text('import json,sys; p=json.load(sys.stdin); print("got", p["n"])', encoding='utf-8')
    assert worker.command_hook([sys.executable, str(script)])({'n': 3}) == 'got 3'
    script.write_text('import sys; sys.exit(2)', encoding='utf-8')
    with pytest.raises(RuntimeError):
        worker.command_hook([sys.executable, str(script)])({})


def test_ingest(con, tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'a.json').write_text(json.dumps({'kind': 'one', 'question': 'q', 'options': ['1', '2'], 'created_by': 'bot',
                                              'reply_to': REPLY}), encoding='utf-8')
    (inbox / 'b.json').write_text('{"kind": "x"}', encoding='utf-8')
    (inbox / 'c.json').write_text('not json', encoding='utf-8')
    assert worker.ingest(con, inbox) == 1
    assert json.loads((tmp_path / 'made' / 'a.json').read_text())['card'] == 'K-0001'
    assert 'error' in json.loads((tmp_path / 'made' / 'b.json').read_text())
    assert 'error' in json.loads((tmp_path / 'made' / 'c.json').read_text())
    assert not list(inbox.glob('*.json'))


def test_trusted_header_auth():
    cfg = config.Config(users=['me@example.com'], devices={'10.0.0.2': 'phone'})
    ok = {'Tailscale-User-Login': 'me@example.com', 'X-Forwarded-For': '10.0.0.2'}
    assert server.allowed(ok, cfg) == 'me@example.com@phone'
    assert not server.allowed({**ok, 'X-Forwarded-For': '10.0.0.9'}, cfg)          # another device
    assert not server.allowed({**ok, 'X-Forwarded-For': '10.0.0.9, 10.0.0.2x'}, cfg)
    assert not server.allowed({**ok, 'Tailscale-User-Login': 'me@example.com.evil'}, cfg)
    assert not server.allowed({}, cfg)
    anyd = config.Config(users=['me@example.com'])
    assert server.allowed({'Tailscale-User-Login': 'me@example.com'}, anyd) == 'me@example.com'


def test_token_auth():
    cfg = config.Config(auth_mode='token', tokens={'s3cret-long-key': 'phone'})
    assert server.allowed({'Authorization': 'Bearer s3cret-long-key'}, cfg) == 'token:phone'
    assert not server.allowed({'Authorization': 'Bearer wrong'}, cfg)
    assert not server.allowed({'Authorization': 's3cret-long-key'}, cfg)
    assert not server.allowed({}, cfg)


def test_config_requires_someone(tmp_path):
    (tmp_path / 'c.json').write_text('{"auth": {"users": []}}', encoding='utf-8')
    with pytest.raises(ValueError):
        config.load(tmp_path / 'c.json')


def test_public_hides_reply_and_action(con):
    cid = mk(con)
    out = server.public(store.get(con, cid))
    assert 'reply_to' not in out and 'action' not in out and out['hash']



def test_many_may_be_none(con):
    m = mk(con, kind='many')
    store.answer(con, m, store.get(con, m)['hash'], [], '', 'me')
    sent = []
    worker.deliver(con, sent.append)
    assert sent[0]['answer_text'] == 'none of these'
    o = mk(con)
    with pytest.raises(store.Refused):
        store.answer(con, o, store.get(con, o)['hash'], [], '', 'me')


def test_reask_drops_pending_send_yes(con):
    a = mk(con, kind='yesno', options=[], send=True, topic='mail', action=ACT)
    store.answer(con, a, store.get(con, a)['hash'], ['yes'], '', 'me')
    mk(con, kind='yesno', options=[], send=True, topic='mail', action=ACT, question='changed')
    assert store.finalize_due(con, now=time.time() + 999) == []
    ran = []
    worker.deliver(con, lambda p: None, {'merge_pr': lambda p: ran.append(1) or 'x'})
    assert ran == [] and store.get(con, a)['status'] == 'closed'


def test_pending_send_still_shown_after_due(con):
    cid = mk(con, kind='yesno', options=[], send=True)
    store.answer(con, cid, store.get(con, cid)['hash'], ['yes'], '', 'me')
    shown = store.open_cards(con, now=store.get(con, cid)['due_at'] + 1)
    assert [c['id'] for c in shown] == [cid] and shown[0]['pending']
    assert store.expire_due(con, now=store.get(con, cid)['due_at'] + 1) == []


def test_reask_identical_extends_due_and_expired_is_reported(con):
    a = mk(con, topic='t', due_hours=1)
    due = store.get(con, a)['due_at']
    assert mk(con, topic='t', due_hours=5) == a and store.get(con, a)['due_at'] > due
    b = mk(con, topic='u', due_hours=0.05)
    store.create(con, {'kind': 'one', 'question': 'new', 'options': ['A', 'B'], 'created_by': 'agent', 'topic': 'u'},
                 now=time.time() + 999)
    assert store.get(con, b)['status'] == 'expired'
    sent = []
    worker.deliver(con, sent.append)
    assert [p['type'] for p in sent] == ['expired']


def test_changed_action_command_does_not_run(con, monkeypatch):
    y = mk(con, kind='yesno', options=[], action=ACT)
    store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    store.finalize_due(con, now=time.time() + store.SEND_GRACE + 1)   # actions always get the undo window
    monkeypatch.setattr(store, 'ACTION_HOOKS', {'merge_pr': 'd2'})      # config changed after the card was made
    ran, sent = [], []
    worker.deliver(con, sent.append, {'merge_pr': lambda p: ran.append(1) or 'x'})
    assert ran == [] and sent[0]['action_result'].startswith('not run')
    assert store.get(con, y)['action']['hook'] == 'd1'


def test_events_survive_a_crash_before_delivery(con):
    cid = mk(con)
    store.answer(con, cid, store.get(con, cid)['hash'], [1], '', 'me')
    worker.run_actions(con)                       # queued, then "crash" before delivering
    sent = []
    worker.deliver(con, sent.append)
    worker.deliver(con, sent.append)
    assert len(sent) == 1 and sent[0]['event'].startswith('answer:')


def test_ingest_same_request_id_same_card(con, tmp_path):
    req = {'kind': 'one', 'question': 'q', 'options': ['1', '2'], 'created_by': 'bot'}
    assert store.create(con, req, req_id='r1') == store.create(con, req, req_id='r1')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / '000.json').mkdir()                  # a directory must not stop the others
    (inbox / 'r1.json').write_text(json.dumps(req), encoding='utf-8')
    assert worker.ingest(con, inbox) == 1
    assert json.loads((tmp_path / 'made' / 'r1.json').read_text())['card'] == 'K-0001'
    assert con.execute('SELECT COUNT(*) FROM cards').fetchone()[0] == 1


def test_post_needs_page_header(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    monkeypatch.setattr(store, 'DATA', tmp_path)
    monkeypatch.setattr(server, 'CFG', config.Config(auth_mode='token', tokens={'k-123': 'p'}))
    con = store.connect()
    cid = store.create(con, {'kind': 'one', 'question': 'q', 'options': ['a', 'b'], 'created_by': 'x'})
    h = store.get(con, cid)['hash']
    con.close()
    srv = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{srv.server_address[1]}/api/cards/{cid}/answer'

    def post(headers):
        req = urllib.request.Request(url, method='POST', data=json.dumps({'hash': h, 'pick': [1]}).encode(),
                                     headers={'Authorization': 'Bearer k-123', **headers})
        try:
            return urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as e:
            return e.code
    try:
        assert post({'Content-Type': 'text/plain'}) == 403                         # what a cross-site form can send
        assert post({'Content-Type': 'application/json'}) == 403
        assert post({'Content-Type': 'application/json', 'X-Review-Deck': '1'}) == 200
    finally:
        srv.shutdown()


def test_request_id_kept_for_identical_reask_and_before_validation(con, monkeypatch):
    req = {'kind': 'yesno', 'question': 'q', 'created_by': 'bot', 'topic': 't', 'action': ACT}
    a = store.create(con, req, req_id='a')
    assert store.create(con, req, req_id='b') == a
    store.answer(con, a, store.get(con, a)['hash'], ['no'], '', 'me')
    monkeypatch.setattr(store, 'ACTION_HOOKS', {})                  # action removed from config before the retry
    assert store.create(con, req, req_id='b') == a


def test_huge_due_hours_is_rejected_not_stuck(con, tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'a.json').write_text('{"kind": "one", "question": "q", "options": ["1", "2"], "created_by": "b", "due_hours": 1' + '0' * 309 + '}',
                                  encoding='utf-8')
    (inbox / 'b.json').write_text(json.dumps({'kind': 'one', 'question': 'q2', 'options': ['1', '2'], 'created_by': 'b'}), encoding='utf-8')
    assert worker.ingest(con, inbox) == 1
    assert 'error' in json.loads((tmp_path / 'made' / 'a.json').read_text())


def test_reask_after_cancel_window_keeps_the_yes(con):
    t0 = time.time()
    a = mk(con, kind='yesno', options=[], send=True, topic='mail', action=ACT)
    store.answer(con, a, store.get(con, a)['hash'], ['yes'], '', 'me', now=t0)
    store.create(con, {'kind': 'yesno', 'question': 'changed', 'created_by': 'agent', 'topic': 'mail', 'send': True},
                 now=t0 + store.SEND_GRACE + 1)
    assert store.get(con, a)['status'] == 'answered'
    ran = []
    worker.deliver(con, lambda p: None, {'merge_pr': lambda p: ran.append(1) or 'ok'})
    assert ran == [1]


def test_ingest_publish_failure_keeps_success(con, tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'r.json').write_text(json.dumps({'kind': 'one', 'question': 'q', 'options': ['1', '2'], 'created_by': 'b'}), encoding='utf-8')
    real = worker._write_atomic
    worker._first_seen(inbox, 'r')                        # first-seen saved before the disk goes bad
    monkeypatch.setattr(worker, '_write_atomic', lambda *a: (_ for _ in ()).throw(OSError('disk')))
    assert worker.ingest(con, inbox) == 0
    assert (inbox / 'r.json').exists() and not (tmp_path / 'made' / 'r.json').exists()
    monkeypatch.setattr(worker, '_write_atomic', real)
    assert worker.ingest(con, inbox) == 1
    assert json.loads((tmp_path / 'made' / 'r.json').read_text())['card'] == 'K-0001'
    assert con.execute('SELECT COUNT(*) FROM cards').fetchone()[0] == 1


def test_answer_refused_when_action_command_changed(con, monkeypatch):
    y = mk(con, kind='yesno', options=[], action=ACT)
    monkeypatch.setattr(store, 'ACTION_HOOKS', {'merge_pr': 'd2'})
    with pytest.raises(store.Refused):
        store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    store.finalize_due(con, now=time.time() + store.SEND_GRACE + 1)   # actions always get the undo window


def test_lone_surrogate_refused(con):
    cid = mk(con)
    with pytest.raises(store.Refused):
        store.answer(con, cid, store.get(con, cid)['hash'], [1], 'bad \ud800', 'me')
    with pytest.raises(ValueError):
        mk(con, question='bad \ud800')


def test_identical_resubmit_keeps_pending_yes(con):
    a = mk(con, kind='yesno', options=[], send=True, topic='m')
    store.answer(con, a, store.get(con, a)['hash'], ['yes'], '', 'me')
    assert mk(con, kind='yesno', options=[], send=True, topic='m') == a
    assert store.open_cards(con)[0]['pending']


def test_action_card_always_has_undo_window(con):
    y = mk(con, kind='yesno', options=[], action=ACT)
    assert store.get(con, y)['send'] is True
    r = store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')
    assert r['state'] == 'pending'
    store.cancel(con, y, r['answer_id'], 'me')
    ran = []
    worker.deliver(con, lambda p: None, {'merge_pr': lambda p: ran.append(1) or 'x'})
    assert ran == []


def test_config_guards(tmp_path, monkeypatch):
    for k in ('DATA', 'SEND_GRACE', 'ACTION_GRACE', 'ACTION_HOOKS'):
        monkeypatch.setattr(store, k, getattr(store, k))   # load() changes these; put them back after
    def load(raw):
        (tmp_path / 'c.json').write_text(json.dumps(raw), encoding='utf-8')
        return config.load(tmp_path / 'c.json')
    with pytest.raises(ValueError):
        load({'host': '0.0.0.0', 'auth': {'users': ['me@example.com']}})
    with pytest.raises(ValueError):
        load({'send_grace_seconds': 0, 'auth': {'users': ['me@example.com']}})
    with pytest.raises(ValueError):
        load({'action_grace_seconds': 5, 'auth': {'users': ['me@example.com']}})
    assert load({'action_grace_seconds': 45, 'auth': {'users': ['me@example.com']}}).action_grace_seconds == 45 and store.ACTION_GRACE == 45
    cfg = load({'auth': {'users': ['me@example.com']}, 'hooks': {'actions': {'a': [sys.executable, 'x.py']}}})
    assert cfg.hook_dir == tmp_path.resolve()
    d1 = store.ACTION_HOOKS['a']
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'c.json').write_text(json.dumps({'auth': {'users': ['me@example.com']}, 'hooks': {'actions': {'a': [sys.executable, 'x.py']}}}),
                                             encoding='utf-8')
    config.load(tmp_path / 'sub' / 'c.json')
    assert store.ACTION_HOOKS['a'] != d1               # same command from another folder is a different command


def test_action_grace_30_mail_keeps_60(con):
    t0 = 1000.0
    y = mk(con, kind='yesno', options=[], action=ACT)
    s = mk(con, kind='yesno', options=[], send=True, question='mail')
    con.execute('UPDATE cards SET due_at = ?', (t0 + 99999,))
    assert store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me', now=t0)['left'] == 30
    assert store.answer(con, s, store.get(con, s)['hash'], ['yes'], '', 'me', now=t0)['left'] == 60
    assert store.finalize_due(con, now=t0 + 29) == []
    assert store.finalize_due(con, now=t0 + 30) == [y]           # the server's clock: nobody needs the page open
    assert store.finalize_due(con, now=t0 + 59) == []
    assert store.finalize_due(con, now=t0 + 60) == [s]


def test_recently_final_lists_only_waited_answers(con):
    t0 = 1000.0
    y = mk(con, kind='yesno', options=[], action=ACT)
    n = mk(con, kind='yesno', options=[], question='plain')
    con.execute('UPDATE cards SET due_at = ?', (t0 + 99999,))
    ay = store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me', now=t0)['answer_id']
    store.answer(con, n, store.get(con, n)['hash'], ['yes'], '', 'me', now=t0)
    assert store.recently_final(con, now=t0 + 10) == []
    store.finalize_due(con, now=t0 + 31)
    assert store.recently_final(con, now=t0 + 31) == [ay]          # "done" for the Yes that waited, not for the plain answer
    assert store.recently_final(con, now=t0 + 30 + 121) == []


def test_api_cards_reports_final(con, monkeypatch):
    y = mk(con, kind='yesno', options=[], action=ACT)
    aid = store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me')['answer_id']
    assert store.open_cards(con)[0]['pending']['answer_id'] == aid
    store.finalize_due(con, now=time.time() + store.ACTION_GRACE)
    assert store.open_cards(con) == [] and store.recently_final(con, now=time.time() + store.ACTION_GRACE) == [aid]


def test_hook_must_be_list_of_strings(tmp_path, monkeypatch):
    for k in ('DATA', 'SEND_GRACE', 'ACTION_GRACE', 'ACTION_HOOKS'):
        monkeypatch.setattr(store, k, getattr(store, k))
    (tmp_path / 'c.json').write_text(json.dumps({'auth': {'users': ['u']}, 'hooks': {'actions': {'a': 'py'}}}), encoding='utf-8')
    with pytest.raises(ValueError):
        config.load(tmp_path / 'c.json')


def test_busy_inbox_blocks_finalize(con, monkeypatch):
    cid = mk(con, kind='yesno', options=[], send=True)
    store.answer(con, cid, store.get(con, cid)['hash'], ['yes'], '', 'me', now=1000.0)
    monkeypatch.setattr(worker, 'ingest', lambda c: (_ for _ in ()).throw(sqlite3.OperationalError('locked')))
    worker.tick(con, lambda p: None)
    assert store.open_cards(con, now=1001.0)[0]['pending']


def test_hook_program_pinned_and_missing_refused(tmp_path, monkeypatch):
    for k in ('DATA', 'SEND_GRACE', 'ACTION_GRACE', 'ACTION_HOOKS'):
        monkeypatch.setattr(store, k, getattr(store, k))
    (tmp_path / 'c.json').write_text(json.dumps({'auth': {'users': ['u']}, 'hooks': {'actions': {'a': ['no-such-program-xyz']}}}),
                                     encoding='utf-8')
    with pytest.raises(ValueError):
        config.load(tmp_path / 'c.json')
    (tmp_path / 'c.json').write_text(json.dumps({'auth': {'users': ['u']}, 'hooks': {'actions': {'a': [Path(sys.executable).name]}}}),
                                     encoding='utf-8')
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent))
    cfg = config.load(tmp_path / 'c.json')
    assert Path(cfg.action_hooks['a'][0]).is_absolute()


def test_first_seen_survives_retry(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    a = worker._first_seen(inbox, 'r')
    time.sleep(0.01)
    assert worker._first_seen(inbox, 'r') == a
    worker._forget_seen(inbox, 'r')
    assert worker._first_seen(inbox, 'r') > a


def test_public_shows_action_type(con):
    y = mk(con, kind='yesno', options=[], action=ACT)
    assert server.public(store.get(con, y))['action_type'] == 'merge_pr'


def test_users_must_be_a_list(tmp_path, monkeypatch):
    for k in ('DATA', 'SEND_GRACE', 'ACTION_GRACE', 'ACTION_HOOKS'):
        monkeypatch.setattr(store, k, getattr(store, k))
    (tmp_path / 'c.json').write_text(json.dumps({'auth': {'users': 'alice'}}), encoding='utf-8')
    with pytest.raises(ValueError):
        config.load(tmp_path / 'c.json')


def test_reask_finalizes_only_its_own_topic(con):
    t0 = 1000.0
    a = store.create(con, {'kind': 'yesno', 'question': 'a', 'created_by': 'x', 'topic': 'A', 'send': True}, now=t0)
    b = store.create(con, {'kind': 'yesno', 'question': 'b', 'created_by': 'x', 'topic': 'B', 'send': True}, now=t0)
    store.answer(con, a, store.get(con, a)['hash'], ['yes'], '', 'me', now=t0)
    store.answer(con, b, store.get(con, b)['hash'], ['yes'], '', 'me', now=t0)
    store.create(con, {'kind': 'yesno', 'question': 'c', 'created_by': 'x', 'topic': 'A'}, now=t0 + 100)
    assert store.get(con, a)['status'] == 'answered'
    assert store.get(con, b)['status'] == 'open'           # B is not touched by a re-ask on A
    store.create(con, {'kind': 'yesno', 'question': 'b2', 'created_by': 'x', 'topic': 'B'}, now=t0 + 30)
    assert store.get(con, b)['status'] == 'closed'         # B's re-ask came inside B's window: B's YES is dropped


def test_inbox_in_first_seen_order(con, tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (tmp_path / 'seen').mkdir()
    (tmp_path / 'seen' / 'z.txt').write_text('100.0')
    (tmp_path / 'seen' / 'a.txt').write_text('200.0')
    for name, q in (('z', 'first'), ('a', 'second')):
        (inbox / f'{name}.json').write_text(json.dumps({'kind': 'one', 'question': q, 'options': ['1', '2'], 'created_by': 'b'}),
                                            encoding='utf-8')
    worker.ingest(con, inbox)
    assert store.get(con, 'K-0001')['question'] == 'first'


def test_unsaved_first_seen_stops_the_tick(con, tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'r.json').write_text(json.dumps({'kind': 'one', 'question': 'q', 'options': ['1', '2'], 'created_by': 'b'}), encoding='utf-8')
    monkeypatch.setattr(worker, '_write_atomic', lambda *a: (_ for _ in ()).throw(OSError('disk')))
    with pytest.raises(sqlite3.OperationalError):
        worker.ingest(con, inbox)
    assert con.execute('SELECT COUNT(*) FROM cards').fetchone()[0] == 0


def test_first_seen_kept_in_memory_when_disk_fails(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    monkeypatch.setattr(worker, '_write_atomic', lambda *a: (_ for _ in ()).throw(OSError('disk')))
    with pytest.raises(sqlite3.OperationalError):
        worker._first_seen(inbox, 'm')
    first = worker._SEEN_MEM['m']
    time.sleep(0.01)
    monkeypatch.undo()
    assert worker._first_seen(inbox, 'm') == first
    worker._forget_seen(inbox, 'm')


def test_single_instance(tmp_path):
    import subprocess
    code = ('import sys,time; sys.path.insert(0, %r); from review_deck import server; from pathlib import Path; '
            'server.single_instance(Path(%r)); print("ok", flush=True); time.sleep(5)') % (str(Path(__file__).resolve().parents[1]), str(tmp_path))
    p1 = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
    assert p1.stdout.readline().strip() == 'ok'
    p2 = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=20)
    p1.kill()
    assert p2.returncode != 0 and 'already using' in p2.stderr


def _png(color=b'\xff\x00\x00'):
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00' + color)) + chunk(b'IEND', b''))


PNG = _png()


def put_image(name, data=PNG):
    p = store.DATA / 'images' / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_images_are_checked_and_hashed_into_the_card(con):
    put_image('pr1/top-desktop-before.png')
    put_image('pr1/top-desktop-after.png', _png(b'\x00\x00\xff'))
    ims = [{'file': 'pr1/top-desktop-before.png', 'view': 'desktop', 'side': 'before', 'label': '/'},
           {'file': 'pr1/top-desktop-after.png', 'view': 'desktop', 'side': 'after', 'label': '/'}]
    cid = mk(con, kind='yesno', options=[], images=ims)
    c = store.get(con, cid)
    assert [im['side'] for im in c['images']] == ['before', 'after'] and len(c['images'][0]['sha']) == 64
    assert store.image(c, 2) == (_png(b'\x00\x00\xff'), 'image/png')
    with pytest.raises(store.Refused):
        store.image(c, 3)
    # same text but another picture is a different card
    assert store.card_hash({**store.validate({'kind': 'yesno', 'question': 'どれ？', 'created_by': 'agent', 'reply_to': REPLY})}) != c['hash']
    for bad in ([{'file': '../k.db'}], [{'file': '/etc/passwd.png'}], [{'file': 'pr1/x.gif'}], [{'file': 'nope.png'}],
                [{'file': 'pr1/top-desktop-before.png', 'view': 'tv'}], [{'file': 'pr1/top-desktop-before.png', 'side': 'middle'}],
                [{'file': 'a/../pr1/top-desktop-before.png'}], [{'file': 'C:/x.png'}], 'x.png',
                [{'file': 'pr1/top-desktop-before.png'}] * 13):
        with pytest.raises(ValueError):
            mk(con, kind='yesno', options=[], images=bad)


def test_cards_without_images_keep_their_hash(con):
    req = {'kind': 'yesno', 'question': 'q', 'created_by': 'bot', 'reply_to': {}}
    old = store.card_hash({k: store.validate(req)[k] for k in ('kind', 'question', 'detail', 'lines', 'options', 'send',
                                                                'created_by', 'reply_to', 'action')})
    assert store.card_hash(store.validate(req)) == old


def test_changed_or_too_big_image_is_not_served(con, monkeypatch):
    p = put_image('a.png')
    cid = mk(con, kind='yesno', options=[], images=[{'file': 'a.png'}])
    c = store.get(con, cid)
    p.write_bytes(_png(b'\x00\xff\x00'))
    with pytest.raises(store.Refused, match='changed'):
        store.image(c, 1)
    p.unlink()
    with pytest.raises(store.Refused, match='gone'):
        store.image(c, 1)
    monkeypatch.setattr(store, 'MAX_IMAGE_BYTES', 10)
    put_image('big.png')
    with pytest.raises(ValueError, match='larger'):
        mk(con, kind='yesno', options=[], images=[{'file': 'big.png'}])


def test_images_folder_must_stay_inside_data(con, tmp_path):
    import os
    outside = tmp_path.parent / (tmp_path.name + '-outside')
    outside.mkdir()
    (outside / 'a.png').write_bytes(PNG)
    try:
        os.symlink(outside, tmp_path / 'images', target_is_directory=True)
    except OSError:
        pytest.skip('symlinks not allowed here')
    with pytest.raises(ValueError, match='real folder'):
        mk(con, kind='yesno', options=[], images=[{'file': 'a.png'}])
    (tmp_path / 'images').unlink()
    (tmp_path / 'other').mkdir()
    (tmp_path / 'other' / 'a.png').write_bytes(PNG)
    os.symlink(tmp_path / 'other', tmp_path / 'images', target_is_directory=True)   # a link inside the data folder too
    with pytest.raises(ValueError, match='real folder'):
        mk(con, kind='yesno', options=[], images=[{'file': 'a.png'}])


def test_old_database_gets_the_images_column(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DATA', tmp_path)
    db = tmp_path / 'old.db'
    old = sqlite3.connect(db)
    old.executescript(store.SCHEMA.replace(", images_json TEXT NOT NULL DEFAULT '[]'", ''))
    old.execute("""INSERT INTO cards (id, seq, kind, question, created_by, reply_json, hash, due_at, created_at)
                   VALUES ('K-0001', 1, 'yesno', 'q', 'b', '{}', 'h', ?, ?)""", (time.time() + 99, time.time()))
    old.commit()
    old.close()
    con = store.connect(db)
    try:
        assert store.get(con, 'K-0001')['images'] == []
        assert store.connect(db).execute('SELECT images_json FROM cards').fetchone()[0] == '[]'   # second open: no error
    finally:
        con.close()


def test_image_endpoint_needs_permission_and_hides_file_names(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    monkeypatch.setattr(store, 'DATA', tmp_path)
    monkeypatch.setattr(server, 'CFG', config.Config(auth_mode='token', tokens={'k-123': 'p'}))
    put_image('shots/p.png')
    con = store.connect()
    cid = store.create(con, {'kind': 'yesno', 'question': 'q', 'created_by': 'x',
                             'images': [{'file': 'shots/p.png', 'view': 'phone', 'side': 'after', 'label': '/plan'}]})
    con.close()
    srv = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_address[1]}'

    def get(path, key='k-123'):
        req = urllib.request.Request(base + path, headers={'Authorization': f'Bearer {key}'} if key else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers.get('Content-Type'), r.read()
        except urllib.error.HTTPError as e:
            return e.code, None, b''
    try:
        assert get(f'/api/cards/{cid}/images/1', key=None)[0] == 401
        assert get(f'/api/cards/{cid}/images/1', key='wrong')[0] == 401
        assert get(f'/api/cards/{cid}/images/1') == (200, 'image/png', PNG)
        assert get(f'/api/cards/{cid}/images/2')[0] == 404
        assert get('/api/cards/K-9999/images/1')[0] == 404
        status, _, body = get('/api/cards')
        card = json.loads(body)['cards'][0]
        assert card['images'] == [{'label': '/plan', 'view': 'phone', 'side': 'after', 'ok': True}]
        assert b'shots/p.png' not in body and b'sha' not in body
        (tmp_path / 'images' / 'shots' / 'p.png').write_bytes(b'other')
        assert get(f'/api/cards/{cid}/images/1')[0] == 409
    finally:
        srv.shutdown()


def test_ask_cli_passes_images(tmp_path, monkeypatch):
    from review_deck import ask
    got = {}
    monkeypatch.setattr(ask, 'put', lambda req, data=None: got.update(req) or 'K-0001')
    ask.main(['--by', 'b', '--kind', 'yesno', '--question', 'q',
              '--image', 'file=s/a.png,view=desktop,side=before,label=/', '--image', 'file=s/b.png'])
    assert got['images'] == [{'file': 's/a.png', 'view': 'desktop', 'side': 'before', 'label': '/'}, {'file': 's/b.png'}]


def test_image_contents_must_match_the_name(con):
    put_image('fake.png', b'just text')
    put_image('jpeg.png', b'\xff\xd8\xff\xe0' + b'0' * 20 + b'\xff\xd9')
    put_image('head.png', b'\x89PNG\r\n\x1a\n' + b'0' * 32)       # signature only, no image inside
    body = b'WEBPVP8 ' + b'\x00' * 22
    put_image('ok.webp', b'RIFF' + len(body).to_bytes(4, 'little') + body)
    put_image('head.webp', b'RIFF\x00\x00\x00\x00WEBPVP8 ')          # header only
    for name in ('fake.png', 'jpeg.png', 'head.png'):
        with pytest.raises(ValueError, match='not a PNG'):
            mk(con, kind='yesno', options=[], images=[{'file': name}])
    with pytest.raises(ValueError, match='not a PNG'):
        mk(con, kind='yesno', options=[], images=[{'file': 'head.webp'}])
    cid = mk(con, kind='yesno', options=[], images=[{'file': 'ok.webp'}])
    assert store.image(store.get(con, cid), 1)[1] == 'image/webp'


def test_answer_is_refused_when_an_image_changed(con):
    p = put_image('a.png')
    cid = mk(con, kind='yesno', options=[], images=[{'file': 'a.png'}])
    c = store.get(con, cid)
    assert store.image_current(c['images'][0])
    p.write_bytes(_png(b'\x00\xff\x00'))
    assert not store.image_current(c['images'][0])
    with pytest.raises(store.Refused, match='image'):
        store.answer(con, cid, c['hash'], ['yes'], '', 'me')
    p.write_bytes(PNG)                                   # put back exactly what was asked: answering works again
    assert store.answer(con, cid, c['hash'], ['yes'], '', 'me')['state'] == 'final'


def test_undo_after_card_due_gives_time_to_reanswer(con):
    t0 = 1000.0
    y = mk(con, kind='yesno', options=[], action=ACT)
    con.execute('UPDATE cards SET due_at = ?', (t0 + 5,))
    aid = store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me', now=t0)['answer_id']
    store.cancel(con, y, aid, 'me', now=t0 + 20)                   # the card's own due time passed while waiting
    assert [c['id'] for c in store.open_cards(con, now=t0 + 21)] == [y]


def test_late_finalize_is_still_reported(con):
    t0 = 1000.0
    y = mk(con, kind='yesno', options=[], action=ACT)
    con.execute('UPDATE cards SET due_at = ?', (t0 + 99999,))
    aid = store.answer(con, y, store.get(con, y)['hash'], ['yes'], '', 'me', now=t0)['answer_id']
    store.finalize_due(con, now=t0 + 500)                         # the server was down: finalized long after the plan
    assert store.recently_final(con, now=t0 + 510) == [aid]
