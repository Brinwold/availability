# availability

Honest name-availability verdicts for Brinwold. One command checks a name
across domain registries (RDAP), GitHub, npm and PyPI, and reports a verdict
per registry with the evidence it rests on. No DNS lookups, no website checks,
no inference: the registry is the only source of truth, and a name with no
website and no DNS records can still be REGISTERED. That trap is the reason
this repo exists.

v1 is a CLI and an importable library. Nothing is hosted. The spec is
[issue #1](https://github.com/Brinwold/availability/issues/1); v1.1's control
changes (cached per-TLD assertions, a daily sweep, honoured rate limits) are
the spec correction on [issue #3](https://github.com/Brinwold/availability/issues/3).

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
    "version": "1.1.0",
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
`evidence` URL that produced it and a `checked_at` (ISO-8601 UTC):

- `free` only ever comes from a registry's own `404`. Never from DNS, a
  website, or a failed request.
- `taken` from RDAP `200` with `objectClassName: "domain"`, a GitHub user, or a
  package in npm/PyPI.
- `unverified` when the TLD has no RDAP service in the IANA bootstrap
  (`.io`, `.co`, `.me` and friends today).
- `error` when we asked and the registry failed: transport, timeout, 5xx/429,
  403, or a body we cannot read. A failed check never reads as free. A 429 is
  reported as `rate-limited (retry after Ns)` with the registry's own backoff.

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

## Tests

```console
$ python3 -m unittest discover -s tests          # offline, ~1 s
$ RUN_LIVE=1 python3 -m unittest discover -s tests   # hits the real registries
```

The offline suite covers every verdict value, the bootstrap cache states
(`cached`, `refreshed`, `stale`, `unavailable`), the 404-with-truncated-body
case, the control paths (per-TLD scoping, the 24 h cache, cached failures,
`retry-after` backoff, the sweep) and the CLI contract. `RUN_LIVE=1` adds the
canonical regression names: `brinwald.com`, `cinderlab.com` and `brinwold.com`
are registered with no useful DNS, so they must report `taken`.

## Environment

Nothing is required. `.env.example` documents the two optional variables:
`GITHUB_TOKEN` (raises the GitHub API rate limit) and `AVAIL_RDAP_BOOTSTRAP`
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
library boundary is the point: if v2 ever wants an HTTP service, it wraps
this package behind a thin handler instead of a rewrite.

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

None. No service, no database, no domain, no deploy target. CI: GitHub Actions
(public repo, free). No required environment variables — `GITHUB_TOKEN` is
optional and only raises the GitHub API rate limit; see `.env.example`.
