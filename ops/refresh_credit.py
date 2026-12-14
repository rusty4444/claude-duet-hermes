"""Refresh one-use Duet preflight from a NEW provider read, never the dashboard cache.

Local-owner command only. No passwords, cookies or tokens leave the approved browser.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import argparse
import re

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'cli.py'
STORE = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes'))) / 'plugin-data/duet-hermes-bridge'
COLLECTOR = ROOT / 'browser/claude_usage.mjs'
NODE = 'node'
CONFIG = Path.home() / '.config/claude-duet-hermes/config.json'
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')


ISO = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})')


def timestamp(value):
    """Parse the collector's ISO 8601 form on Python 3.10, which rejects 'Z' and short fractions."""
    match = ISO.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise RuntimeError('Invalid provider timestamp')
    base, fraction, zone = match.groups()
    text = base + ('.' + fraction.ljust(6, '0') if fraction else '') + ('+00:00' if zone == 'Z' else zone)
    return datetime.fromisoformat(text).timestamp()


def load_config(path):
    with Path(path).expanduser().open() as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise RuntimeError('Configuration too large')
    value = json.loads(raw)
    if not isinstance(value, dict) or not UUID.fullmatch(value.get('organisation_uuid', '')):
        raise RuntimeError('Explicit organisation UUID required')
    return value


def owner(*args):
    command = [sys.executable, '-B', str(CLI), '--store', str(STORE)] + list(args)
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode or len(result.stdout) > 16384:
        raise RuntimeError('Local credit command failed')
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=CONFIG)
    parser.add_argument('--store', type=Path)
    args = parser.parse_args()
    global STORE
    if args.store is not None:
        STORE = args.store.expanduser()
    # Invalidate BEFORE reading, including timeout, parser, sign-in and command failures.
    owner('credit', 'invalidate')
    config = load_config(args.config)
    env = {key: os.environ[key] for key in ('HOME', 'PATH', 'LANG', 'TMPDIR') if key in os.environ}
    read = subprocess.run([str(NODE), str(COLLECTOR), '--config', str(args.config.expanduser())], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60, env=env)
    if read.returncode or not read.stdout or len(read.stdout) > 16384:
        raise RuntimeError('Fresh Claude Usage read unavailable; credit remains blocked')
    snapshot = json.loads(read.stdout)
    if snapshot.get('ok') is not True or snapshot.get('source') != 'claude_ai_web' or snapshot.get('org') != config['organisation_uuid']:
        raise RuntimeError('Unexpected credit source or configured organisation')
    d = snapshot['duet']
    if (d['state'] != 'available' or d['started'] is not True or d['listed_only'] is not False
            or d['daily_limit_unsure'] is not False
            or timestamp(d['ends_at']) <= time.time()):
        raise RuntimeError('Promotional allowance unavailable or daily limit unknown')
    observed = snapshot['fetched_at_ms'] / 1000
    if not 0 <= time.time() - observed <= 120:
        raise RuntimeError('Provider observation is not fresh')
    args = ['credit', 'record', '--weekly-remaining-cents', str(d['remaining_cents']),
            '--observed-at', str(observed), '--weekly-reset-at',
            str(min(timestamp(d['resets_at']),
                    timestamp(d['ends_at'])))]
    if d['daily_status'] == 'not_applicable':
        if d['daily_limit_dollars'] is not None or d['daily_remaining_dollars'] is not None:
            raise RuntimeError('Ambiguous daily allowance')
        args += ['--daily-limit', 'not_applicable']
    elif d['daily_status'] == 'metered':
        from decimal import Decimal, ROUND_FLOOR
        daily_cents = int((Decimal(str(d['daily_remaining_dollars'])) * 100).to_integral_value(rounding=ROUND_FLOOR))
        args += ['--daily-limit', 'metered', '--daily-remaining-cents', str(daily_cents),
                 '--daily-reset-at', str(timestamp(d['daily_resets_at']))]
    else:
        raise RuntimeError('Daily credit limit unknown')
    result = owner(*args)
    print(json.dumps(result, allow_nan=False))
    return 0 if result['quota']['eligible'] else 2


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        # Do not include request objects, provider HTML or credential material in errors.
        print(json.dumps({'error': 'Fresh Duet preflight unavailable; no cached credit authorised. Inspect browser sign-in or quota guard status.'}), file=sys.stderr)
        raise SystemExit(2)
