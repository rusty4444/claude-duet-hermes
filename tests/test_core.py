import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from bridge import CALLBACK, Error, Store, WARNING, challenge, fields, owner, public_base
from cli import main

SCRATCH = Path(tempfile.gettempdir()).resolve()
BASE = 'https://bridge.example'
VERIFIER = 'v' * 43


class Fixture(unittest.TestCase):
    def setUp(self):
        # Keep CLI wall-clock tests synthetic, including after the offer expires.
        wall_clock = patch('time.time', return_value=1700000000.0)
        wall_clock.start()
        self.addCleanup(wall_clock.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix='duet-test-', dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000000
        self.store = Store(Path(self.tmp.name) / 'store', clock=lambda: self.now)

    def meter(self):
        self.store.record_credit({'weekly_remaining_cents': 10000, 'daily_limit': 'not_applicable',
                                  'observed_at': self.now, 'weekly_reset_at': self.now + 604800})

    def queued(self):
        self.meter()
        job = self.store.submit('Synthetic fixture', 'Synthetic task, not Duet execution')['id']
        self.store.transition(job, 'approve')
        return job

    def ready(self):
        self.store.pause(False)
        return self.queued()

    def client(self):
        return self.store.register_client({'redirect_uris': [CALLBACK], 'client_name': 'Test client'})['client_id']

    def authorise_data(self, client=None):
        return {'client_id': client or self.client(), 'redirect_uri': CALLBACK, 'response_type': 'code',
                'code_challenge': challenge(VERIFIER), 'code_challenge_method': 'S256', 'resource': BASE + '/mcp', 'state': 'preserve & this'}

    def grant(self):
        data = self.authorise_data()
        request = self.store.authorise(data, BASE)
        self.store.approve_auth(request)
        code = self.store.poll(request)['code']
        return {'grant_type': 'authorization_code', 'code': code, 'client_id': data['client_id'],
                'redirect_uri': CALLBACK, 'code_verifier': VERIFIER, 'resource': BASE + '/mcp'}

    def token(self):
        return self.store.exchange(self.grant(), BASE)['access_token']


class QueueTests(Fixture):
    def test_claude_dcr_negotiates_code_only(self):
        data = {'redirect_uris': [CALLBACK], 'application_type': 'web',
                'client_name': 'Claude', 'grant_types': ['authorization_code', 'refresh_token'],
                'response_types': ['code'], 'token_endpoint_auth_method': 'none'}
        response = self.store.register_client(data)
        self.assertEqual(response['grant_types'], ['authorization_code'])
        self.assertNotIn('client_secret', response)
        data['grant_types'] = ['refresh_token']
        with self.assertRaises(Error):
            self.store.register_client(data)

    def test_default_paused(self):
        self.assertTrue(self.store.status()['paused'])
        self.assertIn('unverified', self.store.status()['warning'])

    def test_private_modes(self):
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.db.stat().st_mode & 0o777, 0o600)

    def test_symlink_refused(self):
        link = Path(self.tmp.name) / 'link'
        link.symlink_to(self.store.path)
        with self.assertRaises(Error):
            Store(link)

    def test_database_symlink_refused(self):
        directory = Path(self.tmp.name) / 'other'
        directory.mkdir()
        (directory / 'bridge.sqlite3').symlink_to(self.store.db)
        with self.assertRaises(OSError):
            Store(directory)

    def test_bounds_and_types(self):
        for title, prompt in [('', 'x'), ('x' * 161, 'x'), ('x', ''), ('x', 'p' * 32769), (True, 'x'), ('x', []), ('x', '\x00')]:
            with self.subTest(title=repr(title)[:20]), self.assertRaises(Error):
                self.store.submit(title, prompt)
        self.assertEqual(len(self.store.submit('t' * 160, 'p' * 32768)['prompt']), 32768)

    def test_draft_not_claimable(self):
        self.store.pause(False)
        job = self.store.submit('t', 'p')['id']
        with self.assertRaises(Error):
            self.store.claim(job)
        self.meter()
        self.assertEqual(self.store.listing(worker=True)['jobs'], [])

    def test_success(self):
        job = self.ready()
        claimed = self.store.claim(job)
        self.assertEqual(claimed['expires'], self.now + 1800)
        result = self.store.finish(job, claimed['lease'], 'synthetic output')
        self.assertEqual(result['state'], 'completed')
        self.assertIn('Untrusted', self.store.get(job)['warning'])
        self.assertEqual(self.store.get(job)['result'], 'synthetic output')

    def test_failure(self):
        job = self.ready()
        lease = self.store.claim(job)['lease']
        self.assertEqual(self.store.finish(job, lease, 'synthetic failure', True)['state'], 'failed')

    def test_duplicate_completion(self):
        job = self.ready()
        lease = self.store.claim(job)['lease']
        first = self.store.finish(job, lease, 'x')
        self.assertEqual(self.store.finish(job, lease, 'x'), first)
        for result, failed in [('y', False), ('x', True)]:
            with self.assertRaises(Error):
                self.store.finish(job, lease, result, failed)

    def test_stale_lease_and_reclaim(self):
        job = self.ready()
        old = self.store.claim(job)['lease']
        self.now += 1800
        with self.assertRaises(Error):
            self.store.finish(job, old, 'late')
        self.meter()
        self.assertEqual(self.store.listing(worker=True)['jobs'][0]['id'], job)
        new = self.store.claim(job)['lease']
        self.assertNotEqual(old, new)
        with self.assertRaises(Error):
            self.store.finish(job, old, 'stale')
        self.store.finish(job, new, 'new')

    def test_claim_race(self):
        job = self.ready()
        gate = threading.Barrier(8)
        def run(_):
            gate.wait()
            try:
                return self.store.claim(job)['lease']
            except Error:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(v is not None for v in pool.map(run, range(8))), 1)

    def test_cancellation_terminal(self):
        for state in ('draft', 'queued', 'running'):
            self.meter()
            self.store.pause(False)
            job = self.store.submit('t', 'p')['id']
            if state != 'draft':
                self.store.transition(job, 'approve')
            lease = self.store.claim(job)['lease'] if state == 'running' else 'a' * 36
            self.store.transition(job, 'cancel')
            for action in (lambda: self.store.transition(job, 'approve'), lambda: self.store.transition(job, 'cancel'), lambda: self.store.claim(job), lambda: self.store.finish(job, lease, 'x')):
                with self.assertRaises(Error):
                    action()
            self.assertEqual(self.store.get(job)['state'], 'cancelled')

    def test_pause_blocks_all_worker_actions(self):
        job = self.ready()
        lease = self.store.claim(job)['lease']
        self.store.pause()
        for action in (lambda: self.store.listing(worker=True), lambda: self.store.claim(job), lambda: self.store.finish(job, lease, 'x')):
            with self.assertRaisesRegex(Error, 'paused'):
                action()
        self.assertEqual(self.store.get(job)['state'], 'running')
        self.store.pause(False)
        self.store.finish(job, lease, 'resumed')

    def test_summary_bounded(self):
        for _ in range(23):
            self.queued()
        self.assertEqual(len(self.store.listing()['jobs']), 20)
        for row in self.store.listing()['jobs']:
            self.assertEqual(set(row), {'id', 'title', 'state', 'created'})

    def test_worker_listing_oldest_first_beyond_window(self):
        first = self.ready()
        for _ in range(22):
            self.now += 1
            self.queued()
        self.meter()
        jobs = self.store.listing(worker=True)['jobs']
        self.assertEqual(len(jobs), 20)
        self.assertEqual(jobs[0]['id'], first)
        self.assertEqual(self.store.listing()['jobs'][-1]['state'], 'queued')

    def test_finish_bounds_and_bool(self):
        job = self.ready()
        lease = self.store.claim(job)['lease']
        for result, failed in [('x' * 65537, False), ('x', 1), ([], False)]:
            with self.assertRaises(Error):
                self.store.finish(job, lease, result, failed)
        self.store.finish(job, lease, 'x' * 65536)

    def test_malformed_ids(self):
        for value in (None, True, 1, [], {}, 'not-a-uuid'):
            with self.assertRaises(Error):
                self.store.get(value)

    def test_owner_strict_keys(self):
        for data in ({'operation': 'list', 'extra': 1}, {'operation': 'list', 'id': 'x'}, {'operation': 'resume'}, {'operation': []}, {'operation': 'get'}, [], None):
            with self.assertRaises(Error):
                owner(self.store, data)

    def test_invalid_transitions(self):
        job = self.ready()
        with self.assertRaises(Error):
            self.store.transition(job, 'approve')
        self.store.claim(job)
        with self.assertRaises(Error):
            self.store.claim(job)

    def test_surrogate_text_refused(self):
        with self.assertRaises(Error):
            self.store.submit('bad\ud800', 'prompt')

    def test_finish_cancel_race(self):
        job = self.ready()
        lease = self.store.claim(job)['lease']
        gate = threading.Barrier(2)
        def run(action):
            gate.wait()
            try:
                action()
                return True
            except Error:
                return False
        actions = (lambda: self.store.finish(job, lease, 'synthetic'), lambda: self.store.transition(job, 'cancel'))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(run, actions)), 1)
        self.assertIn(self.store.get(job)['state'], ('completed', 'cancelled'))

    def test_database_persists(self):
        job = self.ready()
        self.assertEqual(Store(self.store.path).get(job)['state'], 'queued')
        self.assertFalse(Store(self.store.path).status()['paused'])


