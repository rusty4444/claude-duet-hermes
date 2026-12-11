# Architecture

```text
Hermes native tool / local CLI -> private SQLite queue
                                      ^
Claude Duet -> HTTPS proxy -> MCP/OAuth HTTP server

existing local CDP robots tab -> fixed Usage GET -> sanitised observation
          ^                                        |
          +------- standalone Node reader ----------+
                    local refresh -> CLI credit record
```

Python runtime modules (`bridge.py`, `server.py`, `cli.py`, `__init__.py`) use only
the standard library. No model provider integration or autonomous scheduler exists.
Plugin registration is side-effect free; storage resolves per native invocation.
The tool and manifest keep `duet-hermes-bridge` / `duet_bridge` identifiers for
interoperability. The source repository has no dependency on a personal dashboard.

## Queue contract

New stores start paused with no credit observation. Draft -> explicitly approved
queued -> claimed running -> completed/failed. Owner cancellation is allowed for
draft/queued/running jobs. Each claim obtains a 30-minute lease. Stale leases cannot
finish or overwrite reclaimed work; identical duplicate completion is idempotent.
An outstanding running job blocks different claims even when its lease expires.
Cancel it deliberately or reclaim that same job using a new preflight.

Transactions use `BEGIN IMMEDIATE`, finite SQLite busy timeouts and atomic
one-observation consumption, preventing concurrent double claims. Lists return at
most 20 summaries without prompts; only a successful claim returns the prompt.
Results are bounded text. They are never evaluated or automatically applied.

## Transport and OAuth

Remote MCP provides `duet_list_jobs`, `duet_claim_job`, `duet_finish_job`; no owner
operations. JSON HTTP is stateless: no SSE/session stream. `_meta` request dictionaries
and supported client metadata are accepted; unknown fields remain rejected.
Unsupported methods/arguments return protocol errors; operation failures return
MCP tool errors. HTTP bodies and concurrency are bounded. This is a deliberately
small protocol subset, not a general-purpose OAuth/MCP framework.

Dynamic registration negotiates authorization_code only even when Claude requests
refresh_token. Only `https://claude.ai/api/mcp/auth_callback` is supported. A local
operator approves each request within ten minutes. Codes expire in two minutes,
are hashed at rest and single use. Tokens are hashed and resource-bound, expire in
24 hours, and can all be revoked locally. There is no refresh grant or remote
approval route. Keep an HTTPS origin such as `https://bridge.example.com` stable.

## Optional collector trust boundary

Node 22's built-in fetch/WebSocket APIs attach to an existing local browser. Only
`Runtime.evaluate` of the fixed read expression is sent. The expression reads
`maple_sundial` from the configured organisation's Usage endpoint. Browser session
credentials remain in the browser. Unrecognised fields never enter the CLI record.
No redemption, browser launch, navigation, Google login automation, token discovery
or dashboard transport is included. A malicious local browser is not authenticated
by this transport and remains a trusted local prerequisite.

Tests exercise synthetic state, HTTP/PKCE, concurrency, permissions, profile storage,
reader configuration/transport and optional official SDK roundtrips. They do not
establish live Duet availability, promotional eligibility or per-job attribution.
