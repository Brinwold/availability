"""The page (§6A): server-rendered HTML, zero JavaScript, one engine.

Vera's spec of record is the design comment on Brinwold/availability#5. This
module is the view only: it takes verdict documents that ``availability``
already produced and turns them into a table. It never decides a verdict, never
softens a status, and every reflected value goes through :func:`esc`.

The contract the page keeps, from the spec:

* Five row states, and the state's **word** is always DOM text; colour is never
  the only difference. ``rate-limited`` is derived from an ``error`` verdict's
  ``reason`` -- it is a treatment, not a fifth verdict value.
* ``unverified`` rows carry no timestamp: nothing was asked, so there is no
  "when" to show.
* The summary is counts, never a global verdict.
* The page is streamed: the shell and ``<thead>`` go out first, then one row
  per source as the engine resolves it, then a ``<tfoot>`` with the counts.
"""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

TITLE = "Check a name — Brinwold"
DESCRIPTION = ("Ask the registries directly: domain, GitHub, npm and PyPI, with "
               "the evidence for every answer.")
H1 = "Check a name<br>before you build on it."
LEDE = ("Four registries, asked directly: the domain, GitHub, npm and PyPI. "
        "A registry's own answer is the only evidence we accept, and every row "
        "links to it.")
HINT = "The label only — cinderlab, not cinderlab.com."
TLD_NOTE = ("Comma-separated, default com,dev. A TLD with no RDAP service comes "
            "back not checked — that is a real answer, and it is not a free one.")
RATE_NOTE = "Checks are limited per network, so the registries keep answering us."
FOOTNOTE = ("Free means the registry had no record when we asked. It is not a "
            "reservation, it is not a trademark check, and it changes when "
            "someone else registers. Every row carries its own time.")
DEFAULT_TLDS = "com,dev"

#: Where "it is in the issues" points; used by the 404 and 500 pages.
ISSUES_URL = "https://github.com/Brinwold/availability/issues"

#: §5.4's invalid-name copy. The page owns these sentences; the engine's
#: ``ValueError`` text is CLI output and mentions ``--tlds``, so it is never
#: pasted into a page a browser user is looking at. The prefix is part of the
#: treatment (spec §5.4), the sentence carries the failure.
NAME_PREFIX = "Not a name we can check: "
ALERT_DOTS = "dots are not allowed — type cinderlab, not cinderlab.com."
ALERT_LONG = "63 characters is the limit for a label."
ALERT_CHARS = "A name is letters, digits and hyphens."
ALERT_NO_TLDS = "Pick at least one TLD, or there is no domain row to check."


def name_alert(raw):
    """The §5.4 sentence for a name the engine refused, chosen from the input."""
    label = str(raw or "").strip()
    if "." in label:
        body = ALERT_DOTS
    elif len(label) > 63:
        body = ALERT_LONG
    else:
        body = ALERT_CHARS
    return NAME_PREFIX + body


#: What a row says when the engine did not answer inside the page budget.
TIMEOUT_NOTE = "no answer within 4s"

SOURCE_LABELS = {"github": "GitHub", "npm": "npm", "pypi": "PyPI"}

#: The five treatments, in the order the summary names them.
STATES = ("free", "taken", "rate-limited", "unverified", "error")

