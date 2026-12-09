"""Per-TLD domain verdicts, built only from the bootstrap and the registry's own answer.

Honesty rules encoded here:

* ``free`` only ever comes from an RDAP ``404`` status line.
* ``taken`` only from a ``200`` whose body says ``objectClassName: "domain"``.
* ``error`` for every other outcome: transport failure, 5xx/429/403, or a body
  we cannot read.
* ``unverified`` when the TLD has no RDAP service we can consult at all.
"""

from __future__ import annotations

import urllib.parse

from . import net
from .clock import utcnow


def verdict(status, evidence, checked_at=None, note=None, **extra):
    result = {"status": status, "evidence": evidence, "checked_at": checked_at or utcnow()}
    if note:
        result["note"] = note
    result.update(extra)
    return result


def _event_dates(body):
    events = {}
    raw = body.get("events")
    if not isinstance(raw, list):
        return events
    for event in raw:
        if not isinstance(event, dict):
            continue
        action = str(event.get("eventAction", "")).lower()
        date = event.get("eventDate")
        if action in ("registration", "expiration") and isinstance(date, str):
            events[action] = date[:10]
    return events


def _request(fetch, url):
    """One attempt plus the single retry the spec allows for RDAP resets."""
    try:
        return fetch(url)
    except net.TransportError:
        return fetch(url)


def check_domain(name, tld, bootstrap, fetch=None):
    fetch = fetch or net.fetch
    tld = str(tld).lower().lstrip(".")
    checked_at = utcnow()

    urls = (bootstrap.tlds or {}).get(tld)
    if not urls:
        return verdict(
            "unverified",
            bootstrap.url,
            checked_at,
            note="TLD has no RDAP service in the IANA bootstrap",
        )

    candidates = [url for url in urls if net.scheme_allowed(url)]
    if not candidates:
        return verdict(
            "unverified",
            bootstrap.url,
            checked_at,
            note="TLD's RDAP service is not available over HTTPS: " + ", ".join(urls),
        )

    target_evidence = candidates[-1]
    failure = "no RDAP endpoint answered"

    for base in candidates:
        target = base.rstrip("/") + "/domain/" + urllib.parse.quote(f"{name}.{tld}", safe=".-")
        try:
            response = _request(fetch, target)
        except net.TransportError as exc:
            target_evidence, failure = target, f"transport error: {exc}"
            continue

        if response.status == 200:
            try:
                body = response.json()
            except (ValueError, UnicodeDecodeError):
                return verdict("error", target, checked_at, note="RDAP answered 200 with an unparseable body")
            if not isinstance(body, dict) or body.get("objectClassName") != "domain":
                kind = body.get("objectClassName") if isinstance(body, dict) else None
                return verdict(
                    "error",
                    target,
                    checked_at,
                    note=f"RDAP answered 200 but objectClassName is {kind!r}, not 'domain'",
                )
            events = _event_dates(body)
            extra = {"events": events} if events else {}
            return verdict("taken", target, checked_at, **extra)

        if response.status == 404:
            # The status line alone. The body may never arrive; we do not ask for it.
            return verdict("free", target, checked_at)

        target_evidence, failure = target, f"RDAP answered HTTP {response.status}"
        # A 5xx/4xx from one listed endpoint is not the registry's final word:
        # try the next URL before calling it an error.

    return verdict("error", target_evidence, checked_at, note=failure)


def unavailable(bootstrap):
    """Every domain verdict when there is no usable bootstrap at all."""
    return verdict(
        "error",
        bootstrap.url,
        note=bootstrap.note or "IANA bootstrap unavailable",
    )
