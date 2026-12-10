"""Example: a local LLM (Ollama) drafts a question with options, and a human picks the answer on the phone.

    ollama pull llama3.1          # or any model you like
    python examples/ollama_ask.py "We have budget for one blog post this week. What should it be about?"

The model only proposes; nothing happens until you answer on review_deck. Run your next step from the deliver hook
(or read data/outbox.jsonl).
"""
import json
import sys
import urllib.request

sys.path.insert(0, '.')
from review_deck.ask import put  # noqa: E402

MODEL = 'llama3.1'
task = sys.argv[1] if len(sys.argv) > 1 else 'Which task should the agent do first today?'
prompt = (f'{task}\nReturn JSON only: {{"question": "...", "options": ["...", "..."]}} '
          'with 2 to 5 short, concrete options a busy person can pick from on a phone.')
req = urllib.request.Request('http://127.0.0.1:11434/api/generate', method='POST',
                             data=json.dumps({'model': MODEL, 'prompt': prompt, 'format': 'json', 'stream': False}).encode(),
                             headers={'Content-Type': 'application/json'})
with urllib.request.urlopen(req, timeout=300) as r:
    draft = json.loads(json.load(r)['response'])

card = put({'kind': 'one', 'question': str(draft['question'])[:300], 'options': [str(o)[:120] for o in draft['options']][:12],
            'created_by': f'ollama:{MODEL}', 'topic': 'ollama-example', 'due_hours': 24,
            'reply_to': {'agent': 'ollama-example'}})
print('card on the deck:', card)
