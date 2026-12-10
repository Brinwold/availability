"""Per-TLD control assertions, cached, and the daily sweep.

A control anchors one TLD: its seed domain must still answer ``200`` and a
random unregistered label in that TLD must answer ``404``. ``free`` from a
registry that cannot pass its own controls is worthless.

v1 asserted all 30 seeds on every invocation -- 31 requests before the name was
even asked about, which is how a normal user got themselves banned by every
throttling registry (issue #3). v1.1 changes the economics, not the honesty:

* a run asserts the controls for **the TLDs it was asked about**, nothing else;
* an assertion is cached for :data:`CONTROL_TTL_SECONDS`, so repeat runs (and
  the daily sweep) satisfy it without a request;
* a registry that answers ``429`` is cached as **rate-limited** with its own
  ``retry-after`` as the TTL, and is not asked again inside that window;
* the full sweep is one scheduled command (``python3 -m availability --sweep``)
  that refreshes the cache for every seed.

Failures are cached too: a registry that fails its controls stays ``error`` for
the TTL instead of being re-probed (and re-punished) on every run.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import net, rdap
from .clock import iso, utcnow

CONTROLS_PATH = Path(__file__).resolve().parent.parent / "controls.json"
WORKERS = 8
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

#: How long a per-TLD assertion (pass or fail) is trusted. Same budget as the
#: bootstrap: the controls calibrate the instrument, they are not a freshness
#: claim about the name under test.
CONTROL_TTL_SECONDS = 24 * 60 * 60

#: Fallback backoff when a 429 arrives without a usable ``retry-after``.
RATE_LIMIT_DEFAULT_SECONDS = 15 * 60

CACHE_VERSION = 1


def load_controls(path=None):
    with open(Path(path or CONTROLS_PATH), encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("controls.json must be an object mapping tld -> seed domain")
    return {str(tld).lower().lstrip("."): str(seed) for tld, seed in data.items()}


def default_cache_path():
    return Path.home() / ".cache" / "availability" / "controls.json"


def _label(seed, tld):
    if seed.lower().endswith("." + tld):
        return seed[: -(len(tld) + 1)]
    return seed.split(".")[0]


def _negative_name():
    return "".join(secrets.choice(ALPHABET) for _ in range(12))


# --------------------------------------------------------------------------
# The on-disk cache


def _empty_cache():
    return {"version": CACHE_VERSION, "tlds": {}, "sweep": None}


def load_cache(path=None):
    path = Path(path) if path else default_cache_path()
    try:
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError):
        return _empty_cache()
    if not isinstance(blob, dict) or not isinstance(blob.get("tlds"), dict):
        return _empty_cache()
    return {"version": blob.get("version", CACHE_VERSION),
            "tlds": blob["tlds"], "sweep": blob.get("sweep")}


def save_cache(cache, path=None):
    """Atomic write; a read-only home is never a reason to fail a check."""
    path = Path(path) if path else default_cache_path()
    payload = {"version": CACHE_VERSION, "tlds": cache.get("tlds") or {},
               "sweep": cache.get("sweep")}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A per-thread temp name: the service runs this from several request
        # threads at once, and two writers on one tmp file could interleave.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _fresh(entry, now):
    """The entry if it may be reused at ``now``, else ``None``."""
    try:
        checked_at = float(entry["checked_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if entry.get("status") == "rate-limited":
        try:
            return entry if float(now) < float(entry["expires_at"]) else None
        except (KeyError, TypeError, ValueError):
            return None
    if now - checked_at < CONTROL_TTL_SECONDS or now < checked_at:
        return entry
    return None


def _usable(entry, seed, now):
    if not entry or entry.get("seed") != seed:
        return None
    if entry.get("status") not in ("ok", "failed", "rate-limited"):
        return None
    if not isinstance(entry.get("evidence"), str):
        return None
    return _fresh(entry, now)


def sweep_summary(cache, now=None):
    """What the last daily sweep did, with its age. ``state`` is the warning hook."""
    now = time.time() if now is None else float(now)
    sweep = cache.get("sweep")
    if not isinstance(sweep, dict) or not isinstance(sweep.get("checked_at"), (int, float)):
        return {"state": "missing", "checked_at": None, "age_hours": None,
                "checked": 0, "failed_tlds": [], "rate_limited_tlds": []}
    age_hours = (now - float(sweep["checked_at"])) / 3600.0
    return {
        "state": "fresh" if age_hours <= CONTROL_TTL_SECONDS / 3600.0 else "stale",
        "checked_at": iso(sweep["checked_at"]),
        "age_hours": round(age_hours, 2),
        "checked": sweep.get("checked", 0),
        "failed_tlds": list(sweep.get("failed_tlds") or []),
        "rate_limited_tlds": list(sweep.get("rate_limited_tlds") or []),
    }


# --------------------------------------------------------------------------
# One TLD's assertion


def _retry_seconds(outcome):
    value = outcome.get("retry_after_s")
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return RATE_LIMIT_DEFAULT_SECONDS
    return seconds if seconds > 0 else RATE_LIMIT_DEFAULT_SECONDS


def _rate_entry(seed, checked_at, outcome):
    seconds = _retry_seconds(outcome)
    return {
        "seed": seed,
        "status": "rate-limited",
        "checked_at": checked_at,
        "evidence": outcome["evidence"],
        "retry_after": seconds,
        "expires_at": checked_at + seconds,
        "reason": f"rate-limited (retry after {seconds}s)",
    }


def _assert_tld(tld, seed, bootstrap, fetch, now):
    """Probe one TLD's control: the seed must be taken, an unknown label free."""
    outcome = rdap.check_domain(_label(seed, tld), tld, bootstrap, fetch=fetch)

    if outcome["status"] == "taken":
        name = _negative_name()
        negative = rdap.check_domain(name, tld, bootstrap, fetch=fetch)
        if negative["status"] == "free":
            return {"seed": seed, "status": "ok", "checked_at": now,
                    "evidence": outcome["evidence"], "negative": f"{name}.{tld}"}
        if rdap.rate_limited(negative):
            return _rate_entry(seed, now, negative)
        return {"seed": seed, "status": "failed", "checked_at": now,
                "evidence": negative["evidence"],
                "reason": "negative control did not answer 404: "
                          "registry is not answering omissions"}

    if rdap.rate_limited(outcome):
        return _rate_entry(seed, now, outcome)

    return {"seed": seed, "status": "failed", "checked_at": now,
            "evidence": outcome["evidence"],
            "reason": outcome.get("note") or "control seed did not answer 200"}


