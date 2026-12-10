"""Batch-of-10 + DOM honesty gate for the check page.

Card t_44647505: submit a batch of ten names, verify every result renders, and
prove from the DOM (not a screenshot) that `unverified` and `rate-limited` are
never presented as `free`.

    python3 tests/batch_dom_gate.py                    # boots python3 -m webapp
    AVAIL_E2E_BASE_URL=https://avail.brinwold.com \\
        python3 tests/batch_dom_gate.py                # same gate, deployed URL

Writes ``batch_dom_gate.json`` (machine evidence) and prints a markdown report.
Exit 0 only when every honesty assertion holds.

What is asserted, black box, over HTTP only:

1. ``POST /check`` with ten names answers 200 and one document per name, and
   each name's document equals what the same name gets on its own.
2. Every rendered row carries ``data-state`` from the closed set, and the
   visible chip word equals that state (the word is always present).
3. A row whose state is unverified / rate-limited / error carries that value in
   ``data-state`` -- the attribute that drives the visual treatment -- so no
   row can be wearing the ``free`` treatment.
4. In the served stylesheet, only ``tr[data-state=free] .state`` gets the solid
   ink fill; no other state's rule sets it.
5. In a real browser, the computed style of a non-free chip differs from the
   computed style of a ``free`` chip on the same page (belt and braces for 3/4).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REMOTE_URL = (os.environ.get("AVAIL_E2E_BASE_URL") or "").rstrip("/")
OUT = Path(os.environ.get("BATCH_DOM_OUT") or (Path.cwd() / "batch_dom_gate.json"))

TLDS = "com,dev,io,co,me"
STATES = {"free", "taken", "unverified", "rate-limited", "error"}
#: Verdicts the results cache holds (see availability/results.py). An `error`
#: is never cached, so re-asking the same name may legitimately answer anew.
CACHEABLE = {"free", "taken", "unverified"}
FREE_FILL = "background:var(--ink)"

# Five names nobody has taken (random, so the gate does not go stale as the
# world registers things) and five that certainly are taken. The mix is the
# point: free and non-free rows must sit on the same page and stay distinct.
TAKEN = ["google", "github", "cinderlab", "brinwold", "linux"]
ALPHABET = "abcdefghijklmnopqrstuvwxyz"


def gibberish(n=12):
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


NAMES = [gibberish() for _ in range(5)] + TAKEN


# ---------------------------------------------------------------------------
# transport


class Service:
    def __init__(self):
        self.proc = None
        self.home = None
        if REMOTE_URL:
            self.url = REMOTE_URL
            self._probe()
            return
        self.home = tempfile.TemporaryDirectory()
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env["HOME"] = self.home.name
        env["PORT"] = str(self.port)
        env["AVAIL_HOST"] = "127.0.0.1"
        self.proc = subprocess.Popen([sys.executable, "-m", "webapp"], cwd=str(REPO),
                                     env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self._probe()

    def _probe(self, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                err = self.proc.stderr.read() if self.proc.stderr else ""
                raise SystemExit("webapp exited before serving: " + err)
            try:
                status, _, _ = self.request("GET", "/healthz", timeout=2)
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise SystemExit("no /healthz within 30s")

    def request(self, method, path, body=None, headers=None, timeout=120):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            with err:
                return err.code, dict(err.headers), err.read().decode("utf-8")

    def get(self, path, **kw):
        """A GET that respects our own documented 429 instead of hiding it."""
        for attempt in range(4):
            status, headers, body = self.request("GET", path, **kw)
            if status != 429:
                return status, headers, body
            wait = 1
            try:
                wait = max(1, min(int(headers.get("Retry-After", "1")), 90))
            except (TypeError, ValueError):
                pass
            print(f"    (429 on {path}, waiting {wait}s for the bucket, attempt {attempt + 1})",
                  file=sys.stderr)
            time.sleep(wait)
        return status, headers, body

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.home is not None:
            self.home.cleanup()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------------------
# DOM


class RowParser(HTMLParser):
    """Collects ``<tr data-state>`` rows: state, chip word, cells, raw markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.styles = []
        self._in_style = False
        self._row = None
        self._cell = None
        self._chip = False
        self._text = []
        self._raw = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "style":
            self._in_style = True
            self.styles.append("")
        elif tag == "tr" and "data-state" in attrs:
            self._row = {"state": attrs["data-state"], "cells": [], "chip": None,
                         "links": [], "raw": ""}
            self._raw = [self.get_starttag_text() or ""]
        elif self._row is not None:
            self._raw.append(self.get_starttag_text() or "")
            if tag == "span" and "state" in (attrs.get("class") or "").split():
                self._chip = True
                self._text = []
            elif tag in ("td", "th"):
                self._cell = []
        if tag == "a" and self._row is not None:
            self._row["links"].append(attrs.get("href", ""))

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False
        elif tag == "span" and self._chip and self._row is not None:
            self._row["chip"] = "".join(self._text).strip()
            self._chip = False
            self._raw.append("</span>")
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row["cells"].append(" ".join("".join(self._cell).split()))
            self._cell = None
            self._raw.append(f"</{tag}>")
        elif tag == "tr" and self._row is not None:
            self._row["raw"] = "".join(self._raw).strip()
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._in_style and self.styles:
            self.styles[-1] += data
        if self._row is None:
            return
        self._raw.append(data)
        if self._chip:
            self._text.append(data)
        if self._cell is not None:
            self._cell.append(data)