STYLE = """
@font-face { font-family:"Space Grotesk"; src:url("/fonts/space-grotesk.woff2")
  format("woff2-variations"); font-weight:300 700; font-style:normal; font-display:swap; }
:root { color-scheme: light dark; --paper:#faf9f5; --ink:#16181c; --ink-soft:#4b5158;
  --ink-mute:#5f666e; --accent:#7a3f22; --focus:#7a3f22; --rule:#dcd6ca; --wrap:64rem;
  --measure:34rem; --radius:2px; --tap:2.75rem; --s-1:.25rem; --s-2:.5rem;
  --font:"Space Grotesk", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }
@media (prefers-color-scheme: dark) { :root { --paper:#101214; --ink:#f1f0ea;
  --ink-soft:#b8bdbe; --ink-mute:#8d949a; --accent:#d9a179; --focus:#d9a179;
  --rule:#2e3236; } }
* { box-sizing: border-box; }
body { margin:0; padding:0 0 3rem; background:var(--paper); color:var(--ink);
  font-family:var(--font); font-size:1.0625rem; line-height:1.62; letter-spacing:-.005em;
  -webkit-font-smoothing:antialiased; -moz-osx-font-smoothing:grayscale;
  font-synthesis-weight:none; }
main, .masthead, .footnote, footer { max-width:var(--wrap); margin:0 auto;
  padding:0 clamp(1.25rem,5vw,3.5rem); }
.masthead { padding-top:1.5rem; font-weight:600; }
a { color:var(--accent); }
/* The wordmark is ink and un-underlined on every page: the masthead must not
   change colour between the bare form and a result page (spec §2). */
.masthead a { color:var(--ink); text-decoration:none; }
:focus-visible { outline:2px solid var(--focus); outline-offset:3px; }
h1 { font-size:clamp(1.75rem,4.4vw,3rem); line-height:1.1; margin:1.5rem 0 .75rem; }
.lede { max-width:var(--measure); color:var(--ink-soft); }
form { margin:1.5rem 0 2.5rem; }
label { display:block; font-size:.75rem; letter-spacing:.16em; text-transform:uppercase;
  color:var(--ink-mute); margin-bottom:.35rem; }
.row { display:flex; gap:.5rem; max-width:var(--measure); }
input[type=text] { flex:1 1 auto; min-height:var(--tap); font:inherit; padding:0 .65rem;
  color:var(--ink); background:transparent; border:1px solid var(--ink-mute);
  border-radius:var(--radius); }
button { min-height:var(--tap); font:inherit; padding:0 1.1rem; background:transparent;
  color:var(--ink); border:1px solid var(--ink); border-radius:var(--radius); cursor:pointer; }
button:hover { background:var(--ink); color:var(--paper); }
.hint, .note, .footnote, .meta { color:var(--ink-soft); font-size:.8125rem; }
details { margin:.75rem 0; max-width:var(--measure); }
summary { cursor:pointer; color:var(--ink-mute); }
table.verdicts { width:100%; border-collapse:collapse; margin:1rem 0 0; }
caption { text-align:left; color:var(--ink-mute); font-size:.8125rem; padding-bottom:.5rem; }
th, td { text-align:left; vertical-align:top; padding:.75rem 1rem .75rem 0;
  border-top:1px solid var(--rule); }
thead th { border-top:1px solid var(--ink-mute); border-bottom:1px solid var(--ink-mute);
  font-size:.75rem; letter-spacing:.16em; text-transform:uppercase; color:var(--ink-mute); }
.state { display:inline-block; font-size:.75rem; font-weight:600; letter-spacing:.16em;
  text-transform:uppercase; padding:var(--s-1) var(--s-2); border-radius:var(--radius); }
tr[data-state=free] .state { background:var(--ink); color:var(--paper); }
tr[data-state=taken] .state { border:1px solid var(--ink); }
tr[data-state=unverified] .state { border:1px dashed var(--ink-mute); color:var(--ink-soft); }
tr[data-state=error] .state { border:2px solid var(--accent); color:var(--accent); }
tr[data-state=rate-limited] .state { border:0; padding-left:0; color:var(--accent); }
td time { color:var(--ink-mute); font-size:.8125rem; white-space:nowrap;
  font-variant-numeric:tabular-nums; }
.banner { border:2px solid var(--accent); color:var(--accent); padding:.75rem 1rem;
  border-radius:var(--radius); max-width:var(--measure); }
.alert { color:var(--accent); max-width:var(--measure); font-weight:600; }
tfoot td { color:var(--ink-soft); font-size:.875rem; }
footer { display:flex; justify-content:space-between; gap:1rem; margin-top:3rem;
  padding-top:1rem; border-top:1px solid var(--rule); color:var(--ink-mute);
  font-size:.8125rem; }
"""


def esc(value):
    """Every reflected value goes through here: name, TLDs, notes, messages."""
    return html.escape("" if value is None else str(value), quote=True)


# ---------------------------------------------------------------------------
# Pages


def head(title):
    """The head and masthead: the first thing on the wire, before any verdict."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(DESCRIPTION)}">
<style>{STYLE}</style>
</head>
<body>
<header class="masthead"><a href="/">brinwold</a> · check a name</header>
<main>
<h1>{H1}</h1>
<p class="lede">{esc(LEDE)}</p>
"""


