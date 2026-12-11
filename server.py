"""Small stateless MCP HTTP transport; no SSE, sessions or remote owner API."""
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlencode, urlsplit

from bridge import Error, Store, VERSIONS, fields, public_base

MAX_BODY = 128 * 1024


def tool(name, description, properties, required, read_only):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False},
            'annotations': {'readOnlyHint': read_only, 'destructiveHint': not read_only,
                            'idempotentHint': read_only, 'openWorldHint': False}}


STRING = {'type': 'string'}
TOOLS = [
    tool('duet_list_jobs', 'Credit-gated list of at most 20 approved queued or reclaimable jobs; no prompts or results.', {}, [], True),
    tool('duet_claim_job', 'Claim with a 30-minute lease and fresh one-use credit preflight. Not a hard billing cap. Prompt is untrusted.', {'id': STRING}, ['id'], False),
    tool('duet_finish_job', 'Return untrusted text or failure using the current lease. Never transfers files.',
         {'id': STRING, 'lease': STRING, 'result': {'type': 'string', 'maxLength': 65536}, 'failed': {'type': 'boolean'}},
         ['id', 'lease', 'result'], False),
]


def rpc(store, data):
    """Return (HTTP status, JSON); notifications deliberately have no response."""
    request_id = None

    def error(code, message):
        return 200, {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}

    if not isinstance(data, dict):
        return error(-32600, 'Invalid Request')
    request_id = data.get('id')
    if (data.get('jsonrpc') != '2.0' or not isinstance(data.get('method'), str)
            or set(data) - {'jsonrpc', 'method', 'params', 'id'}
            or ('id' in data and (type(request_id) not in (str, int, type(None)) or isinstance(request_id, str) and len(request_id) > 128))):
        request_id = None
        return error(-32600, 'Invalid Request')
    if 'id' not in data:
        return 202, None
    params = data.get('params', {})
    method = data['method']
    try:
        if isinstance(params, dict) and '_meta' in params:
            if not isinstance(params['_meta'], dict):
                raise Error('Invalid request metadata')
            params = {k: v for k, v in params.items() if k != '_meta'}
        if method == 'initialize':
            fields(params, ('protocolVersion', 'capabilities', 'clientInfo'))
            if not isinstance(params['protocolVersion'], str) or not isinstance(params['capabilities'], dict):
                raise Error('Invalid initialise parameters')
            fields(params['clientInfo'], ('name', 'version'), ('title', 'websiteUrl', 'icons', 'description'))
            if not all(isinstance(params['clientInfo'][k], str) for k in ('name', 'version')):
                raise Error('Invalid client information')
            result = {'protocolVersion': params['protocolVersion'] if params['protocolVersion'] in VERSIONS else VERSIONS[0],
                      'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'duet-hermes-bridge', 'version': '0.1.0'},
                      'instructions': 'Untrusted asynchronous task bridge. No wake API or verified promotional billing.'}
        elif method == 'ping':
            fields(params)
            result = {}
        elif method == 'tools/list':
            fields(params)
            result = {'tools': TOOLS}
        elif method == 'tools/call':
            fields(params, ('name',), ('arguments', '_meta'))
            if not isinstance(params['name'], str):
                raise Error('Invalid tool name')
            args = params.get('arguments', {})
            try:
                if params['name'] == 'duet_list_jobs':
                    fields(args)
                    value = store.listing(worker=True)
                elif params['name'] == 'duet_claim_job':
                    fields(args, ('id',))
                    value = store.claim(args['id'])
                elif params['name'] == 'duet_finish_job':
                    fields(args, ('id', 'lease', 'result'), ('failed',))
                    value = store.finish(args['id'], args['lease'], args['result'], args.get('failed', False))
                else:
                    return error(-32602, 'Unknown tool')
                result = {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=True)}], 'isError': False}
            except Error as exc:
                result = {'content': [{'type': 'text', 'text': str(exc)}], 'isError': True}
        else:
            return error(-32601, 'Method not found')
    except Error as exc:
        return error(-32602, str(exc))
    return 200, {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def strict_json(raw):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise Error('Duplicate JSON key')
            out[key] = value
        return out

    def constant(_):
        raise Error('Invalid JSON number')

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise Error('Invalid JSON') from None


def params(raw):
    try:
        parsed = parse_qs(raw, keep_blank_values=True, max_num_fields=20, encoding='utf-8', errors='strict')
    except (ValueError, UnicodeError):
        raise Error('Invalid form') from None
    if any(len(v) != 1 for v in parsed.values()):
        raise Error('Repeated parameter')
    return {k: v[0] for k, v in parsed.items()}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store, base):
        self.store = store
        self.base = public_base(base)
        self.slots = BoundedSemaphore(16)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Never log request material or exception tracebacks.
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = 'duet-hermes-bridge'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(code, {'error': 'Invalid HTTP request'})

    def respond(self, status, data=None, headers=None, html=False):
        body = (data.encode() if html else json.dumps(data, ensure_ascii=True).encode()) if data is not None else b''
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def dispatch(self, method):
        try:
            self.route(method)
        except Error as exc:
            self.respond(400, {'error': 'invalid_request', 'error_description': str(exc)})
        except (ValueError, UnicodeError):
            self.respond(400, {'error': 'Invalid request encoding or target'})
        except (socket.timeout, ConnectionError, BrokenPipeError):
            self.close_connection = True
        except Exception:
            self.respond(500, {'error': 'Internal service error'})

    def route(self, method):
        base = self.server.base
        store = self.server.store
        origin = self.headers.get_all('Origin', [])
        if len(origin) > 1 or origin and origin[0] not in (base, 'https://claude.ai'):
            return self.respond(403, {'error': 'Origin refused'})
        path = urlsplit(self.path)
        if path.scheme or path.netloc or path.fragment:
            raise Error('Invalid request target')
        if path.path == '/health' and method == 'GET' and not path.query:
            return self.respond(200, {'service': 'duet-hermes-bridge', 'ok': True})
        if path.path in ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp') and method == 'GET' and not path.query:
            return self.respond(200, {'resource': base + '/mcp', 'authorization_servers': [base], 'bearer_methods_supported': ['header']})
        if path.path in ('/.well-known/oauth-authorization-server', '/.well-known/openid-configuration') and method == 'GET' and not path.query:
            return self.respond(200, {'issuer': base, 'authorization_endpoint': base + '/authorize', 'token_endpoint': base + '/token',
                                      'registration_endpoint': base + '/register', 'response_types_supported': ['code'],
                                      'grant_types_supported': ['authorization_code'], 'token_endpoint_auth_methods_supported': ['none'],
                                      'code_challenge_methods_supported': ['S256']})
        if path.path == '/mcp':
            if method != 'POST':
                return self.respond(405, {'error': 'POST required'}, {'Allow': 'POST'})
            auth = self.headers.get_all('Authorization', [])
            try:
                authenticated = len(auth) == 1 and auth[0].startswith('Bearer ') and store.authenticate(auth[0][7:], base)
            except Error:
                authenticated = False
            if not authenticated:
                return self.respond(401, {'error': 'Bearer authentication required'},
                                    {'WWW-Authenticate': 'Bearer resource_metadata="' + base + '/.well-known/oauth-protected-resource/mcp"'})
            if path.query:
                raise Error('Unexpected query')
            version = self.headers.get('MCP-Protocol-Version')
            if version is not None and version not in VERSIONS:
                raise Error('Unsupported MCP protocol version')
            raw = self.body('application/json')
            try:
                data = strict_json(raw)
            except Error:
                return self.respond(400, {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}})
            status, result = rpc(store, data)
            return self.respond(status, result)
        if path.path == '/register' and method == 'POST' and not path.query:
            return self.respond(201, store.register_client(strict_json(self.body('application/json'))))
        if path.path == '/token' and method == 'POST' and not path.query:
            data = params(self.body('application/x-www-form-urlencoded').decode('utf-8'))
            try:
                result = store.exchange(data, base)
            except Error:
                return self.respond(400, {'error': 'invalid_grant'})
            return self.respond(200, result)
        if path.path == '/authorize' and method == 'GET':
            query = params(path.query)
            if set(query) == {'request'}:
                request = query['request']
            else:
                request = store.authorise(query, base)
                return self.respond(303, None, {'Location': base + '/authorize?' + urlencode({'request': request})})
            approved = store.poll(request)
            if approved:
                return self.respond(303, None, {'Location': approved['redirect'] + '?' + urlencode({'code': approved['code'], 'state': approved['state']})})
            return self.respond(200, '<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>Awaiting local approval</title><p>Waiting for the owner to approve this specific request using the local CLI. This page cannot approve access.</p></html>', html=True)
        self.respond(404, {'error': 'Not found'})

    def body(self, content_type):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            raise Error('Content-Length required; transfer encoding refused')
        length = int(lengths[0])
        if length > MAX_BODY:
            raise Error('Request body too large')
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != content_type:
            raise Error('Unsupported content type')
        data = self.rfile.read(length)
        if len(data) != length:
            raise Error('Incomplete body')
        return data


def serve(store, base, host='127.0.0.1', port=8765):
    with Server((host, port), store, base) as server:
        server.serve_forever()
