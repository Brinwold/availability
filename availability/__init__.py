"""Honest name-availability verdicts across RDAP domains, GitHub, npm and PyPI.

Public entry points::

    from availability import check_name, iter_checks
    result = check_name("brinwold", tlds=("com", "dev"))

    for key, verdict in iter_checks("brinwold", tlds=("com", "dev")):
        ...  # one source's verdict, as soon as the engine has it

Every verdict carries ``status`` (``free | taken | unverified | error``), the
``evidence`` URL that produced it and ``checked_at``. ``checked_at`` is
``null`` for ``unverified``: nothing was asked, so there is no "when".
An ``error`` also carries ``reason`` -- ``rate-limited`` or ``upstream``, a
closed enum -- so a caller can pick its treatment from data instead of
string-matching prose, plus ``retry_after_s`` when the registry supplied a
wait. ``free`` only ever comes from a registry's own ``404``; a failed check
is an ``error``, never a ``free``.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial

from . import bootstrap as _bootstrap
from . import controls as _controls
from . import rdap as _rdap
from . import sources as _sources
from .clock import utcnow

__all__ = ["check_name", "iter_checks", "source_keys", "sweep_controls", "__version__"]
__version__ = "1.2.0"

LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")

#: The three name-based sources, always in this document order.
SOURCE_KEYS = ("github", "npm", "pypi")

#: One thread per source family, no more: the engine fans a single name out,
#: it does not become its own thread pool of a thread pool.
FANOUT_WORKERS = 4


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


def source_keys(tlds):
    """Every verdict a document for ``tlds`` will contain, in document order.

    The streaming page needs this to know how many rows it owes the reader, and
    a missing row would read as a pass -- so the list lives here, next to the
    fan-out, rather than in the transport layer.
    """
    return tuple(("domain", tld) for tld in tlds) + SOURCE_KEYS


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
    document = {}
    for _key, _verdict in iter_checks(name, tlds, cache=cache, document=document):
        pass
    return document


def iter_checks(name, tlds=("com",), cache=None, document=None):
    """Yield ``(key, verdict)`` as each source resolves, in completion order.

    ``key`` is ``("domain", tld)`` for a registry verdict and ``"github"`` /
    ``"npm"`` / ``"pypi"`` for the others. The per-source documents are exactly
    the ones that end up inside :func:`check_name`'s document, so a streaming
    caller cannot hold a second opinion.

    When ``document`` is a dict, it is filled in place with that same document
    once every source has resolved (and written to ``cache`` when the policy
    allows). A cache hit yields all its rows immediately and fills it too.
    """
    label, clean_tlds = normalise(name, tlds)
    keys = source_keys(clean_tlds)

    if cache is not None:
        cached = cache.get(label, clean_tlds)
        if cached is not None:
            if document is not None:
                document.update(cached)
            for key in keys:
                yield key, _verdict_from(cached, key)
            return

    info = _bootstrap.load()
    control_result = _controls.run_controls(info, clean_tlds)

    jobs: list = [(("domain", tld), partial(_domain_verdict, label, tld, info, control_result))
                  for tld in clean_tlds]
    jobs.extend((key, partial(_source, key, label)) for key in SOURCE_KEYS)

    verdicts = {}
    with ThreadPoolExecutor(max_workers=min(len(jobs), FANOUT_WORKERS),
                            thread_name_prefix="availability-source") as pool:
        futures = {pool.submit(job): key for key, job in jobs}
        for future in as_completed(futures):
            key = futures[future]
            verdicts[key] = verdict = future.result()
            yield key, verdict

    assembled = _assemble(label, clean_tlds, info, control_result, verdicts)
    if cache is not None:
        cache.put(label, clean_tlds, assembled)
    if document is not None:
        document.update(assembled)


def _verdict_from(cached, key):
    sources = cached["sources"]
    if isinstance(key, tuple):
        return sources["domain"][key[1]]
    return sources[key]


def _domain_verdict(label, tld, info, control_result):
    """The domain verdict for one TLD: controls first, registry second."""
    if not info.tlds:
        return _rdap.unavailable(info)
    if tld in control_result["rate_limited"]:
        limited = control_result["rate_limited"][tld]
        seconds = limited.get("retry_after")
        return _rdap.verdict(
            "error",
            limited["evidence"],
            note=(f"rate-limited (retry after {seconds}s); not probed until "
                  f"{limited.get('retry_at')}"),
            reason="rate-limited",
            retry_after_s=seconds,
        )
    if tld in control_result["failed_tlds"]:
        return _rdap.verdict(
            "error",
            control_result["failed_tlds"][tld],
            note="control failed for this TLD, so its verdict is untrusted",
            reason="upstream",
        )
    return _rdap.check_domain(label, tld, info)


def _source(key, label):
    return getattr(_sources, "check_" + key)(label)


def _assemble(label, clean_tlds, info, control_result, verdicts):
    """The one place a document is built: the full and streamed paths agree."""
    return {
        "name": label,
        "checked_at": utcnow(),
        "sources": {
            "domain": {tld: verdicts[("domain", tld)] for tld in clean_tlds},
            "github": verdicts["github"],
            "npm": verdicts["npm"],
            "pypi": verdicts["pypi"],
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


def sweep_controls():
    """Assert every seed in ``controls.json`` and cache the result.

    The daily job behind ``python3 -m availability --sweep``: one command a
    cron line can run, so a normal check never has to be the thing that finds
    out a registry is throttling us.
    """
    return _controls.sweep(_bootstrap.load())