def form_html(name="", tlds=DEFAULT_TLDS, alert=None):
    """The form, with the alert above it when the server has one to give."""
    notice = ""
    if alert:
        notice = (f'<p class="alert" id="alert" role="alert">{esc(alert)}</p>\n'
                  f'<p class="note">Nothing was checked. Fix the name and try again.</p>\n')
    return f"""{notice}<form method="get" action="/">
<label for="name">Name</label>
<div class="row">
<input id="name" name="name" type="text" value="{esc(name)}" autocomplete="off"
  spellcheck="false" required {"aria-describedby=\"alert\"" if alert else "aria-describedby=\"hint\""}>
<button type="submit">Check</button>
</div>
<p class="hint" id="hint">{esc(HINT)}</p>
<details>
<summary>Which TLDs?</summary>
<label for="tlds">TLDs</label>
<div class="row"><input id="tlds" name="tlds" type="text" value="{esc(tlds)}" spellcheck="false"></div>
<p class="hint">{esc(TLD_NOTE)}</p>
</details>
<p class="note">{esc(RATE_NOTE)}</p>
</form>
"""


def tail():
    return f"""</main>
<p class="footnote">{esc(FOOTNOTE)}</p>
<footer><span>© 2026 Brinwold</span>
<a href="https://github.com/Brinwold/availability">github.com/Brinwold/availability</a></footer>
</body>
</html>
"""


def notice_page(alert, name="", title=TITLE):
    """A page-level notice: the form, the alert, nothing pretended.

    The submitted name is echoed into the field: the visitor sees what we
    refused, and the alert is §5.4's sentence rather than the engine's.
    """
    return head(title) + form_html(name=name, alert=alert) + tail()


def _message_page(title, heading, paragraphs, link_text, link_href):
    lines = "\n".join(f'<p class="lede">{esc(para)}</p>' for para in paragraphs)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(DESCRIPTION)}">
<style>{STYLE}</style>
</head>
<body>
<header class="masthead"><a href="/">brinwold</a> · check a name</header>
<main>
<h1>{esc(heading)}</h1>
{lines}
<p><a href="{esc(link_href)}">{esc(link_text)}</a></p>
</main>
<footer><span>© 2026 Brinwold</span>
<a href="{ISSUES_URL}">github.com/Brinwold/availability</a></footer>
</body>
</html>
"""


def missing_page(title="Page not found — Brinwold"):
    """404 for a browser: §5.4's whole-page copy, same masthead, one link."""
    return _message_page(title, "That page is not here.",
                         ["The check lives at the front page."],
                         "Check a name", "/")


def broken_page(title="We broke — Brinwold"):
    """500 for a browser: no verdict, no blame shifted onto a registry."""
    return _message_page(
        title, "We broke.",
        ["Nothing was checked, and no registry was blamed.",
         "Reload in a minute. If it keeps happening, it is in the issues."],
        "Open an issue", ISSUES_URL)


def limited_page(label, retry_after, title=TITLE):
    """Our own 429: the banner, at status 429, naming the name it did not check."""
    if retry_after and int(retry_after) > 3600:
        when = (datetime.now(timezone.utc) + timedelta(seconds=int(retry_after)))
        wait = f"Try again after {when:%H:%M} UTC."
    else:
        wait = f"Try again in {max(1, int(retry_after or 1))} seconds."
    banner = (
        '<p class="banner" data-state="rate-limited" role="status">'
        f"Too many checks from this network. Nothing was checked for {esc(label)} "
        f"— that is not a free answer. {esc(wait)}</p>\n"
        '<p class="note">The limit is per network. It exists so the registries '
        "keep answering us.</p>\n"
    )
    return head(title) + form_html(name=label) + banner + tail()


def table_open(label, total):
    return f"""<table class="verdicts">
<caption>Registry answers for {esc(label)} — {total} sources</caption>
<thead>
<tr><th scope="col">Source</th><th scope="col">Verdict</th><th scope="col">Evidence</th></tr>
</thead>
<tbody>
"""


def table_close(verdicts, elapsed, total):
    counts = tally(verdicts)
    lines = [f'<p class="summary">{esc(summary_text(counts, total))}</p>']
    lines += [f'<p class="note">{esc(clause)}</p>' for clause in summary_clauses(counts)]
    lines.append(f'<p class="meta">Checked {total} sources. Done in {elapsed:.1f}s.</p>')
    return ("<tfoot><tr><td colspan=\"3\">" + "\n".join(lines) + "\n</td></tr></tfoot>\n"
            "</table>\n")


# ---------------------------------------------------------------------------
# Rows


def source_label(key):
    if isinstance(key, tuple):
        return "." + str(key[1])
    return SOURCE_LABELS.get(key, str(key))


