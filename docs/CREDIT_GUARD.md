# Conservative credit preflight

This guard is an estimate, **not a hard billing cap**. It cannot interrupt a running
Duet task at a threshold or prove promotional attribution. Ordinary plan usage may
be consumed after the promotion is exhausted mid-task. There is no paid fallback
purchase, automatic extension or extra-usage enablement in this repository.

## Fixed policy

* Source identity: `claude-settings-usage`; local attestation: `operator-confirmed`.
* Original observed timestamp <=120 seconds old and not in the future.
* At least 3500 cents: 2500 reserve + 1000 estimated task headroom.
* Smaller of weekly and applicable daily remaining allowance is used.
* Daily status must explicitly be metered or not applicable; unknown blocks.
* Provider reset reached -> new read, never inferred refill.
* One reading is consumed atomically by one successful claim. Failed transactions
  roll consumption back. Approval does not consume it, so refresh before kickoff.
* Conservative built-in end: 2027-01-09T07:59:00Z. No observation can extend it.
  Refresh also clamps the record's reset to the earlier provider `ends_at`.
* No credit setter or bypass is exposed to the native tool or remote MCP.
* Finish/cancel/retrieve remain possible after credit disappears (subject to pause
  and lease rules), preserving access to results without authorising new work.

## Fresh adapter

`python3 -B ops/refresh_credit.py --store RESOLVED_PRIVATE_STORE [--config PATH]`
invalidates the exact target before reading config, runs its standalone collector,
requires available/started/not-listed-only and known daily status, preserves the
original fetched time, floors remaining dollars to cents and records via local CLI.
Collector/parse/configuration/Node/browser failures leave no authorised observation.
The store defaults to the current HERMES_HOME's plugin-data path, not another profile.
Always use `--store` to target a custom/native profile store explicitly.

Only the configured canonical organisation UUID is used. There is no first-org
fallback. The reader accepts `maple_sundial` only with internally consistent money,
utilisation, dates, state and daily fields; strips unrelated fields; and emits only
bounded safe error codes. Unknown/missing data is not evidence of remaining credit.
A browser reading requires an already-signed-in, loopback CDP session parked at the
Claude robots URL. This undocumented web surface may stop working at any time.

## Manual local recovery (trusted owner only)

If the optional reader is unavailable, leave work blocked unless you can personally
read the official Claude Usage page, confirm the right account, active promotion,
earlier expiry, weekly balance and explicit daily-cap status. Use local
`cli.py --store STORE credit record --help` for the required integer-cent and epoch
fields. Record the original observation time; never replay cached readings or
refresh timestamps. Clamp weekly reset to any earlier offer end. Unknown daily cap
must not be recorded as not applicable. The local record command is an attestation,
not an independent validation of what you saw. It cannot extend the built-in end.

`cli.py --store STORE credit invalidate` deletes the observation immediately.
`status` reports blockers even while paused. A successful read does not resume the
queue or claim a job. No wake API is called and no promotional billing is promised.
