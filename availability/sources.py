"""GitHub, npm and PyPI probes: same verdict vocabulary, same honesty rules.

The token, if any, is sent only to api.github.com and never appears in a
verdict or an evidence URL.
"""

from __future__ import annotations

import os
import urllib.parse

from . import net
from .clock import utcnow
from .rdap import verdict

GITHUB_USER = "https://api.github.com/users/"
NPM_PACKAGE = "https://registry.npmjs.org/"
PYPI_JSON = "https://pypi.org/pypi/{}/json"


def _outcome(url, response, checked_at, on_taken):
    if response.status == 200:
        return on_taken()
    if response.status == 404:
        return verdict("free", url, checked_at)
    if response.status == 403:
        return verdict(
            "error",
            url,
            checked_at,
            note="registry refused the request: HTTP 403 (rate limit or permission)",
        )
    return verdict("error", url, checked_at, note=f"registry answered HTTP {response.status}")


def _transport_error(url, exc, checked_at):
    return verdict("error", url, checked_at, note=f"transport error: {exc}")


def check_github(name, fetch=None, token=None):
    fetch = fetch or net.fetch
    checked_at = utcnow()
    url = GITHUB_USER + urllib.parse.quote(name)
    headers = {"Accept": "application/vnd.github+json"}
    token = token if token is not None else os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = fetch(url, headers=headers)
    except net.TransportError as exc:
        return _transport_error(url, exc, checked_at)

    def taken():
        try:
            body = response.json()
        except (ValueError, UnicodeDecodeError):
            return verdict("error", url, checked_at, note="GitHub answered 200 with an unparseable body")
        kind = body.get("type") if isinstance(body, dict) else None
        return verdict("taken", url, checked_at, type=kind)

    return _outcome(url, response, checked_at, taken)


def check_npm(name, fetch=None):
    fetch = fetch or net.fetch
    checked_at = utcnow()
    url = NPM_PACKAGE + urllib.parse.quote(name)
    try:
        response = fetch(url)
    except net.TransportError as exc:
        return _transport_error(url, exc, checked_at)
    return _outcome(url, response, checked_at, lambda: verdict("taken", url, checked_at))


def check_pypi(name, fetch=None):
    fetch = fetch or net.fetch
    checked_at = utcnow()
    url = PYPI_JSON.format(urllib.parse.quote(name))
    try:
        response = fetch(url)
    except net.TransportError as exc:
        return _transport_error(url, exc, checked_at)
    return _outcome(url, response, checked_at, lambda: verdict("taken", url, checked_at))


def check_sources(name, fetch=None, github_token=None):
    return {
        "github": check_github(name, fetch=fetch, token=github_token),
        "npm": check_npm(name, fetch=fetch),
        "pypi": check_pypi(name, fetch=fetch),
    }