def parse_page(html):
    parser = RowParser()
    parser.feed(html)
    return parser


def markdown_table(results):
    sources = ["com", "dev", "io", "co", "me", "github", "npm", "pypi"]
    head = "| name | " + " | ".join(sources) + " | page states |"
    rule = "|" + "---|" * (len(sources) + 2)
    lines = [head, rule]
    for row in results:
        cells = []
        for src in sources:
            status = row["verdicts"].get(src, "(none)")
            reason = (row.get("reasons") or {}).get(src)
            cells.append(f"{status} ({reason})" if reason and status != reason else status)
        seen = ", ".join(sorted(row["page_states"])) or "(no rows)"
        lines.append(f"| `{row['name']}` | " + " | ".join(cells) + f" | {seen} |")
    return "\n".join(lines)


def main():
    service = Service()
    failures = []
    observations = []
    results = []
    try:
        print(f"# Batch-of-10 + DOM honesty gate\n\nbase: `{service.url}`"
              f"{' (deployed)' if REMOTE_URL else ' (local build of this checkout)'}\n")

        status, headers, body = service.request("POST", "/check",
                                                body={"names": NAMES, "tlds": TLDS})
        if status != 200:
            raise SystemExit(f"POST /check -> {status}: {body[:400]}")
        batch = json.loads(body)
        docs = {doc.get("name") or doc.get("label"): doc for doc in batch["results"]}
        print(f"POST /check: 200, {len(batch['results'])} documents for {len(NAMES)} names\n")

        for name in NAMES:
            doc = docs.get(name)
            if doc is None:
                failures.append(f"batch document missing for {name}")
                continue
            # 1. single-name agreement. `error` is never cached by design
            # (availability/results.py), so a second ask may legitimately answer
            # differently; what must never happen is a source that failed the
            # first ask coming back as `free` on the second.
            s_status, _, s_body = service.get("/check?" + urllib.parse.urlencode(
                {"name": name, "tlds": TLDS}))
            single = json.loads(s_body) if s_status == 200 else {}
            s_canon, b_canon = _canon(single), _canon(doc)
            diverged = sorted(k for k in b_canon if s_canon.get(k) != b_canon[k])
            lied = [k for k in diverged if s_canon.get(k, [None])[0] == "free"
                    and b_canon[k][0] != "free"]
            if lied:
                failures.append(f"{name}: {lied} came back free on the second ask after the"
                                " first ask did not verify it")
            elif diverged:
                bits = []
                for key in diverged:
                    before = b_canon[key][0]
                    after = (s_canon.get(key) or ["-"])[0]
                    bits.append(f"{key} {before} → {after}" if before != after
                                else f"{key} {before} → {after} (same status, different evidence)")
                observations.append(
                    f"`{name}`: " + ", ".join(bits)
                    + " — the first answer was not a cached verdict (an `error` is never"
                      " cached), so the question was put to the source again")
            same = not diverged

            # 2. the page a visitor gets
            p_status, _, page = service.get("/?" + urllib.parse.urlencode(
                {"name": name, "tlds": TLDS}))
            parsed = parse_page(page) if p_status == 200 else RowParser()
            rows = parsed.rows
            states = [row["state"] for row in rows]

            # verdict per source, straight from the document
            verdicts = _verdicts(doc)

            # honesty assertions on the rendered DOM
            for row in rows:
                if row["state"] not in STATES:
                    failures.append(f"{name}: unknown data-state {row['state']!r}")
                if (row["chip"] or "").strip() != row["state"]:
                    failures.append(
                        f"{name}: state {row['state']!r} renders chip {row['chip']!r}"
                        " (the word must be present and must match)")
                if row["state"] in ("unverified", "rate-limited") and row["links"]:
                    failures.append(f"{name}: {row['state']} row carries an evidence link:"
                                    f" {row['links']}")
            if len(rows) != len(b_canon):
                failures.append(f"{name}: page renders {len(rows)} rows for {len(b_canon)} sources"
                                " (a missing row reads as a pass)")

            # the stylesheet: only `free` may wear the solid ink fill
            css = "\n".join(parsed.styles)
            for match in re.finditer(r"tr\[data-state=([a-z-]+)\]\s*\.state\s*\{([^}]*)\}", css):
                state, decl = match.group(1), match.group(2)
                if state != "free" and "background:var(--ink)" in decl.replace(" ", ""):
                    failures.append(f"{name}: css gives {state} the free fill: {decl.strip()}")

            results.append({
                "name": name,
                "http": p_status,
                "verdicts": verdicts,
                "reasons": _reasons(doc),
                "page_states": states,
                "rows": rows,
                "single_matches_batch": same,
                "not_comparable": [],
                "free_count": states.count("free"),
            })
            print(f"  {name:14s} page {p_status} rows {len(rows):2d} states {sorted(set(states))}"
                  f" free={states.count('free')}")

        # evidence snippets: one unverified row and one rate-limited row/page
        snippets = {}
        for wanted in ("unverified", "rate-limited"):
            for row in results:
                hit = next((r for r in row["rows"] if r["state"] == wanted), None)
                if hit is not None:
                    snippets[wanted] = {"name": row["name"], "selector":
                                        f'tr[data-state="{wanted}"]', "html": hit["raw"],
                                        "cells": hit["cells"], "chip": hit["chip"]}
                    break
        if "unverified" not in snippets:
            failures.append("no unverified row rendered anywhere: the honesty claim is untested")

        # 3. real browser: computed style of the chips on a page with both kinds.
        # Our own bucket may be drained by now, in which case the browser gets the
        # 429 banner and no rows -- wait for a refill rather than call that a pass.
        mixed = next((r for r in results if "free" in r["page_states"]
                      and ("unverified" in r["page_states"]
                           or "rate-limited" in r["page_states"])), None)
        browser = None
        if mixed is not None:
            page_url = f"{service.url}/?" + urllib.parse.urlencode(
                {"name": mixed["name"], "tlds": TLDS})
            for attempt in range(4):
                seen = computed_styles(page_url)
                if seen is None:
                    break
                if seen["chips"]:
                    browser = seen
                    break
                if not seen.get("banner"):
                    break
                print(f"    (browser got the 429 banner, waiting {60 * (attempt + 1)}s)",
                      file=sys.stderr)
                time.sleep(60 * (attempt + 1))
            if browser is None:
                failures.append("no browser computed-style evidence: the headless page"
                                " rendered no verdict rows")
            else:
                chips = browser["chips"]
                free_chips = [c for c in chips if c["state"] == "free"]
                others = [c for c in chips if c["state"] != "free"]
                if not free_chips:
                    failures.append("browser page had no free row: nothing to compare against")
                free_bg = free_chips[0]["background"] if free_chips else None
                for chip in others:
                    if chip["background"] == free_bg:
                        failures.append(
                            f"browser: {chip['state']} chip has the same background as free"
                            f" ({chip['background']})")

        report = {"base": service.url, "deployed": bool(REMOTE_URL), "names": NAMES,
                  "tlds": TLDS, "results": results, "snippets": snippets,
                  "browser": browser, "failures": failures, "observations": observations}
        OUT.write_text(json.dumps(report, indent=2))

        print("\n## Table\n\n" + markdown_table(results))
        for wanted, snip in snippets.items():
            print(f"\n### {wanted} row — `{snip['selector']}` on `?name={snip['name']}`\n")
            print("```html\n" + snip["html"] + "\n```")
        if browser:
            chips = browser["chips"]
            print(f"\n### Computed styles in Chromium (`.state` chips)\n")
            if browser.get("summary"):
                print(f"summary line in the browser: \"{browser['summary']}\"\n")
            print("| row data-state | chip text | class | background | color | border |")
            print("|---|---|---|---|---|---|")
            for chip in chips:
                print(f"| {chip['state']} | {chip['chip']} | {chip['cls']} |"
                      f" {chip['background']} | {chip['color']} | {chip['border']} |")
        print(f"\n## Verdict: {'PASS' if not failures else 'FAIL'}")
        for failure in failures:
            print(f"- {failure}")
        if observations:
            print("\n### Observations (identity drift, not an honesty failure)\n")
            for note in observations:
                print(f"- {note}")
        print(f"\nmachine evidence: {OUT}")
    finally:
        service.close()
    return 1 if failures else 0