def _failure(tld, entry, source, now):
    failure = {
        "control": entry["seed"],
        "tld": tld,
        "status": "error" if entry["status"] == "failed" else "rate-limited",
        "evidence": entry["evidence"],
        "reason": entry.get("reason") or "control did not pass",
        "checked_at": iso(entry["checked_at"]),
        "age_hours": round(max(0.0, (now - float(entry["checked_at"])) / 3600.0), 2),
        "source": source,
    }
    if entry["status"] == "rate-limited":
        failure["retry_after"] = entry.get("retry_after")
        failure["retry_at"] = iso(entry.get("expires_at", entry["checked_at"]))
    return failure


def _public_entry(entry, source, now):
    view = {
        "status": entry["status"],
        "source": source,
        "checked_at": iso(entry["checked_at"]),
        "age_hours": round(max(0.0, (now - float(entry["checked_at"])) / 3600.0), 2),
        "evidence": entry["evidence"],
    }
    if entry["status"] == "rate-limited":
        view["retry_after"] = entry.get("retry_after")
        view["retry_at"] = iso(entry.get("expires_at", entry["checked_at"]))
    return view


# --------------------------------------------------------------------------
# Public entry points


def run_controls(bootstrap, tlds, fetch=None, controls=None, path=None,
                 cache_path=None, now=None):
    """Assert the controls for the requested TLDs, using the cache within TTL.

    Returns::

        {"asserted": n, "from_cache": n, "failed": [...], "failed_tlds": {...},
         "rate_limited": {tld: {...}}, "tlds": {tld: {...}}, "sweep": {...},
         "run_at": iso}

    ``failed``/``failed_tlds`` only ever describe a **requested** TLD (or the
    bootstrap itself): one registry's bad day must not fail an unrelated query.
    """
    fetch = fetch or net.fetch
    now = time.time() if now is None else float(now)
    controls = controls if controls is not None else load_controls(path)
    cache = load_cache(cache_path)
    requested = [str(tld).lower().lstrip(".") for tld in tlds]
    summary = sweep_summary(cache, now)

    if not bootstrap.tlds:
        return {
            "asserted": 0,
            "from_cache": 0,
            "failed": [{
                "control": "bootstrap",
                "tld": None,
                "status": "error",
                "evidence": bootstrap.url,
                "reason": bootstrap.note or "IANA bootstrap unavailable",
            }],
            "failed_tlds": {},
            "rate_limited": {},
            "tlds": {},
            "sweep": summary,
            "run_at": utcnow(),
        }

    failed, failed_tlds, rate_limited, statuses = [], {}, {}, {}
    asserted = from_cache = 0
    dirty = False

    for tld in requested:
        if tld not in bootstrap.tlds:
            statuses[tld] = {"status": "unverified", "source": "bootstrap",
                             "checked_at": None, "age_hours": None,
                             "evidence": bootstrap.url}
            continue
        seed = controls.get(tld)
        if not seed:
            # Nothing to calibrate against; the verdict still obeys every
            # honesty rule, it just carries no control for this TLD.
            statuses[tld] = {"status": "unseeded", "source": "controls.json",
                             "checked_at": None, "age_hours": None,
                             "evidence": None}
            continue

        entry = _usable(cache["tlds"].get(tld), seed, now)
        if entry is None:
            entry = _assert_tld(tld, seed, bootstrap, fetch, now)
            cache["tlds"][tld] = entry
            dirty = True
            asserted += 1
            source = "live"
        else:
            from_cache += 1
            source = "cache"

        statuses[tld] = _public_entry(entry, source, now)
        if entry["status"] == "failed":
            failed.append(_failure(tld, entry, source, now))
            failed_tlds[tld] = entry["evidence"]
        elif entry["status"] == "rate-limited":
            rate_limited[tld] = _failure(tld, entry, source, now)

    if dirty:
        save_cache(cache, cache_path)

    return {
        "asserted": asserted,
        "from_cache": from_cache,
        "failed": failed,
        "failed_tlds": failed_tlds,
        "rate_limited": rate_limited,
        "tlds": statuses,
        "sweep": summary,
        "run_at": utcnow(),
    }


