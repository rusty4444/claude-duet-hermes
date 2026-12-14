"""Synthetic-only checks of the local fresh-reader adapter; never accesses live storage."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('duet_refresh_test', Path(__file__).resolve().parents[1] / 'ops/refresh_credit.py')
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)
NOW = 1796500000.0


def fixture():
    return {'ok': True, 'source': 'claude_ai_web', 'org': '11111111-1111-4111-8111-111111111111', 'fetched_at_ms': int(NOW * 1000),
            'duet': {'state': 'available', 'started': True, 'listed_only': False, 'daily_limit_unsure': False,
                     'ends_at': '2027-01-09T07:59:59+00:00', 'resets_at': '2026-12-14T15:00:00+00:00',
                     'remaining_cents': 30000, 'daily_status': 'not_applicable',
                     'daily_limit_dollars': None, 'daily_remaining_dollars': None}}


class RefreshAdapterTests(unittest.TestCase):
    def run_read(self, data=None, error=None, eligible=True):
        owners = []
        def owner(*args):
            owners.append(args)
            return {'quota': {'eligible': eligible}}
        with patch.object(refresh, 'owner', side_effect=owner), patch.object(refresh, 'load_config', return_value={'organisation_uuid': '11111111-1111-4111-8111-111111111111'}), patch.object(refresh.sys, 'argv', ['refresh_credit.py']), \
             patch.object(refresh.time, 'time', return_value=NOW), \
             patch.object(refresh.subprocess, 'run', side_effect=error,
                          return_value=SimpleNamespace(returncode=0, stdout=json.dumps(data))), patch('builtins.print'):
            try:
                result = refresh.main()
            except Exception as exc:
                return owners, exc
        return owners, result

    def test_fresh_read_invalidates_before_record(self):
        calls, result = self.run_read(fixture())
        self.assertEqual(result, 0)
        self.assertEqual(calls[0], ('credit', 'invalidate'))
        self.assertEqual(calls[1][:2], ('credit', 'record'))
        self.assertIn('30000', calls[1])

    def test_reader_failure_keeps_prior_snapshot_invalidated(self):
        calls, result = self.run_read(error=TimeoutError('synthetic'))
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual(calls, [('credit', 'invalidate')])

    def test_stale_future_wrong_org_and_uncertain_daily_block(self):
        cases = []
        for key, value in [('fetched_at_ms', int((NOW-121)*1000)), ('fetched_at_ms', int((NOW+1)*1000)), ('org', 'wrong')]:
            d = fixture(); d[key] = value; cases.append(d)
        d = fixture(); d['duet']['daily_limit_unsure'] = True; cases.append(d)
        d = fixture(); d['duet']['state'] = 'paused'; cases.append(d)
        d = fixture(); d['duet']['listed_only'] = True; cases.append(d)
        for data in cases:
            with self.subTest(data=data):
                calls, result = self.run_read(data)
                self.assertIsInstance(result, RuntimeError)
                self.assertEqual(calls, [('credit', 'invalidate')])

    def test_reported_daily_budget_is_floored(self):
        d = fixture(); d['duet'].update(daily_status='metered', daily_limit_dollars=75,
                                      daily_remaining_dollars=51.9999, daily_resets_at='2026-12-12T00:00:00+00:00')
        calls, result = self.run_read(d)
        self.assertEqual(result, 0)
        self.assertIn('5199', calls[1])

    def test_guard_can_deny_valid_read_without_paid_fallback(self):
        calls, result = self.run_read(fixture(), eligible=False)
        self.assertEqual(result, 2)
        self.assertEqual(len(calls), 2)

    def test_missing_configuration_invalidates_first(self):
        owners = []
        with patch.object(refresh, 'owner', side_effect=lambda *args: owners.append(args)), \
             patch.object(refresh.sys, 'argv', ['refresh_credit.py']), \
             patch.object(refresh, 'load_config', side_effect=FileNotFoundError('synthetic')), \
             patch.object(refresh.subprocess, 'run') as reader:
            with self.assertRaises(FileNotFoundError):
                refresh.main()
        self.assertEqual(owners, [('credit', 'invalidate')])
        reader.assert_not_called()

    def test_configuration_uuid_is_required(self):
        import tempfile
        from tests.test_core import SCRATCH
        with tempfile.TemporaryDirectory(dir=SCRATCH) as root:
            path = Path(root) / 'config.json'
            for data in ({}, {'organisation_uuid': 'not-a-uuid'}, {'organisation_uuid': '11111111-1111-4111-8111-111111111111/extra'}):
                path.write_text(json.dumps(data))
                with self.assertRaises(RuntimeError):
                    refresh.load_config(path)

    def test_real_cli_missing_config_deletes_exact_explicit_store(self):
        import subprocess
        import sys
        import tempfile
        from bridge import Store
        from tests.test_core import SCRATCH
        with tempfile.TemporaryDirectory(dir=SCRATCH) as root:
            store = Store(Path(root) / 'store')
            # Inject a synthetic prior reading; invalidation must remove it even
            # without Node, browser, valid configuration or promotional eligibility.
            with store.tx() as c:
                c.execute('INSERT INTO credit VALUES (1,?,0)', ('{}',))
            run = subprocess.run([sys.executable, '-B', str(refresh.ROOT / 'ops/refresh_credit.py'),
                                  '--store', str(store.path), '--config', str(Path(root) / 'missing.json')],
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn(str(root), run.stderr)
            with store.tx() as c:
                self.assertEqual(c.execute('SELECT count(*) FROM credit').fetchone()[0], 0)

    def test_zulu_and_short_fraction_timestamps_accepted(self):
        d = fixture(); d['duet'].update(ends_at='2027-01-09T07:59:59.5Z', resets_at='2026-12-14T15:00:00Z',
                                      daily_status='metered', daily_limit_dollars=75,
                                      daily_remaining_dollars=50, daily_resets_at='2026-12-12T00:00:00.12Z')
        calls, result = self.run_read(d)
        self.assertEqual(result, 0)
        self.assertIn(str(refresh.timestamp('2026-12-14T15:00:00+00:00')), calls[1])
        self.assertEqual(refresh.timestamp('2026-12-12T00:00:00.12Z'), refresh.timestamp('2026-12-12T00:00:00.120000+00:00'))
        with self.assertRaises(RuntimeError):
            refresh.timestamp('2026-12-12 00:00:00')

    def test_offer_ended_blocks_even_with_positive_credit(self):
        data = fixture()
        data['duet']['ends_at'] = '2020-01-01T00:00:00+00:00'
        calls, result = self.run_read(data)
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(calls, [('credit', 'invalidate')])
