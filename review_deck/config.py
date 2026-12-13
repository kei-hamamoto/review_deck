"""Settings, read from a JSON file (default: <data dir>/config.json, or REVIEW_DECK_CONFIG).

Nothing personal lives in the code: who may answer, where answers go and what a YES may run are all set here.
See config.example.json.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import store


@dataclass
class Config:
    host: str = '127.0.0.1'
    port: int = 4331
    data_dir: Path = field(default_factory=lambda: store.DATA)
    send_grace_seconds: int = 60     # a YES on a card that only sends (e.g. an email) can be undone this long
    action_grace_seconds: int = 30   # a YES that runs an action (e.g. a merge) can be undone this long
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
    hook_dir: Path = field(default_factory=Path.cwd)       # hooks run here (the config file's folder)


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
        action_grace_seconds=int(raw.get('action_grace_seconds', 30)),
        auth_mode=auth.get('mode', 'trusted_header'),
        user_header=auth.get('user_header', 'Tailscale-User-Login'), addr_header=auth.get('addr_header', 'X-Forwarded-For'),
        users=list(auth.get('users') or []), devices=dict(auth.get('devices') or {}), tokens=dict(auth.get('tokens') or {}),
        deliver_hook=hooks.get('deliver'), action_hooks=dict(hooks.get('actions') or {}),
        hook_timeout=int(hooks.get('timeout', 600)), hook_dir=path.resolve().parent,
    )
    for name, val, typ in (('auth.users', auth.get('users', []), list), ('auth.devices', auth.get('devices', {}), dict),
                           ('auth.tokens', auth.get('tokens', {}), dict), ('hooks.actions', hooks.get('actions', {}), dict)):
        if not isinstance(val, typ) or not all(isinstance(x, str) and x for x in val):
            raise ValueError(f'{name} must be a {typ.__name__} of non-empty strings')
    if cfg.auth_mode not in ('trusted_header', 'token'):
        raise ValueError('auth.mode must be "trusted_header" or "token"')
    if cfg.auth_mode == 'trusted_header' and not cfg.users:
        raise ValueError('auth.users is empty: nobody could answer')
    if cfg.auth_mode == 'token' and not cfg.tokens:
        raise ValueError('auth.tokens is empty: nobody could answer')
    if cfg.auth_mode == 'trusted_header' and cfg.host not in ('127.0.0.1', '::1', 'localhost'):
        raise ValueError('trusted_header mode must listen on 127.0.0.1 only (put the authenticating proxy in front)')
    for name, cmd in [('deliver', cfg.deliver_hook)] * bool(cfg.deliver_hook) + list(cfg.action_hooks.items()):
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd)):
            raise ValueError(f'hook {name!r} must be a non-empty list of strings, e.g. ["python", "my_hook.py"]')
    cfg.deliver_hook = _resolve(cfg.deliver_hook, cfg.hook_dir) if cfg.deliver_hook else None
    cfg.action_hooks = {k: _resolve(v, cfg.hook_dir) for k, v in cfg.action_hooks.items()}
    if cfg.send_grace_seconds < 30:
        raise ValueError('send_grace_seconds must be at least 30')
    if cfg.action_grace_seconds < 10:
        raise ValueError('action_grace_seconds must be at least 10')
    apply(cfg)
    return cfg


def _resolve(cmd: list[str], cwd: Path) -> list[str]:
    """Pin the program to an absolute path now, so a different PATH later cannot swap it."""
    exe = cmd[0]
    if not Path(exe).is_absolute():
        local = (cwd / exe)
        found = str(local.resolve()) if ('/' in exe or '\\' in exe) and local.exists() else shutil.which(exe)
        if not found:
            raise ValueError(f'hook program not found: {exe}')
        exe = str(Path(found).resolve())
    return [exe, *cmd[1:]]


def apply(cfg: Config) -> None:
    store.DATA = cfg.data_dir
    store.SEND_GRACE = cfg.send_grace_seconds
    store.ACTION_GRACE = cfg.action_grace_seconds
    store.ACTION_HOOKS = {k: store.command_digest([str(cfg.hook_dir), *v]) for k, v in cfg.action_hooks.items()}