class OAuthTests(Fixture):
    def test_pending_exact_summary_no_autoapprove(self):
        data = self.authorise_data()
        request = self.store.authorise(data, BASE)
        self.assertIsNone(self.store.poll(request))
        self.assertEqual(self.store.pending(), [{'id': request, 'client_name': 'Test client', 'redirect': CALLBACK}])

    def test_end_to_end_hashed_storage(self):
        grant = self.grant()
        token = self.store.exchange(grant, BASE)['access_token']
        self.assertTrue(self.store.authenticate(token, BASE))
        self.assertFalse(self.store.authenticate(token, 'https://different.example'))
        self.assertNotIn(token.encode(), self.store.db.read_bytes())
        self.assertNotIn(grant['code'].encode(), self.store.db.read_bytes())

    def test_replay(self):
        grant = self.grant()
        self.store.exchange(grant, BASE)
        with self.assertRaises(Error):
            self.store.exchange(grant, BASE)

    def test_exchange_race(self):
        grant = self.grant()
        gate = threading.Barrier(6)
        def run(_):
            gate.wait()
            try:
                return self.store.exchange(grant, BASE)
            except Error:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(v is not None for v in pool.map(run, range(6))), 1)

    def test_wrong_verifier_client_redirect_resource(self):
        grant = self.grant()
        for key, value in [('code_verifier', 'w' * 43), ('client_id', self.client()), ('redirect_uri', 'https://attacker.example'), ('resource', 'https://attacker.example/mcp'), ('grant_type', 'refresh_token'), ('code', 'incorrect')]:
            with self.subTest(key=key), self.assertRaises(Error):
                self.store.exchange(dict(grant, **{key: value}), BASE)
        self.assertTrue(self.store.exchange(grant, BASE)['access_token'])

    def test_missing_verifier_and_unknown_key(self):
        grant = self.grant()
        for data in ({k: v for k, v in grant.items() if k != 'code_verifier'}, dict(grant, extra='x')):
            with self.assertRaises(Error):
                self.store.exchange(data, BASE)

    def test_pkce_shapes(self):
        for value in ('short', 'v' * 129, '!' * 43, True, None):
            grant = self.grant()
            grant['code_verifier'] = value
            with self.assertRaises(Error):
                self.store.exchange(grant, BASE)

    def test_callback_and_registration_restrictions(self):
        for extra in ({'redirect_uris': ['http://localhost/callback']}, {'redirect_uris': [CALLBACK + '?extra=x']},
                      {'redirect_uris': [CALLBACK, 'https://evil.example']}, {'client_uri': 'https://evil.example'},
                      {'token_endpoint_auth_method': 'client_secret_basic'}, {'grant_types': ['refresh_token']}, {'response_types': ['token']},
                      {'client_name': 'x' * 81}):
            with self.assertRaises(Error):
                self.store.register_client(dict({'redirect_uris': [CALLBACK]}, **extra))

    def test_authorise_validation(self):
        data = self.authorise_data()
        for key, value in [('client_id', 'not-uuid'), ('redirect_uri', CALLBACK + '/'), ('code_challenge_method', 'plain'), ('code_challenge', 'x' * 42), ('resource', BASE), ('response_type', 'token'), ('state', []), ('extra', 'x')]:
            with self.subTest(key=key), self.assertRaises(Error):
                self.store.authorise(dict(data, **{key: value}), BASE)

    def test_code_short_expiry(self):
        grant = self.grant()
        self.now += 120
        with self.assertRaises(Error):
            self.store.exchange(grant, BASE)

    def test_approval_expiry(self):
        request = self.store.authorise(self.authorise_data(), BASE)
        self.now += 600
        self.assertEqual(self.store.pending(), [])
        with self.assertRaises(Error):
            self.store.approve_auth(request)

    def test_code_issued_once(self):
        request = self.store.authorise(self.authorise_data(), BASE)
        self.store.approve_auth(request)
        issued = self.store.poll(request)
        self.assertEqual(issued['state'], 'preserve & this')
        with self.assertRaises(Error):
            self.store.poll(request)

    def test_token_expiry_and_revoke(self):
        token = self.token()
        self.now += 86400
        self.assertFalse(self.store.authenticate(token, BASE))
        token = self.token()
        self.store.revoke_all()
        self.assertFalse(self.store.authenticate(token, BASE))
        self.assertEqual(self.store.pending(), [])

    def test_registration_capacity(self):
        for _ in range(100):
            self.client()
        with self.assertRaises(Error):
            self.client()
        self.now += 2592000
        self.client()

    def test_approval_capacity(self):
        data = self.authorise_data()
        for _ in range(100):
            self.store.authorise(data, BASE)
        with self.assertRaises(Error):
            self.store.authorise(data, BASE)
        self.now += 600
        self.store.authorise(data, BASE)

    def test_header_injection_base_refused(self):
        for value in ('https://example.com\r\nX-Injected: yes', 'https://example.com\t', ' https://example.com'):
            with self.assertRaises(Error):
                public_base(value)

    def test_token_capacity(self):
        grant = self.grant()
        with self.store.tx() as c:
            c.executemany('INSERT INTO tokens VALUES (?,?,?)', [(str(i), BASE + '/mcp', self.now + 86400) for i in range(1000)])
        with self.assertRaises(Error):
            self.store.exchange(grant, BASE)

    def test_public_base_validation(self):
        for value in ('http://localhost', 'https://user:pass@example.com', 'https://example.com/path', 'https://example.com?x=y', 'https://example.com/#frag', None, 'https://example.com:bad'):
            with self.assertRaises(Error):
                public_base(value)
        self.assertEqual(public_base(BASE + '/'), BASE)


