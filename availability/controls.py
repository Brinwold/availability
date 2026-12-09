"""The control suite. Every invocation asserts every seed, plus one random 404.

A seed that does not answer ``200`` is a registry misbehaving, not a problem
with the name we were asked about: that TLD's verdicts are forced to ``error``
and the CLI exits ``2``. A lying registry's "free" is worthless.
"""

from __future__ import annotations

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import net, rdap
from .clock import utcnow

CONTROLS_PATH = Path(__file__).resolve().parent.parent / "controls.json"
WORKERS = 8
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def load_controls(path=None):
    with open(Path(path or CONTROLS_PATH), encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("controls.json must be an object mapping tld -> seed domain")
    return {str(tld).lower().lstrip("."): str(seed) for tld, seed in data.items()}


def _label(seed, tld):
    if seed.lower().endswith("." + tld):
        return seed[: -(len(tld) + 1)]
    return seed.split(".")[0]


def _negative_name():
    return "".join(secrets.choice(ALPHABET) for _ in range(12))


def run_controls(bootstrap, fetch=None, controls=None, path=None, negative_tld=None):
    """Return ``{"checked": n, "failed": [...], "failed_tlds": {tld: evidence}}``."""
    fetch = fetch or net.fetch
    controls = controls if controls is not None else load_controls(path)

    if not bootstrap.tlds:
        return {
            "checked": 0,
            "failed": [{
                "control": "bootstrap",
                "tld": None,
                "status": "error",
                "evidence": bootstrap.url,
                "reason": bootstrap.note or "IANA bootstrap unavailable",
            }],
            "failed_tlds": {},
        }

    def assert_seed(item):
        tld, seed = item
        return tld, seed, rdap.check_domain(_label(seed, tld), tld, bootstrap, fetch=fetch)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(assert_seed, controls.items()))

    failed, failed_tlds = [], {}
    for tld, seed, outcome in results:
        if outcome["status"] != "taken":
            failed.append({
                "control": seed,
                "tld": tld,
                "status": outcome["status"],
                "evidence": outcome["evidence"],
                "reason": outcome.get("note") or "control seed did not answer 200",
            })
            failed_tlds[tld] = outcome["evidence"]

    passing = [tld for tld, _, outcome in results if outcome["status"] == "taken"]
    if passing:
        tld = negative_tld if negative_tld in passing else secrets.choice(passing)
        name = _negative_name()
        outcome = rdap.check_domain(name, tld, bootstrap, fetch=fetch)
        if outcome["status"] != "free":
            failed.append({
                "control": f"{name}.{tld}",
                "tld": tld,
                "status": outcome["status"],
                "evidence": outcome["evidence"],
                "reason": "negative control did not answer 404: registry is not answering omissions",
            })
            failed_tlds[tld] = outcome["evidence"]

    return {"checked": len(results) + (1 if passing else 0), "failed": failed,
            "failed_tlds": failed_tlds, "run_at": utcnow()}
