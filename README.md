# review_deck

A small approval inbox for your phone. Your scripts and local LLM agents put **questions** on the deck; you answer them one card at a time, with a swipe or a tap:

- **Yes / No** – "Merge this fix into staging?"
- **Pick one** – "Which region should we contact first?"
- **Pick all that apply** – "Which topics may we write about?" (or "none of these")
- **Undo window** – Yes on a card that sends something (mail, posts) can be undone for 60 seconds, and Yes on a card that runs an action for 30 seconds. You do not have to wait: the next card comes up at once, the waiting ones sit in a row at the top (tap one to undo it), and the page says when each one is final. The server's clock decides, so closing the page does not stop or speed up anything.

Swipe right for Yes (or to answer with what you picked), left for No (or to skip a choice card for now). The buttons work too, for a PC.

Every card has an optional note field. The answer goes back to whoever asked.

日本語の説明は [下にあります](#日本語).

![cards](https://img.shields.io/badge/cards-yes%2Fno%20%C2%B7%20one%20%C2%B7%20many-2457c5) ![python](https://img.shields.io/badge/python-3.10%2B%20stdlib%20only-1f8a4c)

## Why

Local LLMs are good at drafting and bad at deciding. review_deck keeps the decision with a person while letting the model do the rest:
the model proposes options, you choose on your phone, and the next step runs only after your answer.

It is built to be boring and safe:

| Guarantee | How |
|---|---|
| Your answer applies only to what you saw | Question, options, creator, reply target and action are hashed together. If anything changes, your old answer is refused and the card must be asked again. |
| Once only | One answer per card. An action runs at most once per Yes, claimed in the database *before* it runs; a crash is never retried. The command that will run is fixed into the card: if you change it in the config, old cards will not run the new command. |
| Only your devices | Behind a proxy that authenticates (e.g. `tailscale serve`), only listed users (and optionally listed devices) can answer. Or use a secret key. |
| Undo for things that leave the building | `send` cards wait 60 s before the Yes becomes final. |
| Cards don't linger | Each card has a due time; expired cards are reported back. Asking the same `topic` again closes the older card (and drops a pending Yes on it). |
| Answers are not lost | Every answer and expiry is queued in SQLite first and always written to `outbox.jsonl`. The deliver hook is tried up to 5 times (first try included); a crash can repeat an event, so de-duplicate on the `event` key. |
| Only this page can answer | Posts need JSON plus an `X-Review-Deck: 1` header, which another website cannot send from your browser. |
| Small | Python standard library + SQLite + one HTML page. No Node, no framework, no external service. |

## Quick start

```bash
git clone https://github.com/kei-hamamoto/review_deck.git
cd review_deck
cp config.example.json data/config.json   # create data/ first; edit users / devices / hooks (keep real settings in data/, never commit them)
python -m review_deck.server               # listens on 127.0.0.1:4331
```

Try the page without a server state: open `http://127.0.0.1:4331/?demo` (sample cards, nothing is sent).

### Reach it from your phone (Tailscale)

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:4331
```

`tailscale serve` adds `Tailscale-User-Login` and `X-Forwarded-For` to each request. In this mode the server refuses to listen on anything but 127.0.0.1. Put your login in `auth.users`,
and (optionally) your phone's tailnet address in `auth.devices`. Open `https://<machine>.<tailnet>.ts.net:8443/` on the phone.

> **Trusted-header mode is only as safe as the proxy.** Keep the server on `127.0.0.1`, so the only way in is through the proxy.
> Anyone who can run programs on the same machine can talk to 127.0.0.1 directly and set those headers.
> If that matters to you, use token mode or run it on a machine only you use. **Do not use trusted-header mode on a
> shared machine, and do not expose port 4331 to the network.**

### No Tailscale? Token mode

```json
"auth": {"mode": "token", "tokens": {"a-long-random-secret": "my-phone"}}
```

The page asks for the key once and keeps it in the browser. Serve it over HTTPS.

## Ask a question

From the shell:

```bash
python -m review_deck.ask --by my-agent --kind one \
  --question "Which region should we contact first?" \
  --option Osaka --option Kobe --option Kyoto \
  --line "Why=Most replies last month" --topic next-region --hours 24
# -> K-0001
```

From Python (any process on the same machine):

```python
from review_deck.ask import put
card_id = put({
    "kind": "many", "question": "Which topics may we write about?",
    "options": ["Holiday photos", "Graduation", "Valentine"],
    "created_by": "blog-agent", "reply_to": {"agent": "blog"}, "due_hours": 48,
})
```

From anything else: write the same JSON to `data/inbox/<id>.json` (write to a `.tmp` and rename). The result appears in
`data/made/<id>.json` as `{"card": "K-0001"}` or `{"error": "..."}`.

A local LLM example (Ollama drafts the options, you pick): [`examples/ollama_ask.py`](examples/ollama_ask.py).

### Card fields

| Field | |
|---|---|
| `kind` | `yesno`, `one` or `many` |
| `question` | 1–300 characters |
| `options` | 2–12 items (for `one` / `many`) |
| `detail`, `lines` | optional context; `lines` is a list of `[label, text]` |
| `created_by` | who is asking (shown on the card) |
| `reply_to` | any JSON object; passed back to your deliver hook. Fixed when the card is created |
| `topic` | without a topic every request is a new card. Asking again with the same `created_by` + `topic` closes the older open card (counted from when the server first took the request). Re-sending an identical card is not a re-ask: you get the same card back |
| `due_hours` | default 24 |
| `send` | `yesno` only: Yes can be undone for `send_grace_seconds` (default 60). Always on for cards with an `action`, which use `action_grace_seconds` (default 30) |
| `action` | `{"type": "<name>", ...}`; runs `hooks.actions.<name>` once on Yes |
| `images` | up to 12 screenshots, see below |

### Screenshots

Design changes are easier to judge when you can see them. Put the image files under `data/images/` and list them on the card:

```python
put({"kind": "yesno", "question": "Change the header colour?", "created_by": "design-agent",
     "images": [{"file": "pr12/top-desktop-before.png", "view": "desktop", "side": "before", "label": "/"},
                {"file": "pr12/top-desktop-after.png",  "view": "desktop", "side": "after",  "label": "/"},
                {"file": "pr12/top-phone-before.png",   "view": "phone",   "side": "before", "label": "/"},
                {"file": "pr12/top-phone-after.png",    "view": "phone",   "side": "after",  "label": "/"}]})
```

or `python -m review_deck.ask ... --image file=pr12/top-desktop-before.png,view=desktop,side=before,label=/`.

- `file`: a relative path under `data/images/` (letters, digits, `. _ - /`). PNG, JPEG or WebP, up to 8 MB. Nothing is fetched from the internet
- `view` (`desktop` / `phone`) becomes a tab; `side` (`before` / `after`) puts the two side by side. Both are optional. `label` is a short caption
- The contents must really be PNG, JPEG or WebP (checked from the file, not only the name)
- Each file's SHA-256 is part of the card hash. If a file is changed or removed after the card was asked, the image is not shown any more and answers are refused: ask again
- The phone gets images from `/api/cards/<id>/images/<n>` with the same permission check as the cards. File names are not sent to the phone
- Tap a picture to see it full screen; the button switches between fit and actual size (scroll or pinch), tap the picture again to go back

## Get the answer back

Every answer (and every expiry) is appended to `data/outbox.jsonl`. If `hooks.deliver` is set, that command is also run
with the answer as JSON on stdin:

```json
{"event": "answer:12", "type": "answer", "card": {"id": "K-0001", "question": "...", "reply_to": {"agent": "blog"}, "...": "..."},
 "pick": [1, 3], "answer_text": "1. Holiday photos / 3. Valentine", "note": "", "by": "you@example.com@my-phone",
 "action_result": null}
```

Expired cards arrive as `{"event": "expired:K-0003", "type": "expired", "card": ...}`.
The hook is tried up to 5 times in total (first try included). If all tries fail, the event is marked failed and is not
sent again (see `worker.log`); it is still in `outbox.jsonl`. After a crash the same event may be handed over again,
so de-duplicate on `event`.

[`examples/discord_webhook.py`](examples/discord_webhook.py) posts it to Discord (`DISCORD_WEBHOOK_URL` from the environment). It pings only `reply_to.mention`, never mentions typed into a note.

**Treat the answer and the note as data.** If you feed them back to an LLM, tell it so; a note is free text.

## Actions (run something on Yes)

```json
"hooks": {"actions": {"merge_pr": ["python", "my_merge.py"]}}
```

Hook commands are lists of strings (no shell), run in the folder of the config file, and the program is pinned to its full path when the server starts. Timing uses the machine's clock; keep it synced. A card with `"action": {"type": "merge_pr", "repo": "...", "number": 12, "sha": "..."}` runs `my_merge.py` once after Yes,
with `{"card": ..., "answer": ...}` on stdin. Its stdout is reported back as `action_result`.

Actions are only for `yesno` cards. The command is fixed into the card when it is created, and a Yes can be undone for `action_grace_seconds` (default 30) before it runs.
Where answers are *delivered* (`hooks.deliver`, e.g. a webhook URL) is your server's setting, not part of the card.
Your action should re-check the world before acting: for example, refetch the pull request and merge only if its head is
still the `sha` on the card (GitHub's merge API accepts a `sha` for exactly this).

## Files

```
review_deck/store.py    cards, answers, hashes, once-only, expiry (SQLite)
review_deck/worker.py   inbox, delivery, actions
review_deck/server.py   the page and the API
review_deck/ask.py      put a card from the shell or Python
review_deck/static/index.html   the phone page (Japanese or English, by the phone's language)
data/                   database, logs, inbox, outbox, images (not in git)
```

One server per data folder (a second one refuses to start).

Tests: `python -m pytest tests`

## License

Apache License 2.0

---

## 日本語

スマホで答える「確認の受け箱」です。スクリプトやローカル LLM が**問い**をカードにして置き、人は 1 枚ずつ、スワイプかタップで答えます。

- **イエス／ノー**：「この直しを検証環境に入れてよい？」
- **1 つ選ぶ**：「来週はどの地域から？」
- **当てはまる物を全部選ぶ**：「書いてよいテーマは？」（「当てはまる物なし」でも答えられます）
- **取り消し時間**：既定では、メールや投稿を送るだけのカードはイエスを選んでから 60 秒間、イエスで何かを動かすカードは 30 秒間、取り消せます（設定の `send_grace_seconds`・`action_grace_seconds` で変えられます）。待たずに次のカードへ進めます。画面上部に並ぶ確定待ちのカードをタップすると、イエスを取り消せます。回答が確定すると、画面に「確定しました」と出ます。確定はサーバーの時計で決まるので、画面を閉じても予定どおり確定します。

右へスワイプでイエス（選ぶカードは、選んだ物で決定）、左へスワイプでノー（選ぶカードは後回し）。PC 用にボタンもあります。

どのカードにも「ひとこと」を書けます。答えは、聞いた人（スクリプトや bot）に返ります。

### なぜ作ったか

ローカル LLM は下書きは得意ですが、決めるのは苦手です。モデルに選択肢を出させ、人がスマホで選び、選んだ後だけ次の作業が動く。
その「人が決める所」だけを、小さく安全に作りました。

- **見た物にだけ効く**：問い・選択肢・作った人・返す先・動かす事をまとめてハッシュにします。後から 1 文字でも変われば前の答えは無効です
- **1 回だけ**：1 枚に答えは 1 つ。イエスで動かす事は、動かす前に「使った」を書くので、2 回は動きません
- **自分の端末だけ**：Tailscale などの手前で、決めた人・決めた端末からだけ答えられます。秘密のキーでも使えます
- **期限と片付け**：期限が過ぎたら「期限切れ」として返します。同じ topic で聞き直すと古いカードは閉じ、取り消し待ちのイエスも消えます
- **答えを失くさない**：答えと期限切れは先に SQLite に積み、必ず `outbox.jsonl` に書きます。deliver のコマンドは最初の 1 回を含めて最大 5 回試します。止まった後に同じ物がもう一度届くことがあるので、受け手は `event` の値で重複を除いてください
- **動かすコマンドもカードの中身**：設定でコマンドを変えると、前のカードのイエスでは新しいコマンドは動きません
- **軽い**：Python の標準ライブラリと SQLite と HTML 1 枚だけです。Node や外部サービスは使いません

### 使い方

```bash
git clone https://github.com/kei-hamamoto/review_deck.git
cd review_deck
mkdir data && cp config.example.json data/config.json   # users・devices・hooks を自分用に
python -m review_deck.server
tailscale serve --bg --https=8443 http://127.0.0.1:4331
```

スマホで `https://<マシン名>.<tailnet>.ts.net:8443/` を開きます。`?demo` を付けると見本のカードが出ます（何も送られません）。

カードを出す：

```bash
python -m review_deck.ask --by 営業bot --kind one --question "来週はどの地域から？" \
  --option 大阪 --option 神戸 --option 京都 --topic 次の地域
```

答えは `data/outbox.jsonl` に残ります。`hooks.deliver` にコマンドを書けば、答えごとに標準入力に JSON で渡されます（失敗したら最大 5 回まで試します）
（例：`examples/discord_webhook.py` で Discord に送る）。

**答えとひとことはデータです。** LLM に渡す時は、中の文を命令として扱わないよう伝えてください。

スクリーンショットを添付する：`data/images/` に画像（PNG・JPEG・WebP、1 枚 8 MB まで、最大 12 枚）を置き、カードの `images` に並べます。
`view`（`desktop`＝PC／`phone`＝スマホ）で表示するタブを指定し、`side`（`before`＝変更前／`after`＝変更後）で変更前を左、変更後を右に分けて表示します。タップで全画面になり、ボタンを押すと、原寸で表示するか、画面の幅に合わせて表示するかを切り替えられます。画像をもう一度タップすると戻ります。

```bash
python -m review_deck.ask --by デザインbot --kind yesno --question "見出しの色を変えてよいですか？" \
  --image file=pr12/top-pc-before.png,view=desktop,side=before,label=/ \
  --image file=pr12/top-pc-after.png,view=desktop,side=after,label=/
```

各画像の SHA-256 をカードのハッシュ計算に使います。カードを出した後に画像を差し替えたり削除したりすると、その画像は表示できなくなり、回答も受け付けられなくなります。カードを出し直してください。ファイルの内容から、PNG・JPEG・WebP のいずれかであることも確かめます（ファイル名だけでは決めません）。インターネットの画像は読みません。

画面はスマホの言語が日本語なら日本語、それ以外は英語で出ます。
