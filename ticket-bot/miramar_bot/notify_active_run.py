"""One-run compatibility bridge for a bot already running before Discord support.

Only reads the loopback console. Never starts, stops or changes a booking.
Run with python -m miramar_bot.notify_active_run. A local claim prevents duplicates.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

import httpx

from .browser import app_data_dir
from .notifications import DiscordNotifier, TERMINAL


def run_key(snapshot):
    starts = [event for event in snapshot.get('events', []) if event.get('status') == 'starting']
    if not starts:
        return None
    value = {'start': starts[-1], 'config': snapshot.get('config', {})}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def watch_current(read, notifier, directory: Path, *, pause=time.sleep, now=time.monotonic):
    first = read()
    key = run_key(first)
    if not first.get('running') or not key or 'discord' in first:
        return 'not_legacy_active'
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / f'{key}.json'
    try:
        with record.open('x', encoding='utf-8') as stream:
            json.dump({'state':'watching'}, stream)
    except FileExistsError:
        return 'already_claimed'

    def complete(state):
        record.write_text(json.dumps({'state':state}), encoding='utf-8')
        return state

    deadline = now() + 7230
    read_failures = 0
    while now() < deadline:
        try:
            current = read()
        except Exception:
            # A transient localhost timeout must not discard this run's alert.
            read_failures += 1
            pause(min(2 * read_failures, 15))
            continue
        read_failures = 0
        if run_key(current) != key or 'discord' in current:
            return complete('run_changed')
        if not current.get('running'):
            if current.get('status') not in TERMINAL:
                return complete('not_sent')
            complete('delivery_started')
            try:
                delivery = notifier.deliver(first.get('config', {}), current)
            except Exception:
                delivery = 'failed'
            return complete(delivery)
        pause(2)
    return complete('watch_expired')


def main():
    try:
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
            def read():
                response = client.get('http://127.0.0.1:5080/api/status')
                response.raise_for_status()
                return response.json()
            directory = app_data_dir()
            notifier = DiscordNotifier(directory / 'miramar-discord.json')
            outcome = watch_current(read, notifier, directory / 'miramar-notification-claims')
        print(outcome, flush=True)
    except Exception:
        print('bridge_failed', flush=True)


if __name__ == '__main__':
    main()