def sweep(bootstrap, fetch=None, controls=None, path=None, cache_path=None, now=None):
    """The daily job: assert every seed and cache the lot.

    Framework-free so a cron line is ``python3 -m availability --sweep``. A
    rate limit is recorded (and respected) but is not a control *failure* --
    only a registry lying about its own seed is.
    """
    fetch = fetch or net.fetch
    now = time.time() if now is None else float(now)
    controls = controls if controls is not None else load_controls(path)
    cache = load_cache(cache_path)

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
            "rate_limited": [],
            "tlds": {},
            "checked_at": utcnow(),
        }

    targets = [(tld, seed) for tld, seed in controls.items() if tld in bootstrap.tlds]

    def assert_one(item):
        tld, seed = item
        return tld, _assert_tld(tld, seed, bootstrap, fetch, now)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(assert_one, targets))

    failed, rate_limited, statuses = [], [], {}
    for tld, entry in results:
        cache["tlds"][tld] = entry
        statuses[tld] = entry["status"]
        if entry["status"] == "failed":
            failed.append(_failure(tld, entry, "live", now))
        elif entry["status"] == "rate-limited":
            rate_limited.append(_failure(tld, entry, "live", now))

    cache["sweep"] = {
        "checked_at": now,
        "checked": len(results),
        "failed_tlds": [failure["tld"] for failure in failed],
        "rate_limited_tlds": [entry["tld"] for entry in rate_limited],
    }
    save_cache(cache, cache_path)

    return {
        "checked": len(results),
        "failed": failed,
        "rate_limited": rate_limited,
        "tlds": statuses,
        "checked_at": utcnow(),
    }
