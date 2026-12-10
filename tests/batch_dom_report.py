"""Render ``batch_dom_gate.json`` as the markdown block that goes on an issue.

Kept separate from the gate so the evidence can be re-rendered without asking
the registries anything again (the JSON is the record, this is the typesetting).

    python3 tests/batch_dom_report.py batch_dom_gate.json > report.md
"""

from __future__ import annotations

import json
import sys

SOURCES = ["com", "dev", "io", "co", "me", "github", "npm", "pypi"]


def main(path):
    report = json.loads(open(path, encoding="utf-8").read())
    where = "deployed" if report.get("deployed") else "local build"
    print(f"**base:** `{report['base']}` ({where}) — tlds `{report['tlds']}`\n")

    print("| name | " + " | ".join(SOURCES) + " | page states |")
    print("|" + "---|" * (len(SOURCES) + 2))
    for row in report["results"]:
        cells = []
        for source in SOURCES:
            status = row["verdicts"].get(source, "(none)")
            reason = (row.get("reasons") or {}).get(source)
            cells.append(f"{status} ({reason})" if reason and status != reason else status)
        seen = ", ".join(row["page_states"]) or "(no rows)"
        print(f"| `{row['name']}` | " + " | ".join(cells) + f" | {seen} |")

    for state, snip in (report.get("snippets") or {}).items():
        print(f"\n### {state} row — `{snip['selector']}` on `?name={snip['name']}`\n")
        print("```html\n" + snip["html"] + "\n```")

    browser = report.get("browser") or {}
    if browser.get("chips"):
        print("\n### Computed styles in headless Chromium (`.state` chips)\n")
        if browser.get("summary"):
            print(f"summary line: \"{browser['summary']}\"\n")
        print("| row data-state | chip text | background | color | border |")
        print("|---|---|---|---|---|")
        for chip in browser["chips"]:
            print(f"| {chip['state']} | {chip['chip']} | {chip['background']} |"
                  f" {chip['color']} | {chip['border']} |")

    verdict = "PASS" if not report["failures"] else "FAIL"
    print(f"\n**Verdict: {verdict}**")
    for failure in report["failures"]:
        print(f"- {failure}")
    if report.get("observations"):
        print("\nObservations (identity drift, not honesty failures):\n")
        for note in report["observations"]:
            print(f"- {note}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "batch_dom_gate.json")
