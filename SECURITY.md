# Security

This is a small owner-operated adapter, not a multi-tenant service. Keep the
machine, OS user, plugin directories, configuration, CDP and SQLite store trusted.
A process running as the same user can bypass local policy or read the database;
filesystem permissions are not a sandbox. Do not give untrusted agents local CLI
or filesystem access to the store. A compromise of the browser/CDP is outside the
collector's sanitisation boundary.

## Exposure and authentication

* Keep the listener on loopback behind your own HTTPS proxy; configure the public
  origin explicitly. Forwarded/Host headers never select OAuth endpoints.
* Exact Claude callback, S256 PKCE, single-use short-lived codes, resource-bound
  hashed bearer tokens and local owner approval are required. No refresh tokens.
* Initiate connector login yourself and approve only that pending request. Public
  registration is not proof of user identity. Do not bulk-approve pending requests.
* The remote client cannot submit tasks, approve jobs/OAuth, resume, set credit,
  run shell commands or transfer files. Owner approval is a separate local boundary.
* Registration, approval and token capacities are bounded, but no application
  rate limiter or full internet-edge defence is provided. Add edge protection.
* The server suppresses request logging. Proxies/browser history may still capture
  sensitive OAuth URLs. Secure them independently. Revoke all access after exposure.

## Usage collector

Only literal IPv4/IPv6 loopback HTTP CDP origins are allowed. Discovery GET refuses
redirects and bounds streaming bodies. The websocket must match that exact origin
and discovered page ID. Only one exact Claude robots page is accepted; no new tab,
reload, navigation, cookie or token extraction is implemented. The evaluated
expression makes one fixed same-origin Usage GET for the configured UUID with
redirect refusal, no-store and a timeout. It does not enumerate organisations.
Output has an allowlist of numeric/date/state credit fields and bounded safe errors;
unknown provider data fails closed. Never expose the CDP port on a network interface.

## Data handling

The database contains task prompts/results and sensitive OAuth state. Keep it out
of Git, backups shared with others, issue reports and screenshots. Store ancestors
must not be symlinks; database must be a current-user-owned regular single-link file.
The containing store is 0700 and database 0600. Resolve platform temporary-directory
symlinks for tests. Windows/ACL-specific semantics are not supported or tested.

Configuration and reader output may identify your organisation; treat them as
private. The generic core credit identity `operator-confirmed` is a local-owner
attestation, not proof of a provider account. The optional reader adds explicit
organisation pinning; changing accounts needs deliberate local reconfiguration and
invalidation. No hard runtime spending limit or billing guarantee exists.

## Reporting

Do not put secrets or exploit-bearing private data into a public issue. Use GitHub
private vulnerability reporting if enabled; otherwise ask for a private reporting
channel with a non-sensitive description. Avoid attaching raw logs/database files.
