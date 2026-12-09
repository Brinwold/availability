"""``python3 -m availability NAME [--tlds com,dev] [--compact]``"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__, check_name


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
                    "free | taken | unverified | error, each with the evidence URL and checked_at.",
    )
    parser.add_argument("name", help="the label to check, without a TLD (e.g. brinwold)")
    parser.add_argument(
        "--tlds", default="com", type=_tld_list, metavar="TLD[,TLD...]",
        help="TLDs to check against RDAP (default: com)",
    )
    parser.add_argument("--compact", action="store_true", help="one-line JSON on stdout")
    parser.add_argument("--version", action="version", version=f"availability {__version__}")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        document = check_name(args.name, tuple(args.tlds))
    except ValueError as exc:
        print(f"availability: error: {exc}", file=sys.stderr)
        return 1

    bootstrap_tool = document["tool"]["iana_bootstrap"]
    if bootstrap_tool["state"] in ("stale", "unavailable"):
        if bootstrap_tool["age_hours"] is None:
            detail = "no cached copy"
        else:
            detail = f"cached copy {bootstrap_tool['age_hours']}h old"
        print(f"warning: IANA bootstrap {bootstrap_tool['state']} ({detail}) — "
              f"domain verdicts rely on cached or missing data", file=sys.stderr)
    for failure in document["controls_failed"]:
        print(f"warning: control failed: {failure.get('control')} ({failure.get('tld')}) "
              f"-> {failure.get('status')}: {failure.get('reason')}", file=sys.stderr)

    if args.compact:
        print(json.dumps(document, separators=(",", ":")))
    else:
        print(json.dumps(document, indent=2))

    return 2 if document["controls_failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
