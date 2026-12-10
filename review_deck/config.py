"""Settings, read from a JSON file (default: <data dir>/config.json, or REVIEW_DECK_CONFIG).

Nothing personal lives in the code: who may answer, where answers go and what a YES may run are all set here.
See config.example.json.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import store


@dataclass
class Config:
    host: str = '127.0.0.1'
    port: int = 4331
    data_dir: Path = field(default_factory=lambda: store.DATA)
    send_grace_seconds: int = 60
    # auth.mode "trusted_header": a reverse proxy you trust (e.g. `tailscale serve`) adds the user and client address headers.
    # auth.mode "token": the phone sends a secret key (asked once, kept in the browser).
    auth_mode: str = 'trusted_header'
    user_header: str = 'Tailscale-User-Login'
    addr_header: str = 'X-Forwarded-For'
    users: list[str] = field(default_factory=list)          # exact login names allowed to answer
    devices: dict[str, str] = field(default_factory=dict)   # client address -> device name (empty = any device of an allowed user)
    tokens: dict[str, str] = field(default_factory=dict)    # secret -> name (token mode)
    deliver_hook: list[str] | None = None                   # command; gets the answer as JSON on stdin
    action_hooks: dict[str, list[str]] = field(default_factory=dict)  # action type -> command
    hook_timeout: int = 600


def load(path: str | Path | None = None) -> Config:
    data_dir = Path(os.environ.get('REVIEW_DECK_DATA', 'data')).resolve()
    path = Path(path or os.environ.get('REVIEW_DECK_CONFIG') or data_dir / 'config.json')
    raw = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    auth = raw.get('auth') or {}
    hooks = raw.get('hooks') or {}
    cfg = Config(
        host=raw.get('host', '127.0.0.1'), port=int(raw.get('port', 4331)),
        data_dir=Path(raw.get('data_dir') or data_dir).resolve(),
        send_grace_seconds=int(raw.get('send_grace_seconds', 60)),
        auth_mode=auth.get('mode', 'trusted_header'),
        user_header=auth.get('user_header', 'Tailscale-User-Login'), addr_header=auth.get('addr_header', 'X-Forwarded-For'),
        users=list(auth.get('users') or []), devices=dict(auth.get('devices') or {}), tokens=dict(auth.get('tokens') or {}),
        deliver_hook=hooks.get('deliver'), action_hooks=dict(hooks.get('actions') or {}),
        hook_timeout=int(hooks.get('timeout', 600)),
    )
    if cfg.auth_mode not in ('trusted_header', 'token'):
        raise ValueError('auth.mode must be "trusted_header" or "token"')
    if cfg.auth_mode == 'trusted_header' and not cfg.users:
        raise ValueError('auth.users is empty: nobody could answer')
    if cfg.auth_mode == 'token' and not cfg.tokens:
        raise ValueError('auth.tokens is empty: nobody could answer')
    apply(cfg)
    return cfg


def apply(cfg: Config) -> None:
    store.DATA = cfg.data_dir
    store.SEND_GRACE = cfg.send_grace_seconds
    store.ACTION_HOOKS = {k: store.command_digest(v) for k, v in cfg.action_hooks.items()}
