"""Honest name-availability verdicts across RDAP domains, GitHub, npm and PyPI.

Public entry point::

    from availability import check_name
    result = check_name("brinwold", tlds=("com", "dev"))

Every verdict carries ``status`` (``free | taken | unverified | error``), the
``evidence`` URL that produced it and ``checked_at``. ``free`` only ever comes
from a registry's own ``404``; a failed check is an ``error``, never a ``free``.
"""

from __future__ import annotations

import re

from . import bootstrap as _bootstrap
from . import controls as _controls
from . import rdap as _rdap
from . import sources as _sources
from .clock import utcnow

__all__ = ["check_name", "sweep_controls", "__version__"]
__version__ = "1.1.0"

LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def normalise(name, tlds):
    """Lowercase and validate; raises ValueError with a usable message."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a name is required")
    label = name.strip().lower()
    if not LABEL.fullmatch(label):
        hint = ""
        if "." in label:
            hint = " (pass the label alone, e.g. 'brinwold', and choose TLDs with --tlds)"
        raise ValueError(f"invalid name {name!r}: 1-63 chars of a-z, 0-9 and inner hyphens{hint}")
    cleaned = []
    for tld in tlds:
        value = str(tld).strip().lower().lstrip(".")
        if not LABEL.fullmatch(value):
            raise ValueError(f"invalid TLD {tld!r}: 1-63 chars of a-z, 0-9 and inner hyphens")
        if value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise ValueError("no TLDs to check")
    return label, tuple(cleaned)


def check_name(name, tlds=("com",), cache=None):
    """Check one label across the four registries and return the verdict document.

    Only the requested TLDs' controls are asserted (or read from the control
    cache within TTL). A registry that is rate-limiting us is honoured: its
    verdict is ``error`` with the retry window, and the name is not probed, so
    repeat runs do not dig the hole deeper.

    ``cache`` is an optional :class:`availability.results.ResultCache`: when one
    is passed, a recent document for the same label and TLD list is returned
    with its original ``checked_at`` and ``cached: true``, instead of asking the
    registries again. Documents containing an ``error`` are never served from
    it.
    """
    label, clean_tlds = normalise(name, tlds)
    if cache is not None:
        cached = cache.get(label, clean_tlds)
        if cached is not None:
            return cached
    info = _bootstrap.load()
    control_result = _controls.run_controls(info, clean_tlds)

    domain = {}
    for tld in clean_tlds:
        if not info.tlds:
            domain[tld] = _rdap.unavailable(info)
        elif tld in control_result["rate_limited"]:
            limited = control_result["rate_limited"][tld]
            seconds = limited.get("retry_after")
            domain[tld] = _rdap.verdict(
                "error",
                limited["evidence"],
                note=(f"rate-limited (retry after {seconds}s); not probed until "
                      f"{limited.get('retry_at')}"),
                retry_after=seconds,
            )
        elif tld in control_result["failed_tlds"]:
            domain[tld] = _rdap.verdict(
                "error",
                control_result["failed_tlds"][tld],
                note="control failed for this TLD, so its verdict is untrusted",
            )
        else:
            domain[tld] = _rdap.check_domain(label, tld, info)

    flat = _sources.check_sources(label)
    document = {
        "name": label,
        "checked_at": utcnow(),
        "sources": {
            "domain": domain,
            "github": flat["github"],
            "npm": flat["npm"],
            "pypi": flat["pypi"],
        },
        "controls_failed": control_result["failed"],
        "tool": {
            "version": __version__,
            "iana_bootstrap": {
                "age_hours": None if info.age_hours is None else round(info.age_hours, 2),
                "state": info.state,
            },
            "controls": {
                "mode": "on-demand",
                "ttl_hours": _controls.CONTROL_TTL_SECONDS / 3600.0,
                "asserted": control_result["asserted"],
                "from_cache": control_result["from_cache"],
                "tlds": control_result["tlds"],
                "sweep": control_result["sweep"],
            },
        },
    }
    if cache is not None:
        cache.put(label, clean_tlds, document)
    return document


def sweep_controls():
    """Assert every seed in ``controls.json`` and cache the result.

    The daily job behind ``python3 -m availability --sweep``: one command a
    cron line can run, so a normal check never has to be the thing that finds
    out a registry is throttling us.
    """
    return _controls.sweep(_bootstrap.load())
