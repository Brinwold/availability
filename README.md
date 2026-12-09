# availability

Honest name-availability verdicts for Brinwold. One command checks a name
across domain registries (RDAP), GitHub, npm and PyPI, and reports a verdict
per registry with the evidence it rests on. No DNS lookups, no website checks,
no inference: the registry is the only source of truth, and a name with no
website and no DNS records can still be REGISTERED. That trap is the reason
this repo exists.

v1 is a CLI and an importable library. Nothing is hosted. The spec is
[issue #1](https://github.com/Brinwold/availability/issues/1).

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