def state_of(verdict):
    """The *treatment* for a verdict. A refusal is an error with a reason."""
    status = verdict.get("status")
    if status == "error" and verdict.get("reason") == "rate-limited":
        return "rate-limited"
    return status if status in ("free", "taken", "unverified", "error") else "error"


def row_html(key, verdict):
    state = state_of(verdict)
    return (f'<tr data-state="{state}">\n'
            f'<th scope="row">{esc(source_label(key))}</th>\n'
            f'<td>{_chip(state)}</td>\n'
            f"<td>{_evidence(key, verdict, state)}</td>\n"
            "</tr>\n")


def unresolved_row(key, note=TIMEOUT_NOTE):
    """A row the engine never answered for: never silently dropped."""
    return (f'<tr data-state="error">\n'
            f'<th scope="row">{esc(source_label(key))}</th>\n'
            f'<td>{_chip("error")}</td>\n'
            f"<td>{esc(note)}</td>\n"
            "</tr>\n")


def _chip(state):
    return f'<span class="state">{esc(state)}</span>'


def _evidence(key, verdict, state):
    note = verdict.get("note")
    when = _time_html(verdict.get("checked_at"))
    url = str(verdict.get("evidence") or "")

    if state == "unverified":
        # No time, no link: the absence of a registry is the evidence.
        return esc(note or "no registry we can ask")

    if state == "rate-limited":
        wait = human_wait(verdict.get("retry_after_s"))
        said = f"registry said retry after {wait}" if wait else "registry refused the request"
        if when:
            return f"{esc(said)} · refused {when}"
        return esc(said)

    if state == "error":
        text = esc(note or f"HTTP {verdict.get('status')}")
        if url.startswith(("https://", "http://")):
            text = f'<a href="{esc(url)}" rel="noreferrer noopener">{text}</a>'
        return text + (f" · {when}" if when else "")

    label = _evidence_label(key, state, verdict)
    text = esc(label)
    if url.startswith(("https://", "http://")):
        text = f'<a href="{esc(url)}" rel="noreferrer noopener">{esc(label)}</a>'
    return text + (f" · {when}" if when else "")


def _evidence_label(key, state, verdict):
    domain = isinstance(key, tuple)
    source = "RDAP" if domain else SOURCE_LABELS.get(key, str(key))
    if state == "free":
        return f"{source} 404"
    if domain:
        return "RDAP record"
    if key == "github":
        kind = str(verdict.get("type") or "").lower()
        return f"GitHub {kind}" if kind in ("organisation", "organization", "user") else "GitHub account"
    return {"npm": "npm package", "pypi": "PyPI project"}.get(key, f"{source} record")


def _time_html(stamp):
    """ISO-8601 UTC -> ``<time>14:02 UTC</time>``; empty when there is no time."""
    if not isinstance(stamp, str) or len(stamp) < 16 or stamp[10] != "T":
        return ""
    clock = stamp[11:16]
    if len(clock) != 5 or clock[2] != ":":
        return ""
    return f'<time datetime="{esc(stamp)}">{esc(clock)} UTC</time>'


# ---------------------------------------------------------------------------
# The summary: counts only, never a global verdict


def tally(verdicts):
    counts = {state: 0 for state in STATES}
    for verdict in verdicts:
        counts[state_of(verdict)] += 1
    return counts


def summary_text(counts, total):
    if total and counts["free"] == total:
        return f"{total} sources: all free. No record at any of them when we asked."
    if counts["free"] == 0 and counts["taken"] == 0:
        return f"{total} sources: none answered. That is not the same as free."
    parts = []
    for state, word in (("free", "free"), ("taken", "taken"),
                        ("rate-limited", "rate-limited"),
                        ("unverified", "not checked"), ("error", "failed")):
        if counts[state]:
            parts.append(f"{counts[state]} {word}")
    return f"{total} sources: " + ", ".join(parts) + "."


def summary_clauses(counts):
    clauses = []
    if counts["unverified"]:
        clauses.append("Not checked means there is no registry we can ask — "
                       "it is not a free answer.")
    if counts["error"] or counts["rate-limited"]:
        clauses.append("Failed means we asked and got nothing back — "
                       "it is not a free answer.")
    return clauses


def human_wait(seconds):
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return ""
    if value < 0:
        return ""
    if value < 60:
        return f"{value}s"
    if value < 3600:
        return f"{value // 60}m"
    hours, rest = divmod(value, 3600)
    minutes = rest // 60
    return f"{hours}h" if not minutes else f"{hours}h {minutes}m"
