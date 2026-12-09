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

__all__ = ["check_name", "__version__"]
__version__ = "1.0.0"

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


def check_name(name, tlds=("com",)):
    """Check one label across the four registries and return the verdict document."""
    label, clean_tlds = normalise(name, tlds)
    info = _bootstrap.load()
    control_result = _controls.run_controls(info)

    domain = {}
    for tld in clean_tlds:
        if not info.tlds:
            domain[tld] = _rdap.unavailable(info)
        elif tld in control_result["failed_tlds"]:
            domain[tld] = _rdap.verdict(
                "error",
                control_result["failed_tlds"][tld],
                note="control failed for this TLD this run, so its verdict is untrusted",
            )
        else:
            domain[tld] = _rdap.check_domain(label, tld, info)

    flat = _sources.check_sources(label)
    return {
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
            "controls_checked": control_result["checked"],
            "iana_bootstrap": {
                "age_hours": None if info.age_hours is None else round(info.age_hours, 2),
                "state": info.state,
            },
        },
    }
