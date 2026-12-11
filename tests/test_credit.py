"""Synthetic credit observations only; never reads Claude or the live store."""
import contextlib
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from bridge import CREDIT_ACCOUNT, CREDIT_SOURCE, Error, PROMO_END, Store, owner
from cli import main
from tests.test_core import Fixture


class CreditTests(Fixture):
    def snapshot(self, **changes):
        return dict({'source': CREDIT_SOURCE, 'account': CREDIT_ACCOUNT,
                     'weekly_remaining_cents': 10000, 'daily_limit': 'not_applicable',
                     'observed_at': self.now, 'weekly_reset_at': self.now + 604800}, **changes)

    def blocked(self):
        self.assertFalse(self.store.status()['quota']['eligible'])
        self.store.pause(False)
        job = self.store.submit('Synthetic private title', 'Never expose this prompt')['id']
        with self.assertRaisesRegex(Error, 'Credit guard'):
            owner(self.store, {'operation': 'approve', 'id': job})
        # Simulate an old approved queue; no approval gate can protect these jobs.
        with self.store.tx() as c:
            c.execute("UPDATE jobs SET state='queued' WHERE id=?", (job,))
        with self.assertRaisesRegex(Error, 'Credit guard'):
            self.store.listing(worker=True)
        with self.assertRaisesRegex(Error, 'Credit guard'):
            self.store.claim(job)
        self.assertEqual(self.store.get(job)['state'], 'queued')
        self.assertTrue(self.store.listing()['jobs'])
        self.store.transition(job, 'cancel')

    def inject(self, value):
        with self.store.tx() as c:
            c.execute('INSERT OR REPLACE INTO credit VALUES (1,?,0)', (value,))

    def test_actual_new_store_default_deny_and_legacy_queue(self):
        self.blocked()
        self.assertIn('No verified', self.store.status()['quota']['reason'])

    def test_zero_and_insufficient_credit(self):
        for changes in ({'weekly_remaining_cents': 0}, {'weekly_remaining_cents': 3499},
                        {'daily_limit': 'metered', 'daily_remaining_cents': 0, 'daily_reset_at': self.now + 3600},
                        {'daily_limit': 'metered', 'daily_remaining_cents': 3499, 'daily_reset_at': self.now + 3600}):
            with self.subTest(changes=changes):
                self.store.record_credit(self.snapshot(**changes))
                self.blocked()

    def test_boundary_minimum_and_explicit_not_applicable(self):
        self.store.record_credit(self.snapshot(weekly_remaining_cents=3500))
        status = self.store.status()
        self.assertTrue(status['quota']['eligible'])
        self.assertTrue(status['paused'])
        self.assertEqual(status['quota']['required_cents'], 3500)
        self.assertEqual(status['quota']['reserve_cents'], 2500)
        self.assertEqual(status['quota']['headroom_cents'], 1000)
        self.assertEqual(status['quota']['age_seconds'], 0)
        self.assertEqual(status['quota']['snapshot']['source'], CREDIT_SOURCE)
        self.assertEqual(status['quota']['snapshot']['account'], CREDIT_ACCOUNT)
        job = self.store.submit('t', 'p')['id']
        self.store.transition(job, 'approve')
        self.store.pause(False)
        self.assertNotIn('prompt', self.store.listing(worker=True)['jobs'][0])
        self.store.claim(job)
        self.assertFalse(self.store.status()['quota']['eligible'])

    def test_metered_uses_smaller_balance(self):
        self.store.record_credit(self.snapshot(daily_limit='metered', daily_remaining_cents=3500,
                                              daily_reset_at=self.now + 3600))
        self.assertEqual(self.store.status()['quota']['available_cents'], 3500)

    def test_invalid_shapes_types_and_identity_invalidate_previous(self):
        cases = []
        for key in ('weekly_remaining_cents', 'daily_limit', 'observed_at', 'weekly_reset_at'):
            cases.append({k: v for k, v in self.snapshot().items() if k != key})
        for value in (True, False, 1.0, -1, 2**63, '10000', None, []):
            cases.append(self.snapshot(weekly_remaining_cents=value))
            cases.append(self.snapshot(daily_limit='metered', daily_remaining_cents=value, daily_reset_at=self.now + 50))
        for key in ('observed_at', 'weekly_reset_at', 'daily_reset_at'):
            for value in (True, None, [], '1000000', float('nan'), float('inf'), -float('inf'), -1, 10**400):
                data = self.snapshot(daily_limit='metered', daily_remaining_cents=10000, daily_reset_at=self.now + 50)
                data[key] = value
                cases.append(data)
        for changes in ({'daily_limit': 'unknown'}, {'daily_limit': None}, {'daily_limit': 'metered'},
                        {'daily_remaining_cents': 1}, {'daily_reset_at': self.now + 50},
                        {'source': 'claimingAPI'}, {'account': 'other@example.com'}, {'disable_guard': True}):
            cases.append(self.snapshot(**changes))
        cases.extend([None, [], True])
        for data in cases:
            with self.subTest(data=repr(data)[:150]):
                self.meter()
                with self.assertRaises(Error):
                    self.store.record_credit(data)
                self.assertFalse(self.store.status()['quota']['eligible'])
                with self.store.tx() as c:
                    self.assertEqual(c.execute('SELECT count(*) FROM credit').fetchone()[0], 0)

    def test_stale_future_reset_and_offer_expiry(self):
        cases = [self.snapshot(observed_at=self.now - 121), self.snapshot(observed_at=self.now + .01),
                 self.snapshot(weekly_reset_at=self.now),
                 self.snapshot(daily_limit='metered', daily_remaining_cents=10000, daily_reset_at=self.now)]
        for data in cases:
            with self.subTest(data=data):
                self.inject(json.dumps(data))
                self.blocked()
        self.now = PROMO_END
        self.inject(json.dumps(self.snapshot()))
        self.blocked()
        with self.assertRaisesRegex(Error, 'offer expired'):
            self.store.record_credit(self.snapshot())

    def test_120_seconds_is_allowed_then_stale(self):
        self.meter()
        self.now += 120
        self.assertTrue(self.store.status()['quota']['eligible'])
        self.now += .01
        self.assertFalse(self.store.status()['quota']['eligible'])
        self.assertAlmostEqual(self.store.status()['quota']['age_seconds'], 120.01)

    def test_no_fake_refill_at_weekly_or_daily_reset(self):
        for daily in (False, True):
            data = self.snapshot(weekly_reset_at=self.now + 10)
            if daily:
                data.update(weekly_reset_at=self.now + 1000, daily_limit='metered',
                            daily_remaining_cents=10000, daily_reset_at=self.now + 10)
            self.store.record_credit(data)
            self.now += 10
            self.blocked()
            self.assertIn('reset reached', self.store.status()['quota']['reason'])
            self.now += 1
            self.assertFalse(self.store.status()['quota']['eligible'])

    def test_corrupt_snapshots_fail_closed(self):
        for value in ('{', 'null', '[]', 'true', '"secret-corrupt-content"',
                      json.dumps(self.snapshot(observed_at=float('nan'))),
                      json.dumps(self.snapshot(weekly_remaining_cents=True)),
                      json.dumps(self.snapshot(daily_limit='unknown')),
                      json.dumps(self.snapshot()).replace('{', '{"weekly_remaining_cents": 0,', 1),
                      json.dumps({k: v for k, v in self.snapshot().items() if k != 'source'})):
            with self.subTest(value=value):
                self.inject(value)
                self.blocked()
                self.assertNotIn('secret-corrupt-content', json.dumps(self.store.status()))

    def test_one_snapshot_one_claim_even_after_finish(self):
        first, second = self.ready(), self.queued()
        lease = self.store.claim(first)['lease']
        self.store.finish(first, lease, 'synthetic result')
        with self.assertRaisesRegex(Error, 'consumed'):
            self.store.claim(second)
        with self.assertRaises(Error):
            self.store.listing(worker=True)
        self.now += 1
        self.meter()
        self.store.claim(second)

    def test_atomic_one_use_different_jobs_race(self):
        jobs = [self.queued() for _ in range(8)]
        self.store.pause(False)
        barrier = threading.Barrier(len(jobs))
        def claim(job):
            barrier.wait()
            try:
                return Store(self.store.path, clock=lambda: self.now).claim(job)
            except Error:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, jobs))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertFalse(self.store.status()['quota']['eligible'])
        self.assertEqual(self.store.status()['running_jobs'], 1)

    def test_other_running_blocks_even_with_fresh_snapshot_and_expired_lease(self):
        first, second = self.ready(), self.queued()
        self.store.claim(first)
        for advance in (1, 1800):
            self.now += advance
            self.meter()
            with self.assertRaisesRegex(Error, 'Another job is running'):
                self.store.claim(second)
            self.assertTrue(self.store.status()['quota']['eligible'])
        self.store.transition(first, 'cancel')
        self.store.claim(second)

    def test_expired_same_job_reclaim_requires_new_snapshot(self):
        job = self.ready()
        old = self.store.claim(job)['lease']
        self.now += 1800
        with self.assertRaisesRegex(Error, 'Credit guard'):
            self.store.claim(job)
        self.meter()
        new = self.store.claim(job)['lease']
        self.assertNotEqual(new, old)
        with self.assertRaises(Error):
            self.store.finish(job, old, 'stale')
        self.store.finish(job, new, 'synthetic reclaimed result')

    def test_finishing_survives_credit_loss_staleness_and_exhaustion(self):
        for mode in ('missing', 'stale', 'zero', 'offer_expired'):
            with self.subTest(mode=mode):
                self.now = PROMO_END - 60
                job = self.ready()
                lease = self.store.claim(job)['lease']
                if mode == 'missing':
                    self.store.invalidate_credit()
                elif mode == 'zero':
                    self.store.record_credit(self.snapshot(weekly_remaining_cents=0))
                else:
                    self.now += 121
                self.assertFalse(self.store.status()['quota']['eligible'])
                self.store.finish(job, lease, 'synthetic retained result')
                self.assertEqual(self.store.get(job)['result'], 'synthetic retained result')

    def test_owner_has_no_meter_setter_or_bypass(self):
        for operation in ('record_credit', 'credit', 'credit_record', 'invalidate_credit', 'resume', 'disable_guard'):
            with self.assertRaises(Error):
                owner(self.store, {'operation': operation})
        for data in ({'operation': 'status', 'quota': self.snapshot()},
                     {'operation': 'status', 'disable_guard': True}):
            with self.assertRaises(Error):
                owner(self.store, data)
        self.assertFalse(owner(self.store, {'operation': 'status'})['quota']['eligible'])

    def test_cli_explicit_record_and_invalidate(self):
        out = io.StringIO()
        now = time.time()
        args = ['--store', str(self.store.path), 'credit', 'record', '--weekly-remaining-cents', '5000',
                '--daily-limit', 'not_applicable', '--observed-at', str(now), '--weekly-reset-at', str(now + 3600)]
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(args), 0)
        self.assertTrue(json.loads(out.getvalue())['quota']['eligible'])
        real = Store(self.store.path)
        self.assertTrue(real.status()['quota']['eligible'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--store', str(self.store.path), 'credit', 'invalidate']), 0)
        self.assertFalse(real.status()['quota']['eligible'])
        for flag in ('--source', '--account', '--disable-guard'):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args + [flag, 'arbitrary'])

    def test_no_environment_bypass_and_failed_claim_rolls_back_consumption(self):
        with patch.dict('os.environ', {'DUET_DISABLE_CREDIT_GUARD': '1', 'DISABLE_GUARD': '1'}):
            self.blocked()
        job = self.ready()
        with patch('bridge.uuid.uuid4', side_effect=RuntimeError('Synthetic failure after consume')):
            with self.assertRaises(RuntimeError):
                self.store.claim(job)
        self.assertTrue(self.store.status()['quota']['eligible'])
        self.assertEqual(self.store.get(job)['state'], 'queued')
        self.store.claim(job)
        self.assertFalse(self.store.status()['quota']['eligible'])

    def test_migration_does_not_invent_credit(self):
        with self.store.tx() as c:
            c.execute('DROP TABLE credit')
        reopened = Store(self.store.path, clock=lambda: self.now)
        self.assertFalse(reopened.status()['quota']['eligible'])
        self.assertEqual(reopened.db.stat().st_mode & 0o777, 0o600)
