# Claude Duet Hermes

An asynchronous, owner-approved task adapter between Hermes Agent and Claude Duet.
It is **not an inference provider**: it does not change Hermes model routing or
spend through Claude Code, Cowork or API inference. Duet executes tasks only after
a manual kickoff in Claude. Queuing a job does not wake Claude.

This independent project is not endorsed by Anthropic or Nous Research. It was
developed with AI assistance; review it before exposing a connector to the internet.
MIT licensed. No credentials, browser profiles or deployment runners are included.

## Boundaries before installation

* Each task starts as a draft. Only the local owner can approve it for sharing.
* OAuth access also requires the owner's approval of the specific pending request.
  PKCE S256, exact Claude callback and resource binding are enforced. Access tokens
  expire after 24 hours; no refresh tokens are issued.
* Credit preflight fails closed: a fresh official Usage observation, at most 120
  seconds old, US$25 reserve plus US$10 estimated headroom, weekly and applicable
  daily allowance, one observation per claim. Unknown daily limits block claims.
* **This is not a hard spending cap.** A running task can consume more than its
  estimate and fall through to ordinary plan usage. Do not enable extra usage or
  purchase credits based on this adapter.
* Promotional credits are conditional on the account, offer and dates. There is
  no promise that every user receives US$500 or any allowance. This release stops
  new approvals/claims at 2027-01-09T07:59:00Z, or earlier provider expiry. It does
  not infer an extension or refill at reset. Once expired it remains blocked.
* Returned text/code is untrusted. Nothing is automatically executed or applied.
  There is no remote shell, file upload or deployment function.

## Requirements

Python 3.10+ on Linux/macOS with SQLite (stdlib-only runtime). The core is also
compatibility-tested on Python 3.9. Optional browser reading needs Node 22+ and an
already-running, locally owned, signed-in CDP browser. Optional SDK tests use
`requirements-test.txt`, separately from runtime dependencies.

## Install the native Hermes plugin

Clone this repository into the **plugin-name** directory, which deliberately
remains `duet-hermes-bridge` even though the repository is `claude-duet-hermes`:

```sh
git clone https://github.com/rusty4444/claude-duet-hermes.git "$HOME/.hermes/plugins/duet-hermes-bridge"
hermes plugins doctor "$HOME/.hermes/plugins/duet-hermes-bridge" --ci
hermes plugins enable duet-hermes-bridge
```

For a named profile, use that profile's plugin directory and run Hermes under that
profile. A new session exposes `duet_bridge`; registration itself creates no store.
No gateway restart is required just to expose the tool to a new conversation.
The native adapter resolves `plugin_data_dir` on each call, preserving profile
isolation. Do not share stores between unrelated profiles/accounts.

## Owner CLI and MCP connector

Run from the plugin directory. Resolve the existing parent path before choosing
`STORE`: store paths containing symlinks are rejected. The store is private (0700),
the database 0600. Use the same absolute resolved store for CLI and native plugin.

```sh
STORE="$HOME/.hermes/plugin-data/duet-hermes-bridge"
python3 -B cli.py --store "$STORE" status
python3 -B cli.py --store "$STORE" serve --public-base https://bridge.example.com
```

The default listener is `127.0.0.1:8765`. Arrange your own HTTPS reverse proxy to
that loopback origin, with a fixed canonical public origin and bounded requests.
Do not expose CDP or the plain HTTP origin to the internet. No tunnel or system
service setup is bundled. Keep proxy request/query/header logs disabled or redact
them: OAuth redirect URLs and bearer headers are sensitive.

Add `https://bridge.example.com/mcp` as a Claude custom MCP connector. Initiate
OAuth yourself, inspect the pending request locally, and approve only its ID:

```sh
python3 -B cli.py --store "$STORE" auth pending
python3 -B cli.py --store "$STORE" auth approve REQUEST_UUID
# Revoke all access if needed:
python3 -B cli.py --store "$STORE" auth revoke-all
```

