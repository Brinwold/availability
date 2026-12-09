"""Shared fakes for the offline test suite. No network, no third-party code."""

import json
import time

from availability.net import Response, TransportError

BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"


def json_response(payload, status=200, headers=None):
    merged = {"content-type": "application/json"}
    merged.update(headers or {})
    return Response(status, merged, json.dumps(payload).encode("utf-8"))


def status_response(status, headers=None):
    """A reply with no body: what a real 404-with-truncated-stream looks like."""
    return Response(status, headers or {}, None)


class FakeFetch:
    """Callable transport: ``route(url, headers)`` returns a Response or raises."""

    def __init__(self, route):
        self.route = route
        self.calls = []

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        return self.route(url, headers or {})

    @property
    def urls(self):
        return [url for url, _ in self.calls]


def bootstrap_payload(mapping, tld_first=True):
    """Build a services array; ``mapping`` is {tld: [base urls]}."""
    services = []
    for tld, urls in mapping.items():
        if tld_first:
            services.append([[tld], list(urls)])
        else:
            services.append([list(urls), [tld]])
    return {"description": "fixture", "services": services}


def write_cache(path, body, fetched_at=None, etag='W/"fixture"', url=BOOTSTRAP_URL):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "url": url,
        "etag": etag,
        "fetched_at": time.time() if fetched_at is None else fetched_at,
        "body": body,
    }), encoding="utf-8")
    return path


def domain_body(name, registration="2020-01-01T00:00:00Z", expiration="2030-01-01T00:00:00Z"):
    events = []
    if registration:
        events.append({"eventAction": "registration", "eventDate": registration})
    if expiration:
        events.append({"eventAction": "expiration", "eventDate": expiration})
    return {"objectClassName": "domain", "ldhName": name, "events": events}
