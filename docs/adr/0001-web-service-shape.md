# ADR 0001 — Availability web service: stack, page, limits

**Status:** Accepted — ruled 2026-12-09 on issue #5; recorded here 2026-12-10.
**Implements:** issue #5 · **Code:** PR #7 · **Page spec of record:**
`Brinwold/homepage` `designs/check-page.md` (PR #48).

## Context

- v1 is a stdlib-only CLI + library (issue #1, zero hosting). #5 exposes the
  same honest verdicts over HTTP, inside the team defaults: boring proven
  tech, one deployable, config from env vars, no infra to babysit.
- Registries throttle hard. Measured before the control cache landed: one
  `check_name` = 3.82 s and 36 outbound requests, 31 of them control probes;
  a 429 can cost a ~23 h registry ban. #3's control cache is therefore
  launch-blocking for any public surface.
- The page spec promises zero JavaScript, hosted on one Railway service.

## Decisions

1. **Server = stdlib `ThreadingHTTPServer` wrapped around the engine.** Zero
   new dependencies, no framework. Rejected: Bun/Hono (a second runtime for a
   server the stdlib serves fine), Flask/FastAPI (dependencies whose
   conveniences stdlib already covers). The engine already exposes the seams the routes need
   (`check_name(..., cache=)`, `iter_checks(...)`).
2. **The page is server-rendered, streamed, zero JS** (§8 ruling, option A).
   `GET /` is dual-mode: bare = static form, rate-exempt; `?name=` = chunked
   HTML with one row per resolved source, a 4 s page budget, and hanging
   sources rendered as `error` rows — never a silently missing row. Rejected:
   the §6B static + inline-JS client (~1.5 KB of JS, a second failure mode,
   the no-JS promise gone). §6B stays in the spec as paper fallback only.
3. **Rate limiting: in-memory per-IP token bucket** — 20 burst, 10/min refill,
   1 token per name, shared by the HTML route and `/check` so the page is not
   a bypass of the limit. Redis only if a second instance ever exists.
4. **Results cache: TTL 600 s; only `free|taken|unverified` are cacheable;
   `error` never; a hit re-emits the original `checked_at` plus
   `cached: true`.** A cache must not launder a failure into a verdict.
5. **Honesty fields are contract, not rendering:** `reason:
   rate-limited|upstream` (closed enum) with `retry_after_s`; `checked_at` is
   `null` for `unverified`; per-source timeout 3 s (`net.TIMEOUT`) under the
   4 s page budget, so the page owns the last word.
6. **Hosting: one Railway service; `avail.brinwold.com` CNAME DNS-only (grey
   cloud)** so Railway terminates TLS and the app rate-limits on real peer
   IPs. `GITHUB_TOKEN` is required in practice (unauthenticated GitHub API is
   60/h per source IP). Deploy config lives in the repo (Dockerfile,
   `.env.example`).
7. **`tlds` is capped at 10 distinct entries** (`400 too_many_tlds`) — part of
   the v1 contract, approved 2026-12-09. The write path carries its own caps:
   **`MAX_BATCH = 10` names, `MAX_BODY = 64 KiB`** per `POST /check`, and
   **no CORS in v1, deliberately** — the page is same-origin, and a public
   API any third-party web page can drive through a visitor's IP is a
   decision, not a convenience (protects the shared rate bucket).

## Consequences

- Single-instance assumption: the bucket and the caches are process memory.
  Horizontal scaling means Redis plus a shared cache — and a new ADR.
- The page's look (palette, type, states, copy) is Design's contract —
  `designs/check-page.md` — not this ADR's.
- 404/500 answer whole-page HTML to browsers (`Accept: text/html`) — shipped
  with the fix round on PR #7 (`26a84f0`); `/check`, `/healthz` and every
  non-HTML `Accept` stay JSON. QA's E2E pins the split so neither side
  regresses silently.
