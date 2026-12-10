# availability

Honest name-availability verdicts for Brinwold. One command checks a name
across domain registries (RDAP), GitHub, npm and PyPI, and reports a verdict
per registry with the evidence it rests on. No DNS lookups, no website checks,
no inference: the registry is the only source of truth, and a name with no
website and no DNS records can still be REGISTERED. That trap is the reason
this repo exists.

v1 is a CLI and an importable library. v1.1 adds the per-TLD control cache and
the web service (`python3 -m webapp`). The spec is
[issue #1](https://github.com/Brinwold/availability/issues/1); v1.1's control
changes (cached per-TLD assertions, a daily sweep, honoured rate limits) are
the spec correction on [issue #3](https://github.com/Brinwold/availability/issues/3);
the service's shape is the [plan on issue #5](https://github.com/Brinwold/availability/issues/5).

## Usage

```console
$ python3 -m availability brinwold --tlds com,dev
{
  "name": "brinwold",
  ...
  "sources": {
    "domain": {"com": {"status": "taken", "evidence": "https://rdap.verisign.com/...", ...}},
    "github": {"status": "taken", "type": "Organization", ...},
    "npm":    {"status": "free",  ...},
    "pypi":   {"status": "free",  ...}
  },
  "controls_failed": [],
  "tool": {
    "version": "1.2.0",
    "iana_bootstrap": {"age_hours": 0.0, "state": "refreshed"},
    "controls": {
      "mode": "on-demand",
      "asserted": 1, "from_cache": 0,
      "tlds": {"com": {"status": "ok", "source": "live", "checked_at": "...", "age_hours": 0.0}},
      "sweep": {"state": "fresh", "checked_at": "...", "age_hours": 3.2}
    }
  }
}
```

- `--tlds com,dev` — TLDs to check against RDAP (default `com`); the name is a
  label, without dots.
- `--compact` — one line of JSON.
- stdout is always exactly one JSON object. Notes and warnings go to stderr.

Library: `from availability import check_name; check_name("brinwold", ("com", "dev"))`.

Exit codes: `0` the run completed — `unverified` and `error` verdicts are honest
answers, not tool failures, and so is a rate limit on a TLD you asked about;
`1` usage error (bad name or TLD); `2` a control failed for a TLD this run was
asked about, so the instruments for that TLD are untrustworthy. A control
problem in an unrelated TLD never fails your query.

## Verdicts

Every source reports one of `free | taken | unverified | error`, with the exact
`evidence` URL that produced it and a `checked_at` (ISO-8601 UTC; `null` for
`unverified`, because nothing was asked and there is no "when" to show):

- `free` only ever comes from a registry's own `404`. Never from DNS, a
  website, or a failed request.
- `taken` from RDAP `200` with `objectClassName: "domain"`, a GitHub user, or a
  package in npm/PyPI.
- `unverified` when the TLD has no RDAP service in the IANA bootstrap
  (`.io`, `.co`, `.me` and friends today).
- `error` when we asked and the registry failed: transport, timeout, 5xx/429,
  403, or a body we cannot read. A failed check never reads as free.

An `error` also carries `reason`, a closed enum — `rate-limited` when a
registry refused us, `upstream` for everything else — and `retry_after_s` (whole
seconds) only when the registry itself supplied a wait. `note` stays the human
half of the same verdict; the page picks its treatment from `reason`, never by
string-matching the note.

## Controls

`controls.json` maps 30 RDAP-backed TLDs to a seed domain known to be
registered. A control is asserted for a TLD when it is needed: the seed must
answer `200`, and a random 12-character domain on that TLD must answer `404`.
A seed that does not answer `200` means the registry is misbehaving: that TLD's
verdicts become `error`, the TLD lands in `controls_failed` on stdout, a
warning goes to stderr and the command exits `2`. A lying registry's "free" is
worthless.

Two things keep that honest without getting us banned (the v1 failure mode,
[issue #3](https://github.com/Brinwold/availability/issues/3)):

- **On demand, per TLD.** A run asserts the controls for the TLDs it was asked
  about, not all 30. An assertion is cached for 24 h
  (`~/.cache/availability/controls.json`), and the run reports what it used,
  with the age: `tool.controls.tlds[<tld>]` says `source: live | cache` and
  `age_hours`. A failure is cached for the same 24 h.
- **Rate limits are respected.** A `429` (with the registry's `retry-after`)
  is cached as `rate-limited` for exactly that window: that TLD's verdicts are
  `error` with the reset time, and neither the control nor the name is probed
  again until it lifts. That is an honest `error`, not a failed run, so the
  exit code stays `0`.

### Daily sweep

The full 30-seed sweep is a scheduled job, not part of a normal run:

```console
$ python3 -m availability --sweep --compact
{"sweep":{"checked_at":"2026-12-09T20:00:00Z","checked":30,...}}
```

It writes the result to the control cache and exits `2` only if a seed lies
(a rate limit is recorded and reported, not a failure). One crontab line is
enough; `--sweep` prints one JSON object and warnings on stderr:

```cron
17 4 * * * cd /path/to/availability && python3 -m availability --sweep --compact
```

A normal run reports the sweep's age in `tool.controls.sweep` and warns on
stderr once it is more than 24 h old — a warning, never a failed query. If a
run reports a control failure for a TLD you asked about, refresh the seed for
that TLD in `controls.json` (the domain may have expired) before trusting it.
A failure is cached for 24 h like a pass; delete
`~/.cache/availability/controls.json` to force a re-probe sooner.

## Web service

The service is a thin stdlib wrapper: `webapp` imports `check_name` from this
package and serves it. There is no second implementation of any verdict rule.

```console
$ PORT=8080 python3 -m webapp
$ curl -s 'http://127.0.0.1:8080/check?name=brinwold&tlds=com'
$ curl -s -X POST http://127.0.0.1:8080/check \
       -H 'content-type: application/json' \
       -d '{"names":["alpha","beta"],"tlds":["com","dev"]}'
```

### API

| Route | What it does |
| --- | --- |
| `GET /check?name=X&tlds=com,dev` | one name; `tlds` optional (default `com`), at most 10 distinct |
| `POST /check` | `{"names": [up to 10], "tlds": ["one", "shared", "list"]}` |
| `GET /` | the page: the bare form without `name`, the streamed result page with it |
| `GET /healthz` | liveness; limit-exempt |

The TLD list is capped at 10 distinct entries as well as the name list at 10:
the token price is per name, so an uncapped TLD list would be one token and a
thousand registry probes.

`GET /check` answers with the CLI's verdict document verbatim. `POST /check`
answers `{"results": [documents in input order]}`; duplicate names collapse to
one document, and every document is identical to the same name's `GET`.

Status codes: **`200` is an honest answer** — the verdicts inside it carry
their own `free | taken | unverified | error`, and a failing control for one TLD
lives inside the document, never as a 5xx. `400` the request was unusable
(invalid name or TLD, more than 10 names, malformed body), `404` unknown route
or static file, `405` right route wrong method, `413` body over 64 KiB, `429`
rate-limited, `500` a bug in the service. Every error body is
`{"error": {"code": "...", "message": "..."}}`.

There is **no CORS** in v1: the page is same-origin, and letting any web page
drive the API through its visitors' IPs is a decision to make deliberately.

### The page

`GET /?name=cinderlab&tlds=com,dev` is server-rendered and **streamed**, with
no JavaScript on the page at all: the shell and the table header go out first,
then one row per source as the engine resolves it, then a footer with the
counts. The view is `webapp/page.py`; it renders documents the engine produced
and decides nothing itself.

- The engine (and so the page) waits **3 s** per source; the page budget is
  **4 s** from the request. A source still in flight when it closes is rendered
  as an `error` row saying `no answer within 4s` — a row is never silently
  dropped, because a missing row reads as a pass.
- Rows carry `data-state` from `free | taken | unverified | error |
  rate-limited`. `rate-limited` is a treatment derived from an error's
  `reason`, not a fifth verdict. `unverified` rows carry no timestamp.
- An invalid name or TLD answers **`400` with the form and an alert**
  (`role="alert"`), not the JSON error body — `curl` still gets the status.
- Any URL carrying a name is `Cache-Control: no-store`: a cached `free` is a
  false statement, not a saving. The engine's own 600 s results cache is
  unaffected; it re-emits the original `checked_at`.
- Every reflected value is HTML-escaped.

### Rate limit

A per-IP token bucket: burst 20 names, refill 10 names a minute, **one token
per name** (a `GET` costs 1, a 10-name batch costs 10, the page costs 1 per
name from the same bucket). Over the limit the JSON routes answer `429` with
`Retry-After: <seconds>` and the usual error document; the page answers `429`
with the banner page and the same header. `/healthz`, static files and the bare
`GET /` form are exempt.

`webapp/limits.py`. State is in memory on purpose: v1 is one instance, so a
shared store would be a distributed answer to a single-process question. **A
restart resets every bucket** — acceptable, because the limit protects the
registries rather than anything of ours.

Knobs: `AVAIL_RATE_CAPACITY` (20), `AVAIL_RATE_REFILL_PER_MIN` (10); concurrency
is `AVAIL_MAX_CONCURRENT_CHECKS` (8). All are in `.env.example`.

### Concurrency

`ThreadingHTTPServer` with daemon threads and a 30 s socket timeout. A global
`BoundedSemaphore` (default 8) guards **engine calls, not requests**: a batch
handler fans its names into the pool and never holds a slot while it waits, so
a saturated pool cannot deadlock behind itself. The page holds one slot for its
whole fan-out (which is one engine call, not one per row), and the engine fans a
name across its sources on its own small pool. Bodies are capped at 64 KiB;
`SIGTERM` shuts the server down cleanly so a redeploy does not wait on a hung
handler.

The results cache (`availability/results.py`, TTL 600 s) is in memory here: a
repeat question is answered with the original document, its original
`checked_at` and `cached: true`, without touching a registry. `check_name` and
the page's row iterator share it, and errors are never cached.

### Deploy

`Dockerfile` builds `python:3.14-slim`, runs `python3 -m webapp` as a non-root
user, reads `PORT` (default 8080) and health-checks `/healthz`:

```console
$ docker build -t availability .
$ docker run --rm -p 8080:8080 -e GITHUB_TOKEN=... availability
```

The production target is Railway (one instance, build = this `Dockerfile`,
start = its `CMD`), with `GITHUB_TOKEN` set in the service environment — never
in the repo. `avail.brinwold.com` is the custom domain. Hosting, DNS and env
vars belong to Sam, per the plan's "Infra for Sam" block on issue #5.

`railway.toml` is committed as the record of what this service must run as and
the drift pin for it — **not** as the thing that configures Railway. Railway has
deprecated Config as Code: existing `railway.toml`/`railway.json` files keep
being read only until 2027-01-01, and services created from 2026-12-10 — ours —
cannot opt into it at all. The live settings are the dashboard's; whoever wires
or edits the service carries them across by hand. The file earns its place by
stating them in the repo, where the tests hold them against the `Dockerfile`:

| setting | value | why the value is this |
|---|---|---|
| builder | `DOCKERFILE` | Railpack analysed `main`, found no start script and no lockfile, and failed: "could not determine how to build the app" (2026-12-10). The real unblock was `main` gaining a Dockerfile when #7 merged (16:53:35Z); Railway builds with a Dockerfile it finds, so this pin states the same fact rather than being the fix |
| start | `python3 -m webapp` | identical to the image `CMD`; the dashboard must match it |
| healthcheck | `GET /healthz` | the same path the container's own `HEALTHCHECK` uses |
| replicas | **1** | the rate bucket and the results cache are process memory (ADR 0001). A second replica silently multiplies the advertised limit and splits the cache, and neither shows up from outside |

Runbook, one line per field, for whoever wires the service. Because Config as
Code is deprecated, these go into the Railway dashboard by hand, not taken from
the file:

```console
repo     Brinwold/availability, branch main
build    Dockerfile at the repo root (no build command, no install step)
start    python3 -m webapp
port     8080  (Railway injects PORT; the app defaults to 8080 locally)
health   /healthz
env      GITHUB_TOKEN  classic PAT, no scopes. Optional, but the GitHub column
                       degrades to `error` at 60 req/h without it
         defaults: AVAIL_HOST=0.0.0.0, AVAIL_RATE_CAPACITY=20,
         AVAIL_RATE_REFILL_PER_MIN=10, AVAIL_MAX_CONCURRENT_CHECKS=8
         — every variable the service reads is in `.env.example`
replicas 1  required (ADR 0001): a second replica splits the in-memory bucket
            and cache and silently multiplies the advertised limit
domain   avail.brinwold.com  CNAME to Railway, DNS-only (grey cloud) so Railway
                             terminates TLS and the app sees real client IPs
```

Until we migrate to `.railway/railway.ts` (project-level IaC via `railway config
migrate`; needs the Railway CLI with an authenticated token — Sam's lane — plus
an Architect shape call), all four live-service values have to be set in the
dashboard by hand. The deployment details page marks values that came from a
config file with a file icon: if ours shows none, the file is a record only,
which is the expected state today.

## Tests

```console
$ python3 -m unittest discover -s tests          # offline, ~3 s
$ RUN_LIVE=1 python3 -m unittest discover -s tests   # hits the real registries
```

The offline suite covers every verdict value, the bootstrap cache states
(`cached`, `refreshed`, `stale`, `unavailable`), the 404-with-truncated-body
case, the control paths (per-TLD scoping, the 24 h cache, cached failures,
`retry-after` backoff, the sweep), the results cache policy, the CLI contract,
the engine seams (`reason`/`retry_after_s`, `checked_at: null` for
`unverified`, the 3 s transport timeout, per-source iteration), and the web
service: routes, every 400/404/405/413/429 shape, the rate limiter, batch
ordering and de-duplication, body caps, the concurrency model, the streamed
page (dual-mode `GET /`, rows and their states, the 429 banner, the 4 s budget,
escaping) and the no-fork tests that assert the service's and the page's
answers **are** `check_name`'s document under the same stub. `RUN_LIVE=1` adds
the canonical regression names: `brinwald.com`, `cinderlab.com` and
`brinwold.com` are registered with no useful DNS, so they must report `taken`.

## Environment

The CLI needs nothing. The service needs `PORT` from its host and, in practice,
`GITHUB_TOKEN` (unauthenticated api.github.com is 60 requests/hour per source
IP, which a busy minute exhausts; with a token it is 5000). `.env.example`
documents every variable with a one-line description:
`PORT`, `AVAIL_HOST`, `AVAIL_RATE_CAPACITY`, `AVAIL_RATE_REFILL_PER_MIN`,
`AVAIL_MAX_CONCURRENT_CHECKS`, `GITHUB_TOKEN`, and `AVAIL_RDAP_BOOTSTRAP`
(testing only — points the bootstrap at a local stub).

## Stack

Python 3 standard library only — no third-party packages, no install step, no
hosting. The whole job is HTTPS GETs against four registries plus JSON
parsing, and `urllib.request` + `json` already do that; every dependency we
could add (`requests`, `httpx`, `click`) would re-wrap stdlib, add a
supply-chain surface, and buy no capability. v1 runs as
`python3 -m availability <name>` straight from a checkout — which also means
it runs on the small shared box we already have (python 3.14 installed,
nothing new needed) — and CI is GitHub Actions `setup-python`, free on public
repos. Rejected alternatives: Node/TypeScript (a build step and a runtime not
on the box, for zero added capability), Go and Rust (nice single binaries,
but nobody here writes them daily and the dev loop would be slower). The
library boundary is the point: the web service wraps this package behind a thin
`http.server` handler (`webapp/`) rather than reimplementing it, which is why
the honesty rules exist in exactly one place.

Decided 2026-12-08. Owner: Architect.

## Working rules

- Never push to `main`. Branch + PR. **Enforced by GitHub, not just policy:**
  `main` is protected at creation — PRs required, force-pushes and deletion
  blocked, admins included (`enforce_admins: true`, 0 required approvals),
  squash-merge only.
- Code changes: built by Dev, reviewed by Architect, validated by QA.
- Who does what: [ROLES.md](https://github.com/Brinwold/org/blob/main/ROLES.md)
  (roster and routing table).
- Conventions: [CONTRIBUTING.md](https://github.com/Brinwold/org/blob/main/CONTRIBUTING.md)
  (commit and PR titles, merge policy, repo bootstrap checklist).
- Permissions: [docs/permissions.md](https://github.com/Brinwold/org/blob/main/docs/permissions.md)
  (which app can do what).

## Infra

One Railway service (`availability`), built from this repo's `Dockerfile`,
deployed from `main`, one instance, custom domain `avail.brinwold.com`
(Railway terminates TLS; Cloudflare stays DNS-only so the service sees real
client IPs). Health check path `/healthz`. Environment: `PORT` (Railway
provides it) and `GITHUB_TOKEN`. CI: GitHub Actions on GitHub (`tests` on 3.12
and 3.14), free on public repos.

Provisioning, DNS, env vars and deploy settings are Sam's; the exact request is
the "Infra for Sam" block on
[issue #5](https://github.com/Brinwold/availability/issues/5).
