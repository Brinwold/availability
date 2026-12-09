"""One HTTPS transport for every registry probe.

``urllib.request`` already follows redirects, honours the proxy environment
variables and verifies TLS, so this module adds only what the honesty rules
need: a hard https rule, a single timeout constant, and a response object that
never reads the body of a non-2xx reply. A free ``.com`` answers ``404``
headers and then truncates the stream, so reading that body would turn a
perfectly good ``free`` into an ``error``.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

#: One request may not sit on a socket longer than this. Three seconds is
#: ~10x the observed per-probe latency and fits inside the page's 4s budget,
#: so a dead registry becomes an honest `error` verdict before the page closes.
TIMEOUT = 3.0
MAX_BODY = 4 * 1024 * 1024
USER_AGENT = "availability/1.2 (+https://github.com/Brinwold/availability)"

# The bootstrap override exists so a local stub server can inject registry
# failures in tests; a cleartext http URL is only ever acceptable on loopback.
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


class TransportError(Exception):
    """No HTTP status arrived: DNS, TLS, connection or timeout failure."""


class Response:
    """Status, headers and (for 2xx only) the body of one HTTP exchange."""

    __slots__ = ("status", "headers", "body", "url")

    def __init__(self, status, headers=None, body=None, url=""):
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body
        self.url = url

    def header(self, name, default=None):
        return self.headers.get(str(name).lower(), default)

    def json(self):
        if not self.body:
            raise ValueError("empty body")
        return json.loads(self.body.decode("utf-8"))


def scheme_allowed(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never downgrade off https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.HTTPError(
                newurl, code, "refusing redirect to a non-https URL", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirect)


def fetch(url, headers=None, timeout=TIMEOUT):
    """One GET. Returns a :class:`Response` or raises :class:`TransportError`."""
    if not scheme_allowed(url):
        raise TransportError(f"refusing non-https URL: {url}")
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise TransportError(f"response larger than {MAX_BODY} bytes: {url}")
            return Response(response.status, dict(response.headers), body, response.geturl())
    except urllib.error.HTTPError as exc:
        # Deliberately never touch exc.read(): the status code is the answer,
        # and a truncated error body must not raise here.
        return Response(exc.code, dict(exc.headers or {}), None, url)
    except (urllib.error.URLError, http.client.HTTPException, socket.timeout,
            ssl.SSLError, TimeoutError, OSError, ValueError) as exc:
        raise TransportError(f"{url}: {type(exc).__name__}: {exc}") from None