Pending approval is not an authenticated identity assertion: approve only a
request from the connection you just initiated. Never approve unsolicited requests.
Do not post OAuth URLs, codes, tokens or database files in issues.

## Optional fresh Usage reader

The undocumented Claude web Usage response can change without notice. This reader
is an optional conservative convenience, not an official API or billing proof.
It does not sign in, launch a browser, navigate/reload tabs, extract authentication
material, export cookies, redeem anything or modify your account.

1. Independently arrange an operator-owned, loopback-only CDP browser session. Sign
   in yourself and park exactly one tab at `https://claude.ai/robots.txt`. Treat
   access to CDP as access to that signed-in browser; use a dedicated profile.
2. Independently confirm your organisation UUID; there is no automatic discovery or
   first-organisation fallback. Copy the example locally (never commit the result):

```sh
mkdir -p "$HOME/.config/claude-duet-hermes"
chmod 700 "$HOME/.config/claude-duet-hermes"
cp examples/config.example.json "$HOME/.config/claude-duet-hermes/config.json"
chmod 600 "$HOME/.config/claude-duet-hermes/config.json"
# Edit organisation_uuid and the literal loopback cdp_base locally.
node browser/claude_usage.mjs
python3 -B ops/refresh_credit.py --store "$STORE"
```

Both commands accept `--config PATH`. The refresh command defaults its store to
`$HERMES_HOME/plugin-data/duet-hermes-bridge` (`~/.hermes` if unset); explicitly pass
`--store` for a named profile or different location. It invalidates that store's
previous observation **before** loading configuration or collecting anything.
It then runs its own fresh standalone collector and the local CLI, never a dashboard
cache. Missing config, unavailable Node/browser, redirects, malformed data, wrong
organisation or unknown daily caps leave credit blocked. `node` must be on PATH.
The reader emits sanitised credit data and the configured organisation ID; keep
its output private. No personal account default is embedded in the source.

## Task workflow (manual, no auto-wake)

1. Submit a self-contained text prompt through `duet_bridge` or the CLI. Exclude
   credentials and unnecessary private material. Submitting is not consent to share.
2. Obtain a fresh Usage reading with the refresh command. Check status. Approve the
   individual draft only with authority to share its contents with Duet.
3. Resume locally (`python3 -B cli.py --store "$STORE" resume`). Refresh again if
   the observation is stale before asking Duet to claim. Do not wake Duet if blocked.
4. In Duet, manually ask it to use only the bridge, list/claim the approved job,
   work inside Duet (no Claude Code/Cowork/API inference), finish with the returned
   lease, then stop. There is no verified unattended pickup or periodic wake API.
5. Retrieve with `get`, independently verify the result and review any suggested
   code before applying it. A completion row is not proof of correctness or billing.

The CLI offers `submit --title TEXT [--prompt TEXT]` (otherwise bounded stdin),
`approve ID`, `list`, `get ID`, `cancel ID`, `pause`, `resume`, `status` and local
`auth`/`credit` controls. The native tool deliberately cannot resume, approve OAuth,
set credit or bypass the guard. Remote MCP exposes only list/claim/finish.

## Tests

```sh
python3 -B -m unittest discover -s tests -v
node --test tests/*.test.mjs
# In a separate test virtual environment (optional SDK roundtrip):
python3 -m pip install -r requirements-test.txt
python3 -B -m unittest discover -s tests -v
```

All fixtures are synthetic. Tests need neither a browser nor a real configuration,
provider account or live plugin store. SDK absence produces an explicit skipped
test, not a fake transport pass. CI tests Python 3.10 and 3.12, plus Node 22; a
separate Python 3.12 SDK job requires the optional SDK. Temporary test roots use
the resolved platform scratch directory (`TMPDIR` can override it).

See [security](SECURITY.md), [architecture](docs/ARCHITECTURE.md),
[credit guard](docs/CREDIT_GUARD.md) and [third-party notices](THIRD_PARTY_NOTICES).
