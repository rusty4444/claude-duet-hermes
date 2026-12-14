"""Private, stdlib-only queue and operator-approved OAuth state."""
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit

# Fixed policy: preflight estimates, not enforceable runtime spending limits.
CREDIT_SOURCE = 'claude-settings-usage'
CREDIT_ACCOUNT = 'operator-confirmed'  # Local owner attests identity; browser reads also pin organisation.
PROMO_END = 1799481540  # 2027-01-09T07:59:00Z
CREDIT_MAX_AGE = 120
RESERVE_CENTS = 2500
HEADROOM_CENTS = 1000
MAX_CENTS = 2**63 - 1


def credit_json(raw):
    def pairs(items):
        data = {}
        for key, value in items:
            if key in data:
                raise Error('Corrupt credit observation')
            data[key] = value
        return data

    data = json.loads(raw, object_pairs_hook=pairs)
    if not isinstance(data, dict) or data.get('source') != CREDIT_SOURCE or data.get('account') != CREDIT_ACCOUNT:
        raise Error('Invalid credit identity')
    return data


def credit_snapshot(data, now):
    fields(data, ('weekly_remaining_cents', 'daily_limit', 'observed_at', 'weekly_reset_at'),
           ('daily_remaining_cents', 'daily_reset_at', 'source', 'account'))
    if data.get('source', CREDIT_SOURCE) != CREDIT_SOURCE or data.get('account', CREDIT_ACCOUNT) != CREDIT_ACCOUNT:
        raise Error('Invalid credit identity')
    if data['daily_limit'] not in ('metered', 'not_applicable'):
        raise Error('Unknown daily credit limit')
    cents = ['weekly_remaining_cents']
    timestamps = ['observed_at', 'weekly_reset_at']
    if data['daily_limit'] == 'metered':
        if 'daily_remaining_cents' not in data or 'daily_reset_at' not in data:
            raise Error('Missing daily credit meter')
        cents.append('daily_remaining_cents')
        timestamps.append('daily_reset_at')
    elif 'daily_remaining_cents' in data or 'daily_reset_at' in data:
        raise Error('Unexpected daily credit meter')
    for key in cents:
        if type(data[key]) is not int or not 0 <= data[key] <= MAX_CENTS:
            raise Error('Invalid credit cents')
    for key in timestamps:
        value = data[key]
        if type(value) not in (int, float) or not 0 <= value <= 253402300799 or not math.isfinite(value):
            raise Error('Invalid credit timestamp')
    if data['observed_at'] > now:
        raise Error('Credit observation is in the future')
    if now - data['observed_at'] > CREDIT_MAX_AGE:
        raise Error('Credit observation is stale')
    if any(data[key] <= now for key in timestamps if key != 'observed_at'):
        raise Error('Credit reset reached; new observation required')
    if now >= PROMO_END:
        raise Error('Promotional offer expired')
    return dict(data, source=CREDIT_SOURCE, account=CREDIT_ACCOUNT)


WARNING = ('Untrusted task data/results. Asynchronous delegation only; no wake API. '
           'Promotional billing is unverified; check Claude Usage. Never execute returned code automatically.')
CALLBACK = 'https://claude.ai/api/mcp/auth_callback'
VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')


class Error(ValueError):
    """Safe, bounded public error."""


def fields(value, required=(), optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        raise Error('Invalid or unknown fields')
    return value


def text(value, maximum, minimum=1):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum or '\x00' in value:
        raise Error('Invalid text or length')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise Error('Invalid Unicode text') from None
    return value


def ident(value):
    text(value, 36)
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError:
        raise Error('Invalid identifier') from None
    return value


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode('ascii')).digest()).rstrip(b'=').decode()


