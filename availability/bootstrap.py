"""The IANA RDAP bootstrap: fetch, cache for 24h, parse whatever shape is served.

The live file (2026-12-09: 594 services, 1205 TLDs) puts the TLD list in
element 0 and the URL list in element 1 -- the opposite of the RFC 7484
examples. The parser therefore identifies the URL list by content
(``startswith("http")``) and both shapes work.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import net

DEFAULT_URL = "https://data.iana.org/rdap/dns.json"
FRESH_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class Bootstrap:
    """Parsed bootstrap plus how fresh it is and how we got it."""

    url: str
    tlds: dict  # tld -> [registry base urls], in the order IANA lists them
    state: str  # cached | refreshed | stale | unavailable
    age_hours: float | None
    note: str | None = None


def default_url():
    return os.environ.get("AVAIL_RDAP_BOOTSTRAP") or DEFAULT_URL


def default_cache_path():
    return Path.home() / ".cache" / "availability" / "iana.json"


def _is_url_list(value):
    return bool(value) and all(isinstance(item, str) and item.startswith("http") for item in value)


def parse_bootstrap(payload):
    """Return ``{tld: [url, ...]}``; raises ValueError on anything unusable."""
    services = payload.get("services") if isinstance(payload, dict) else None
    if not isinstance(services, list):
        raise ValueError("bootstrap has no services list")
    mapping = {}
    for entry in services:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        first, second = entry
        if _is_url_list(first):
            tlds, urls = second, first
        elif _is_url_list(second):
            tlds, urls = first, second
        else:
            continue
        urls = [str(url) for url in urls]
        for tld in tlds:
            mapping[str(tld).lower().lstrip(".")] = urls
    if not mapping:
        raise ValueError("bootstrap has no TLD mappings")
    return mapping


def _read_cache(path, url):
    try:
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(blob, dict) or blob.get("url") != url:
        return None
    if not isinstance(blob.get("fetched_at"), (int, float)) or "body" not in blob:
        return None
    return blob


def _write_cache(path, url, etag, fetched_at, body):
    payload = {"url": url, "etag": etag, "fetched_at": fetched_at, "body": body}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except OSError:
        # A read-only home is not a reason to fail a check; next run refetches.
        pass


def _cached_state(blob, url, state, note=None):
    try:
        tlds = parse_bootstrap(blob["body"])
    except (ValueError, KeyError, TypeError):
        return Bootstrap(url, {}, "unavailable", None, note)
    age_hours = (time.time() - float(blob["fetched_at"])) / 3600.0
    return Bootstrap(url, tlds, state, age_hours, note)


def _fallback(blob, url, note):
    if blob is None:
        return Bootstrap(url, {}, "unavailable", None, note)
    return _cached_state(blob, url, "stale", note)


def load(url=None, cache_path=None):
    """Load the bootstrap, using a cache younger than 24h without a request."""
    url = url or default_url()
    path = Path(cache_path) if cache_path else default_cache_path()
    blob = _read_cache(path, url)

    if blob is not None:
        age = time.time() - float(blob["fetched_at"])
        if age < FRESH_SECONDS:
            try:
                tlds = parse_bootstrap(blob["body"])
            except (ValueError, KeyError, TypeError):
                tlds = None
            if tlds:
                return Bootstrap(url, tlds, "cached", age / 3600.0)

    headers = {}
    if blob is not None and blob.get("etag"):
        headers["If-None-Match"] = blob["etag"]

    try:
        response = net.fetch(url, headers=headers)
    except net.TransportError as exc:
        return _fallback(blob, url, f"bootstrap fetch failed: {exc}")

    if response.status == 304 and blob is not None:
        try:
            tlds = parse_bootstrap(blob["body"])
        except (ValueError, KeyError, TypeError):
            return _fallback(blob, url, "cached bootstrap body is unusable")
        _write_cache(path, url, blob.get("etag"), time.time(), blob["body"])
        return Bootstrap(url, tlds, "cached", 0.0)

    if response.status != 200:
        return _fallback(blob, url, f"bootstrap answered HTTP {response.status}")

    try:
        body = json.loads((response.body or b"").decode("utf-8"))
        tlds = parse_bootstrap(body)
    except (ValueError, UnicodeDecodeError) as exc:
        return _fallback(blob, url, f"bootstrap body unparseable: {exc}")

    _write_cache(path, url, response.header("etag"), time.time(), body)
    return Bootstrap(url, tlds, "refreshed", 0.0)
