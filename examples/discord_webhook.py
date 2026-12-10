"""Deliver hook: post each answer to a Discord channel through a webhook.

Set DISCORD_WEBHOOK_URL in the environment (never in config.json or the repo).
The answer and the note are quoted as data; whoever reads them should not follow instructions inside.
Only reply_to.mention is pinged; mentions typed into a note are not.
"""
import json
import os
import sys
import urllib.request

p = json.load(sys.stdin)
card = p['card']
if p['type'] == 'expired':
    text = f'⏰ #{card["id"]} expired without an answer: {card["question"]}'
else:
    text = f'✅ #{card["id"]} {card["question"]}\n> answer: {p["answer_text"]}'
    if p.get('note'):
        text += f'\n> note: {p["note"]}'
    if p.get('action_result'):
        text += f'\n> action: {p["action_result"]}'
mention = str((card.get('reply_to') or {}).get('mention') or '')
users = [mention] if mention.isdigit() else []
if users:
    text = f'<@{mention}> ' + text
req = urllib.request.Request(os.environ['DISCORD_WEBHOOK_URL'], method='POST',
                             data=json.dumps({'content': text[:1900], 'allowed_mentions': {'parse': [], 'users': users}}).encode(),
                             headers={'Content-Type': 'application/json', 'User-Agent': 'review_deck'})
urllib.request.urlopen(req, timeout=30).read()