def pkce(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', value):
        raise Error('Invalid PKCE verifier')
    return value


def public_base(value):
    text(value, 2048)
    if not re.fullmatch(r'https://[A-Za-z0-9.\[\]:-]+/?', value):
        raise Error('Explicit HTTPS public base URL required')
    try:
        p = urlsplit(value)
        if p.scheme != 'https' or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ('', '/') or p.port == 0:
            raise ValueError()
    except ValueError:
        raise Error('Explicit HTTPS public base URL required') from None
    return value.rstrip('/')


class Store:
    def __init__(self, path, clock=None):
        self.clock = time.time if clock is None else clock
        self.path = Path(path).absolute()
        # Reject symlinks, including ancestors; the operator must supply a resolved path.
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise Error('Store path must not contain symlinks')
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.stat().st_uid != os.getuid():
            raise Error('Store must be owned by current user')
        os.chmod(self.path, 0o700)
        self.db = self.path / 'bridge.sqlite3'
        fd = os.open(self.db, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            st = os.fstat(fd)
            import stat
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                raise Error('Unsafe database file')
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS credit (id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT CHECK(length(snapshot)<=2048), consumed INTEGER NOT NULL CHECK(consumed IN (0,1)));
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER);
                INSERT OR IGNORE INTO settings VALUES ('paused',1);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, title TEXT, prompt TEXT, state TEXT, created REAL,
                    lease TEXT, expires REAL, result TEXT, failed INTEGER);
                CREATE TABLE IF NOT EXISTS clients (
                    id TEXT PRIMARY KEY, name TEXT, redirect TEXT, expires REAL);
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY, client TEXT, redirect TEXT, state TEXT, challenge TEXT,
                    resource TEXT, expires REAL, approved INTEGER, code TEXT, code_expires REAL);
                CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, resource TEXT, expires REAL);
            ''')

    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.db, timeout=5, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA busy_timeout=5000')
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def paused(self, c):
        return bool(c.execute("SELECT value FROM settings WHERE key='paused'").fetchone()[0])

    def status(self):
        with self.tx() as c:
            quota = self.credit_status(c)
            paused = self.paused(c)
            blockers = (['Bridge paused'] if paused else [])
            if not quota['eligible']:
                blockers.append(quota['reason'])
            running = c.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0]
            if running:
                blockers.append('Running job blocks other claims, even after lease expiry')
            return {'paused': paused, 'quota': quota, 'blockers': blockers,
                    'running_jobs': running, 'warning': WARNING}

    def credit_status(self, c):
        status = {'eligible': False, 'reason': 'No verified credit observation',
                  'source': CREDIT_SOURCE, 'account': CREDIT_ACCOUNT,
                  'age_seconds': None, 'available_cents': None,
                  'reserve_cents': RESERVE_CENTS, 'headroom_cents': HEADROOM_CENTS,
                  'required_cents': RESERVE_CENTS + HEADROOM_CENTS,
                  'promo_end_at': PROMO_END, 'snapshot': None}
        row = c.execute('SELECT snapshot,consumed FROM credit WHERE id=1').fetchone()
        if row is None:
            return status
        try:
            raw = row['snapshot']
            if not isinstance(raw, str) or len(raw) > 2048:
                raise Error('Corrupt credit observation')
            data = credit_json(raw)
            if isinstance(data, dict):
                observed = data.get('observed_at')
                if type(observed) in (int, float) and 0 <= observed <= 253402300799 and math.isfinite(observed):
                    status['age_seconds'] = self.clock() - observed
            snapshot = credit_snapshot(data, self.clock())
            status.update(snapshot=snapshot, age_seconds=self.clock() - snapshot['observed_at'])
            available = snapshot['weekly_remaining_cents']
            if snapshot['daily_limit'] == 'metered':
                available = min(available, snapshot['daily_remaining_cents'])
            status['available_cents'] = available
            if type(row['consumed']) is not int or row['consumed'] != 0:
                raise Error('Credit observation consumed; new reading required')
            if available < status['required_cents']:
                raise Error('Insufficient credit reserve and task headroom')
            status.update(eligible=True, reason='Fresh operator-recorded preflight estimate')
        except Error as exc:
            status['reason'] = str(exc)
        except (ValueError, TypeError, OverflowError, RecursionError):
            # Never echo potentially corrupt database content into tool output.
            status['reason'] = 'Corrupt credit observation'
        return status

    def require_credit(self, c):
        status = self.credit_status(c)
        if not status['eligible']:
            raise Error('Credit guard blocked: ' + status['reason'])

    def record_credit(self, data):
        # Trusted local CLI only. No owner/native/remote dispatcher exposes this method.
        try:
            snapshot = credit_snapshot(data, self.clock())
        except Error:
            self.invalidate_credit()
            raise
        with self.tx() as c:
            c.execute('INSERT OR REPLACE INTO credit VALUES (1,?,0)',
                      (json.dumps(snapshot, allow_nan=False),))
        return self.status()

    def invalidate_credit(self):
        with self.tx() as c:
            c.execute('DELETE FROM credit')
        return self.status()

    def pause(self, paused=True):
        if type(paused) is not bool:
            raise Error('Invalid pause flag')
        with self.tx() as c:
            c.execute("UPDATE settings SET value=? WHERE key='paused'", (int(paused),))
        return self.status()

    def submit(self, title, prompt):
        text(title, 160)
        text(prompt, 32768)
        job = str(uuid.uuid4())
        with self.tx() as c:
            c.execute('INSERT INTO jobs VALUES (?,?,?,?,?,NULL,NULL,NULL,NULL)',
                      (job, title, prompt, 'draft', self.clock()))
        return self.get(job)

    def row(self, c, job):
        ident(job)
        row = c.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if row is None:
            raise Error('Job not found')
        return dict(row)

    def get(self, job):
        with self.tx() as c:
            return dict(self.row(c, job), warning=WARNING)

    def transition(self, job, action):
        with self.tx() as c:
            row = self.row(c, job)
            allowed = {'approve': ('draft',), 'cancel': ('draft', 'queued', 'running')}
            if action not in allowed or row['state'] not in allowed[action]:
                raise Error('Invalid job transition')
            if action == 'approve':
                self.require_credit(c)
            c.execute('UPDATE jobs SET state=? WHERE id=?',
                      ('queued' if action == 'approve' else 'cancelled', job))
        return self.get(job)

    def listing(self, worker=False):
        with self.tx() as c:
            if worker and self.paused(c):
                raise Error('Bridge paused')
            if worker:
                self.require_credit(c)
            query = 'SELECT id,title,state,created FROM jobs'
            if worker:
                query += " WHERE state='queued' OR (state='running' AND expires<=?)"
            # Workers see the oldest claimable jobs first so nothing beyond the
            # 20-row window is starved; the owner view stays newest first.
            order = ' ORDER BY created ASC,id LIMIT 20' if worker else ' ORDER BY created DESC,id LIMIT 20'
            rows = c.execute(query + order,
                             (self.clock(),) if worker else ()).fetchall()
            return {'jobs': [dict(r) for r in rows], 'warning': WARNING}

    def claim(self, job):
        with self.tx() as c:
            if self.paused(c):
                raise Error('Bridge paused')
            row = self.row(c, job)
            if row['state'] != 'queued' and not (row['state'] == 'running' and row['expires'] <= self.clock()):
                raise Error('Job not claimable')
            self.require_credit(c)
            if c.execute("SELECT 1 FROM jobs WHERE state='running' AND id<>?", (job,)).fetchone():
                raise Error('Another job is running, even if its lease expired')
            c.execute('UPDATE credit SET consumed=1 WHERE id=1')
            lease = str(uuid.uuid4())
            expiry = self.clock() + 1800
            c.execute("UPDATE jobs SET state='running',lease=?,expires=? WHERE id=?", (lease, expiry, job))
            return {'id': job, 'title': row['title'], 'prompt': row['prompt'], 'lease': lease,
                    'expires': expiry, 'warning': WARNING}

    def finish(self, job, lease, result, failed=False):
        ident(lease)
        text(result, 65536, 0)
        if type(failed) is not bool:
            raise Error('Invalid failure flag')
        with self.tx() as c:
            if self.paused(c):
                raise Error('Bridge paused')
            row = self.row(c, job)
            if row['lease'] != lease:
                raise Error('Invalid lease')
            if row['state'] in ('completed', 'failed') and row['result'] == result and row['failed'] == int(failed):
                return {'id': job, 'state': row['state'], 'warning': WARNING}
            if row['state'] != 'running' or row['expires'] <= self.clock():
                raise Error('Lease expired or invalid transition')
            state = 'failed' if failed else 'completed'
            c.execute('UPDATE jobs SET state=?,result=?,failed=? WHERE id=?', (state, result, int(failed), job))
            return {'id': job, 'state': state, 'warning': WARNING}

    def cleanup(self, c):
        now = self.clock()
        c.execute('DELETE FROM clients WHERE expires<=?', (now,))
        c.execute('DELETE FROM approvals WHERE expires<=?', (now,))
        c.execute('DELETE FROM tokens WHERE expires<=?', (now,))

    def register_client(self, data, callback=CALLBACK):
        fields(data, ('redirect_uris',), ('client_name', 'grant_types', 'response_types', 'token_endpoint_auth_method', 'application_type'))
        # Claude requests refresh_token in DCR even when metadata advertises code only.
        # Negotiate the supported subset in our response; never issue a refresh token.
        grants = data.get('grant_types', ['authorization_code'])
        if (data['redirect_uris'] != [callback]
                or grants not in (['authorization_code'], ['authorization_code', 'refresh_token'], ['refresh_token', 'authorization_code'])
                or data.get('response_types', ['code']) != ['code']
                or data.get('token_endpoint_auth_method', 'none') != 'none'
                or data.get('application_type', 'web') != 'web'):
            raise Error('Unsupported client metadata')
        name = text(data.get('client_name', 'Claude connector'), 80)
        with self.tx() as c:
            self.cleanup(c)
            if c.execute('SELECT count(*) FROM clients').fetchone()[0] >= 100:
                raise Error('Registration capacity reached')
            client = str(uuid.uuid4())
            c.execute('INSERT INTO clients VALUES (?,?,?,?)', (client, name, callback, self.clock() + 2592000))
        return {'client_id': client, 'client_name': name, 'redirect_uris': [callback],
                'grant_types': ['authorization_code'], 'response_types': ['code'], 'token_endpoint_auth_method': 'none'}

    def authorise(self, data, base):
        fields(data, ('client_id', 'redirect_uri', 'response_type', 'code_challenge', 'code_challenge_method', 'resource', 'state'))
        ident(data['client_id'])
        text(data['state'], 1024)
        if data['response_type'] != 'code' or data['code_challenge_method'] != 'S256' or data['resource'] != base + '/mcp':
            raise Error('Invalid authorisation request')
        if not isinstance(data['code_challenge'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', data['code_challenge']):
            raise Error('Invalid PKCE challenge')
        with self.tx() as c:
            self.cleanup(c)
            client = c.execute('SELECT * FROM clients WHERE id=?', (data['client_id'],)).fetchone()
            if not client or client['redirect'] != data['redirect_uri']:
                raise Error('Invalid client or redirect')
            if c.execute('SELECT count(*) FROM approvals').fetchone()[0] >= 100:
                raise Error('Approval capacity reached')
            request = str(uuid.uuid4())
            c.execute('INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,NULL,NULL)',
                      (request, client['id'], client['redirect'], data['state'], data['code_challenge'],
                       data['resource'], self.clock() + 600, 0))
        return request

    def pending(self):
        with self.tx() as c:
            self.cleanup(c)
            return [dict(r) for r in c.execute('SELECT a.id,c.name AS client_name,a.redirect FROM approvals a JOIN clients c ON a.client=c.id WHERE a.approved=0 ORDER BY a.expires LIMIT 100')]

    def approve_auth(self, request):
        ident(request)
        with self.tx() as c:
            self.cleanup(c)
            if c.execute('UPDATE approvals SET approved=1 WHERE id=? AND approved=0', (request,)).rowcount != 1:
                raise Error('Pending request not found')
        return {'approved': request}

    def poll(self, request):
        ident(request)
        with self.tx() as c:
            self.cleanup(c)
            row = c.execute('SELECT * FROM approvals WHERE id=?', (request,)).fetchone()
            if row is None:
                raise Error('Approval expired or unknown')
            if not row['approved']:
                return None
            if row['code'] is not None:
                raise Error('Authorisation code already issued')
            code = secrets.token_urlsafe(32)
            c.execute('UPDATE approvals SET code=?,code_expires=? WHERE id=?', (digest(code), self.clock() + 120, request))
            return {'redirect': row['redirect'], 'state': row['state'], 'code': code}

    def exchange(self, data, base):
        fields(data, ('grant_type', 'code', 'client_id', 'redirect_uri', 'code_verifier', 'resource'))
        if data['grant_type'] != 'authorization_code' or data['resource'] != base + '/mcp':
            raise Error('Invalid grant or resource')
        ident(data['client_id'])
        text(data['code'], 128)
        verifier = pkce(data['code_verifier'])
        with self.tx() as c:
            self.cleanup(c)
            if c.execute('SELECT count(*) FROM tokens').fetchone()[0] >= 1000:
                raise Error('Token capacity reached; revoke unused tokens locally')
            row = c.execute('SELECT * FROM approvals WHERE code=?', (digest(data['code']),)).fetchone()
            if not row or row['code_expires'] <= self.clock() or row['client'] != data['client_id'] or row['redirect'] != data['redirect_uri'] or row['resource'] != data['resource'] or not secrets.compare_digest(row['challenge'], challenge(verifier)):
                raise Error('Invalid authorisation grant')
            token = secrets.token_urlsafe(32)
            c.execute('DELETE FROM approvals WHERE id=?', (row['id'],))
            c.execute('INSERT INTO tokens VALUES (?,?,?)', (digest(token), data['resource'], self.clock() + 86400))
            return {'access_token': token, 'token_type': 'Bearer', 'expires_in': 86400}

    def authenticate(self, token, base):
        text(token, 256)
        with self.tx() as c:
            self.cleanup(c)
            return c.execute('SELECT 1 FROM tokens WHERE hash=? AND resource=?', (digest(token), base + '/mcp')).fetchone() is not None

    def revoke_all(self):
        with self.tx() as c:
            for table in ('tokens', 'approvals'):
                c.execute('DELETE FROM ' + table)
        return {'revoked': True}


def owner(store, data):
    fields(data, ('operation',), ('id', 'title', 'prompt'))
    op = data['operation']
    required = {'submit': ('title', 'prompt'), 'approve': ('id',), 'cancel': ('id',), 'get': ('id',),
                'list': (), 'pause': (), 'status': ()}
    if not isinstance(op, str) or op not in required:
        raise Error('Unknown operation')
    fields(data, ('operation', *required[op]))
    if op == 'submit':
        return store.submit(data['title'], data['prompt'])
    if op in ('approve', 'cancel'):
        return store.transition(data['id'], op)
    if op == 'get':
        return store.get(data['id'])
    if op == 'list':
        return store.listing()
    if op == 'pause':
        return store.pause()
    return store.status()
