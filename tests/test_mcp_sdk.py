"""Optional official MCP client transport check; synthetic local data only."""
import asyncio
import json
import threading
import unittest

from server import Server
from tests.test_core import BASE, Fixture

try:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
    SDK_AVAILABLE = True
except ImportError:
    SDK_AVAILABLE = False


@unittest.skipUnless(SDK_AVAILABLE, 'Official MCP SDK is optional, not a runtime dependency')
class OfficialClientTests(Fixture):
    def test_official_client_task_roundtrip(self):
        job = self.ready()
        token = self.token()
        server = Server(('127.0.0.1', 0), self.store, BASE)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()

        async def exercise():
            async with create_mcp_http_client(headers={'Authorization': 'Bearer ' + token}) as http:
                async with streamable_http_client('http://127.0.0.1:%s/mcp' % server.server_port, http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as client:
                        initial = await client.initialize()
                        self.assertEqual(initial.server_info.name, 'duet-hermes-bridge')
                        tools = await client.list_tools()
                        self.assertEqual(len(tools.tools), 3)
                        listed = await client.call_tool('duet_list_jobs', {})
                        self.assertFalse(listed.is_error)
                        self.assertEqual(json.loads(listed.content[0].text)['jobs'][0]['id'], job)
                        claimed = await client.call_tool('duet_claim_job', {'id': job})
                        self.assertFalse(claimed.is_error)
                        lease = json.loads(claimed.content[0].text)['lease']
                        completed = await client.call_tool('duet_finish_job', {
                            'id': job, 'lease': lease,
                            'result': 'Synthetic official SDK roundtrip; not a Duet execution.'})
                        self.assertFalse(completed.is_error)
                        self.assertEqual(self.store.get(job)['state'], 'completed')
                        await client.send_ping()

        try:
            asyncio.run(asyncio.wait_for(exercise(), timeout=20))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            self.assertFalse(thread.is_alive())