class CLIPluginTests(Fixture):
    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--store', str(self.store.path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_cli_queue(self):
        code, out, _ = self.invoke('submit', '--title', 'fixture', '--prompt', 'synthetic')
        self.assertEqual(code, 0)
        job = json.loads(out)['id']
        import time
        real = Store(self.store.path)
        real.record_credit({'weekly_remaining_cents': 10000, 'daily_limit': 'not_applicable',
                            'observed_at': time.time(), 'weekly_reset_at': time.time() + 604800})
        self.assertEqual(self.invoke('approve', job)[0], 0)
        self.assertEqual(json.loads(self.invoke('get', job)[1])['state'], 'queued')
        self.assertEqual(json.loads(self.invoke('resume')[1])['paused'], False)
        self.assertEqual(json.loads(self.invoke('pause')[1])['paused'], True)
        self.assertEqual(self.invoke('cancel', job)[0], 0)
        self.assertEqual(self.invoke('approve', job)[0], 2)

    def test_cli_subprocess(self):
        import subprocess
        import sys
        completed = subprocess.run([sys.executable, '-B', str(Path(__file__).parents[1] / 'cli.py'),
                                    '--store', str(self.store.path), 'status'],
                                   text=True, capture_output=True, timeout=5, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)['paused'])

    def test_cli_stdin_bounded(self):
        with patch('sys.stdin', io.StringIO('p' * 32769)):
            self.assertEqual(self.invoke('submit', '--title', 'x')[0], 2)

    def test_cli_auth_never_prints_tokens(self):
        data = self.authorise_data()
        request = self.store.authorise(data, BASE)
        out = self.invoke('auth', 'pending')[1]
        self.assertNotIn('code_challenge', out)
        # CLI uses real time; create a real-time approval for CLI testing.
        real = Store(self.store.path)
        data['client_id'] = real.register_client({'redirect_uris': [CALLBACK]})['client_id']
        request = real.authorise(data, BASE)
        self.assertEqual(self.invoke('auth', 'approve', request)[0], 0)
        self.assertEqual(self.invoke('auth', 'revoke-all')[0], 0)

    def plugin(self):
        spec = importlib.util.spec_from_file_location('duet_plugin_fixture', Path(__file__).parents[1] / '__init__.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_plugin_registration_signature(self):
        module = self.plugin()
        recorded = []
        class Context:
            def register_tool(self, name, toolset, schema, handler, **kwargs):
                recorded.append((name, toolset, schema, handler))
        module.register(Context())
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], 'duet_bridge')
        self.assertEqual(recorded[0][1], 'duet_bridge')
        self.assertTrue(callable(recorded[0][3]))
        self.assertEqual(recorded[0][2]['name'], 'duet_bridge')

    def test_plugin_dynamic_profile_storage(self):
        import types
        import sys
        module = self.plugin()
        roots = [self.store.path, Path(self.tmp.name) / 'second']
        calls = []
        def directory(name):
            calls.append(name)
            return roots[len(calls) - 1]
        package = types.ModuleType('plugins')
        storage = types.ModuleType('plugins.plugin_storage')
        storage.plugin_data_dir = directory
        with patch.dict(sys.modules, {'plugins': package, 'plugins.plugin_storage': storage}):
            first = json.loads(module.handle({'operation': 'submit', 'title': 'x', 'prompt': 'y'}))
            second = json.loads(module.handle({'operation': 'list'}))
        self.assertEqual(calls, ['duet-hermes-bridge', 'duet-hermes-bridge'])
        self.assertEqual(second['data']['jobs'], [])
        self.assertIn(WARNING, first['warning'])

    def test_plugin_cannot_record_meter_and_status_is_structured(self):
        import types
        import sys
        module = self.plugin()
        storage = types.ModuleType('plugins.plugin_storage')
        storage.plugin_data_dir = lambda name: self.store.path
        with patch.dict(sys.modules, {'plugins': types.ModuleType('plugins'), 'plugins.plugin_storage': storage}):
            for operation in ('record_credit', 'credit', 'credit_record', 'disable_guard'):
                result = json.loads(module.handle({'operation': operation}))
                self.assertIn('error', result)
            result = json.loads(module.handle({'operation': 'status'}))['data']
        self.assertFalse(result['quota']['eligible'])
        self.assertTrue(result['blockers'])

    def test_plugin_errors_warn(self):
        # Missing host storage fails boundedly, still with required warning.
        result = json.loads(self.plugin().handle(None))
        self.assertIn('warning', result)
        self.assertIn('error', result)


if __name__ == '__main__':
    unittest.main()
