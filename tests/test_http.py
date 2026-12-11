import contextlib
import http.client
import io
import json
import threading
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from bridge import CALLBACK, VERSIONS
from server import Server, strict_json
from tests.test_core import BASE, VERIFIER, Fixture


class HTTPTests(Fixture):
    def setUp(self):
        super().setUp()
        self.server = Server(('127.0.0.1', 0), self.store, BASE)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        self.thread.start()
        self.addCleanup(self.stop)
        self.bearer = self.token()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def request(self, method='POST', path='/mcp', data=None, auth=True, headers=None, raw=None):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        h = {'Content-Type': 'application/json'}
        if auth:
            h['Authorization'] = 'Bearer ' + self.bearer
        h.update(headers or {})
        body = raw if raw is not None else json.dumps(data).encode() if data is not None else b''
        try:
            c.request(method, path, body=body, headers=h)
            response = c.getresponse()
            content = response.read()
            result = json.loads(content) if content and response.getheader('Content-Type', '').startswith('application/json') else content
            return response.status, dict(response.getheaders()), result
        finally:
            c.close()

    def call(self, name, args=None, **kw):
        return self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': {} if args is None else args}}, **kw)

    def test_health_no_metadata(self):
        status, headers, data = self.request('GET', '/health', auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(data, {'service': 'duet-hermes-bridge', 'ok': True})
        self.assertEqual(headers['Cache-Control'], 'no-store')

    def test_auth_required_even_tools_list(self):
        for method in ('initialize', 'ping', 'tools/list', 'tools/call'):
            status, headers, data = self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': method}, auth=False)
            self.assertEqual(status, 401)
            self.assertIn('resource_metadata=', headers['WWW-Authenticate'])
            self.assertNotIn('jobs', json.dumps(data))

    def test_bad_and_expired_bearer(self):
        for token in ('wrong', 'a' * 300):
            self.assertIn(self.request(data={}, headers={'Authorization': 'Bearer ' + token})[0], (400, 401))
        self.now += 86400
        self.assertEqual(self.request(data={})[0], 401)

    def test_origin_validation(self):
        for origin in ('https://evil.example', 'null', BASE + '.evil.example', BASE + '/'):
            self.assertEqual(self.request(data={}, headers={'Origin': origin})[0], 403)
        for origin in (BASE, 'https://claude.ai'):
            self.assertEqual(self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, headers={'Origin': origin})[0], 200)

    def test_claude_rich_client_info(self):
        response = self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-11-25', 'capabilities': {}, 'clientInfo': {
                'name': 'Claude', 'version': '1', 'title': 'Claude Duet',
                'description': 'Synthetic replay of live handshake shape', 'websiteUrl': 'https://claude.ai'}}})[2]
        self.assertEqual(response['result']['serverInfo']['name'], 'duet-hermes-bridge')

    def test_protocol_metadata_extension(self):
        for method in ('ping', 'tools/list'):
            result = self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': method,
                                        'params': {'_meta': {'test/client': 'synthetic'}}})[2]
            self.assertIn('result', result)
        result = self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'ping',
                                    'params': {'_meta': 'invalid'}})[2]
        self.assertEqual(result['error']['code'], -32602)

    def test_get_mcp_no_sse(self):
        status, headers, _ = self.request('GET')
        self.assertEqual(status, 405)
        self.assertEqual(headers['Allow'], 'POST')
        self.assertEqual(self.request('GET', auth=False)[0], 405)

    def test_protocol_negotiation(self):
        for version in (*VERSIONS, 'unknown'):
            data = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': version, 'capabilities': {}, 'clientInfo': {'name': 'fixture', 'version': '1'}}}
            result = self.request(data=data)[2]['result']
            self.assertEqual(result['protocolVersion'], version if version in VERSIONS else VERSIONS[0])
        self.assertEqual(self.request(data={}, headers={'MCP-Protocol-Version': 'unknown'})[0], 400)

    def test_notification_202_empty(self):
        self.assertEqual(self.request(data={'jsonrpc': '2.0', 'method': 'notifications/initialized'})[::2], (202, b''))
        self.assertEqual(self.request(data={'jsonrpc': '2.0', 'method': 'ping'})[0], 202)

    def test_ping_and_tool_schema(self):
        self.assertEqual(self.request(data={'jsonrpc': '2.0', 'id': 9, 'method': 'ping'})[2]['result'], {})
        result = self.request(data={'jsonrpc': '2.0', 'id': 8, 'method': 'tools/list'})[2]
        self.assertEqual(result['id'], 8)
        tools = result['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['duet_list_jobs', 'duet_claim_job', 'duet_finish_job'])
        self.assertTrue(tools[0]['annotations']['readOnlyHint'])
        self.assertTrue(tools[1]['annotations']['destructiveHint'])
        self.assertFalse(tools[2]['inputSchema']['additionalProperties'])

    def test_http_task_lifecycle(self):
        job = self.ready()
        listed = json.loads(self.call('duet_list_jobs')[2]['result']['content'][0]['text'])
        self.assertEqual(listed['jobs'][0]['id'], job)
        self.assertNotIn('prompt', listed['jobs'][0])
        claimed = json.loads(self.call('duet_claim_job', {'id': job})[2]['result']['content'][0]['text'])
        finished = self.call('duet_finish_job', {'id': job, 'lease': claimed['lease'], 'result': 'Local HTTP synthetic test'})[2]['result']
        self.assertFalse(finished['isError'])
        self.assertEqual(self.store.get(job)['state'], 'completed')

    def test_quota_default_denies_worker_without_prompt_leak(self):
        self.store.pause(False)
        job = self.store.submit('Synthetic private title', 'private prompt sentinel')['id']
        with self.store.tx() as c:
            c.execute("UPDATE jobs SET state='queued' WHERE id=?", (job,))
        for name, args in (('duet_list_jobs', {}), ('duet_claim_job', {'id': job})):
            result = self.call(name, args)[2]['result']
            self.assertTrue(result['isError'])
            self.assertIn('Credit guard', result['content'][0]['text'])
            self.assertNotIn('private prompt sentinel', json.dumps(result))
        for name in ('credit', 'record_credit', 'duet_credit_record', 'disable_guard'):
            self.assertEqual(self.call(name)[2]['error']['code'], -32602)
        self.assertFalse(self.store.status()['quota']['eligible'])

    def test_http_finish_after_credit_invalidated(self):
        job = self.ready()
        claimed = json.loads(self.call('duet_claim_job', {'id': job})[2]['result']['content'][0]['text'])
        self.store.invalidate_credit()
        finished = self.call('duet_finish_job', {'id': job, 'lease': claimed['lease'],
                                                'result': 'Synthetic retained HTTP result'})[2]['result']
        self.assertFalse(finished['isError'])
        self.assertEqual(self.store.get(job)['state'], 'completed')

    def test_paused_is_tool_error(self):
        result = self.call('duet_list_jobs')[2]
        self.assertTrue(result['result']['isError'])
        self.assertNotIn('error', result)

    def test_worker_cannot_owner_actions(self):
        for name in ('submit', 'approve', 'pause', 'resume', 'get', 'auth_approve', 'duet_submit_job'):
            self.assertEqual(self.call(name)[2]['error']['code'], -32602)
        for path in ('/approve', '/auth/approve', '/pause', '/jobs', '/result'):
            self.assertEqual(self.request(path=path, data={})[0], 404)

    def test_rpc_errors(self):
        for data, expected in [([], -32600), ({}, -32600), ({'jsonrpc': '2.0', 'id': True, 'method': 'ping'}, -32600),
                               ({'jsonrpc': '2.0', 'id': 1, 'method': 'missing'}, -32601),
                               ({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': []}, -32602),
                               ({'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': {'extra': True}}, -32602),
                               ({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}, -32602)]:
            with self.subTest(data=data):
                self.assertEqual(self.request(data=data)[2]['error']['code'], expected)

    def test_tool_bad_arguments(self):
        for args in ({}, {'id': None}, {'id': []}, {'id': 'x', 'unknown': 'x'}, True):
            with self.subTest(args=args):
                result = self.call('duet_claim_job', args)[2]['result']
                self.assertTrue(result['isError'])
        self.assertTrue(self.call('duet_finish_job', {'id': 'x', 'lease': 'x', 'result': 'x', 'failed': 1})[2]['result']['isError'])

    def test_json_parse_errors(self):
        for raw in (b'{', b'{"id":1,"id":2}', b'NaN', b'\xff', b'[' * 2000):
            self.assertEqual(self.request(raw=raw)[2]['error']['code'], -32700)

    def test_body_bound_and_content_type(self):
        self.assertEqual(self.request(raw=b'x' * (128 * 1024 + 1))[0], 400)
        self.assertEqual(self.request(data={}, headers={'Content-Type': 'text/plain'})[0], 400)
        self.assertEqual(self.request(data={}, headers={'Transfer-Encoding': 'chunked'})[0], 400)

    def test_metadata_fixed_public_base_not_host(self):
        for path in ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp', '/.well-known/oauth-authorization-server'):
            status, _, data = self.request('GET', path, auth=False, headers={'Host': 'attacker.invalid', 'Forwarded': 'host=attacker.invalid;proto=http'})
            self.assertEqual(status, 200)
            self.assertNotIn('attacker', json.dumps(data))
            self.assertIn(BASE, json.dumps(data))

    def test_http_oauth_complete_flow(self):
        client_data = {'redirect_uris': [CALLBACK], 'client_name': 'HTTP fixture'}
        status, _, client = self.request(path='/register', data=client_data, auth=False)
        self.assertEqual(status, 201)
        data = self.authorise_data(client['client_id'])
        status, headers, _ = self.request('GET', '/authorize?' + urlencode(data), auth=False)
        self.assertEqual(status, 303)
        self.assertTrue(headers['Location'].startswith(BASE + '/authorize?request='))
        waiting_path = headers['Location'][len(BASE):]
        request = parse_qs(urlsplit(waiting_path).query)['request'][0]
        status, _, body = self.request('GET', waiting_path, auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'Waiting for the owner', body)
        self.assertIsNone(self.store.poll(request))
        self.store.approve_auth(request)
        status, headers, _ = self.request('GET', waiting_path, auth=False)
        self.assertEqual(status, 303)
        target = urlsplit(headers['Location'])
        self.assertEqual(target.scheme + '://' + target.netloc + target.path, CALLBACK)
        query = parse_qs(target.query)
        self.assertEqual(query['state'], [data['state']])
        grant = {'grant_type': 'authorization_code', 'code': query['code'][0], 'client_id': client['client_id'],
                 'redirect_uri': CALLBACK, 'code_verifier': VERIFIER, 'resource': BASE + '/mcp'}
        status, _, result = self.request(path='/token', raw=urlencode(grant).encode(), auth=False, headers={'Content-Type': 'application/x-www-form-urlencoded'})
        self.assertEqual(status, 200)
        self.assertNotIn('refresh_token', result)
        self.assertEqual(result['expires_in'], 86400)
        self.assertEqual(self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, headers={'Authorization': 'Bearer ' + result['access_token']})[2]['result'], {})
        self.assertEqual(self.request(path='/token', raw=urlencode(grant).encode(), auth=False, headers={'Content-Type': 'application/x-www-form-urlencoded'})[0], 400)

    def test_registration_callback_rejected_http(self):
        self.assertEqual(self.request(path='/register', data={'redirect_uris': ['https://evil.example']}, auth=False)[0], 400)
        self.assertEqual(self.request(path='/register', data={'redirect_uris': [CALLBACK], 'client_uri': 'https://evil.example'}, auth=False)[0], 400)

    def test_http_auth_unknown_repeated_and_missing_params(self):
        self.assertEqual(self.request('GET', '/authorize?request=x&request=y', auth=False)[0], 400)
        self.assertEqual(self.request('GET', '/authorize?client_id=x', auth=False)[0], 400)
        self.assertEqual(self.request('GET', '/authorize?request=%FF', auth=False)[0], 400)
        self.assertEqual(self.request(path='/token', raw=b'grant_type=refresh_token', auth=False, headers={'Content-Type': 'application/x-www-form-urlencoded'})[0], 400)

    def test_revoke_rejects_existing_bearer_http(self):
        self.store.revoke_all()
        self.assertEqual(self.request(data={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})[0], 401)

    def test_null_rpc_id(self):
        status, _, data = self.request(data={'jsonrpc': '2.0', 'id': None, 'method': 'ping'})
        self.assertEqual(status, 200)
        self.assertIsNone(data['id'])
        self.assertEqual(data['result'], {})

    def test_invalid_utf8_form_is_400(self):
        self.assertEqual(self.request(path='/token', raw=b'code=\xff', auth=False,
                                      headers={'Content-Type': 'application/x-www-form-urlencoded'})[0], 400)

    def test_malformed_target_is_400(self):
        # http.client refuses this target before sending; exercise the server with raw bytes.
        import socket
        with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=3) as sock:
            sock.sendall(b'GET http://[bad HTTP/1.0\r\nHost: bridge.example\r\n\r\n')
            response = http.client.HTTPResponse(sock)
            response.begin()
            self.assertEqual(response.status, 400)
            self.assertNotIn(b'Traceback', response.read())

    def test_surrogate_tool_argument_is_bounded_error(self):
        self.store.pause(False)
        result = self.call('duet_finish_job', {'id': 'x', 'lease': 'x', 'result': '\ud800'})[2]['result']
        self.assertTrue(result['isError'])
        self.assertEqual(self.request(path='/register', data={'redirect_uris': [CALLBACK], 'client_name': '\ud800'}, auth=False)[0], 400)

    def test_no_sensitive_request_logging(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.request('GET', '/no-such?secret=not-to-log', auth=False)
            self.request(path='/mcp', raw=b'synthetic-secret-body', headers={'Authorization': 'Bearer not-to-log'})
        self.assertEqual(out.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