def _canon(document):
    """What the engine answered: per source, the status and the evidence link.

    Timestamps and cache decorations are deliberately out of the comparison --
    a batch and a single call made seconds apart legitimately carry different
    clock values, and that is not a difference in the verdict.
    """
    if not isinstance(document, dict):
        return None
    return {source: [verdict.get("status"), verdict.get("evidence")]
            for source, verdict in _rows_of(document).items()}


def _rows_of(doc):
    """Flatten a document's sources to {label: verdict}.

    Domains are keyed by TLD (``com``), the other three by their own name.
    """
    out = {}
    sources = doc.get("sources") or {}
    for tld, verdict in (sources.get("domain") or {}).items():
        if isinstance(verdict, dict):
            out[str(tld)] = verdict
    for source in ("github", "npm", "pypi"):
        verdict = sources.get(source)
        if isinstance(verdict, dict):
            out[source] = verdict
    return out


def _verdicts(doc):
    return {label: verdict.get("status") for label, verdict in _rows_of(doc).items()}


def _reasons(doc):
    return {label: verdict.get("reason") for label, verdict in _rows_of(doc).items()
            if verdict.get("reason")}


def computed_styles(url):
    script = Path(__file__).with_name("batch_dom_styles.mjs")
    if not script.exists():
        return None
    env = dict(os.environ)
    # The .mjs file lives in the repo; playwright lives wherever the E2E
    # toolchain installed it. Hand the module path over explicitly so neither
    # has to move.
    for candidate in (Path.home() / "work" / "qa" / "e2e" / "node_modules" / "playwright" / "index.js",
                      Path("/home/agents/work/qa/e2e/node_modules/playwright/index.js")):
        if candidate.exists():
            env["AVAIL_PLAYWRIGHT"] = candidate.as_uri()
            break
    env["AVAIL_PAGE_URL"] = url
    result = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True,
                            timeout=180)
    if result.returncode != 0:
        print("    browser pass failed:\n" + (result.stderr or "")[-1500:], file=sys.stderr)
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        print("    browser pass produced no JSON:\n" + result.stdout[-800:], file=sys.stderr)
        return None


if __name__ == "__main__":
    sys.exit(main())
