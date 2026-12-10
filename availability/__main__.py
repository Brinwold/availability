"""``python3 -m availability NAME [--tlds com,dev] [--compact]``

and the daily control job: ``python3 -m availability --sweep``.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__, check_name, sweep_controls
from . import results as _results


class _Parser(argparse.ArgumentParser):
    """Usage errors are exit 1 (argparse's default of 2 collides with controls)."""

    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def _tld_list(value):
    return [part for part in (chunk.strip() for chunk in value.split(",")) if part]


def build_parser():
    parser = _Parser(
        prog="python3 -m availability",
        description="Honest availability verdicts for a name, across RDAP domains, GitHub, npm and PyPI. "
                    "free | taken | unverified | error, each with the evidence URL and checked_at. "
                    "With --sweep, refresh every RDAP control seed (the daily cron job).",
    )
    parser.add_argument("name", nargs="?",
                        help="the label to check, without a TLD (e.g. brinwold)")
    parser.add_argument(
        "--tlds", default="com", type=_tld_list, metavar="TLD[,TLD...]",
        help="TLDs to check against RDAP (default: com)",
    )
    parser.add_argument("--sweep", action="store_true",
                        help="assert every control seed in controls.json and cache the result")
    parser.add_argument("--compact", action="store_true", help="one-line JSON on stdout")
    parser.add_argument("--version", action="version", version=f"availability {__version__}")
    return parser


def _warn_bootstrap(tool):
    if tool["state"] in ("stale", "unavailable"):
        if tool["age_hours"] is None:
            detail = "no cached copy"
        else:
            detail = f"cached copy {tool['age_hours']}h old"
        print(f"warning: IANA bootstrap {tool['state']} ({detail}) — "
              f"domain verdicts rely on cached or missing data", file=sys.stderr)


def _warn_controls(document):
    for failure in document["controls_failed"]:
        print(f"warning: control failed: {failure.get('control')} ({failure.get('tld')}) "
              f"-> {failure.get('status')}: {failure.get('reason')}", file=sys.stderr)

    tool = document["tool"]["controls"]
    requested = set(document["sources"]["domain"])
    for tld, entry in tool["tlds"].items():
        if entry.get("status") != "rate-limited":
            continue
        print(f"warning: control for .{tld} is rate-limited (retry after "
              f"{entry.get('retry_after')}s, until {entry.get('retry_at')}) — "
              f"its verdict is error without probing the name", file=sys.stderr)

    sweep = tool["sweep"]
    if sweep["state"] == "stale":
        print(f"warning: control sweep is {sweep['age_hours']}h old (>24h) — "
              f"run `python3 -m availability --sweep`", file=sys.stderr)
    extra = sorted((set(sweep["failed_tlds"]) | set(sweep["rate_limited_tlds"])) - requested)
    if extra:
        print(f"warning: last control sweep has issues in unrequested TLDs: "
              f"{', '.join(extra)} — this query is unaffected", file=sys.stderr)


def _print(document, compact):
    if compact:
        print(json.dumps(document, separators=(",", ":")))
    else:
        print(json.dumps(document, indent=2))


def _run_sweep(args):
    result = sweep_controls()
    _print({"sweep": result}, args.compact)
    for failure in result["failed"]:
        print(f"warning: control failed: {failure.get('control')} ({failure.get('tld')}) "
              f"-> {failure.get('status')}: {failure.get('reason')}", file=sys.stderr)
    for limited in result["rate_limited"]:
        print(f"warning: control for .{limited.get('tld')} is rate-limited (retry after "
              f"{limited.get('retry_after')}s) — not a failure, but that TLD is unguarded "
              f"until it lifts", file=sys.stderr)
    return 2 if result["failed"] else 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.sweep:
        if args.name:
            print("availability: error: --sweep takes no name", file=sys.stderr)
            return 1
        return _run_sweep(args)
    if not args.name:
        print("availability: error: a name is required (or --sweep)", file=sys.stderr)
        return 1

    try:
        document = check_name(args.name, tuple(args.tlds), cache=_results.file_cache())
    except ValueError as exc:
        print(f"availability: error: {exc}", file=sys.stderr)
        return 1

    _warn_bootstrap(document["tool"]["iana_bootstrap"])
    _warn_controls(document)
    _print(document, args.compact)

    # Only a failed control on a TLD this run was asked about fails the run.
    # A rate limit is an honest ``error`` verdict, not a broken tool.
    return 2 if document["controls_failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
