"""The web service, tested through a real socket: routes, limits, honesty.

Offline and fast: the engine is either a stub or the real ``check_name`` with
``net.fetch`` patched. Nothing here reaches a registry.

The one test that matters most is :class:`NoForkTests`: it asserts that the
service's answer *is* the engine's document, byte for byte after JSON decoding,
under the same stub. If someone ever reimplements a verdict rule in the
transport layer, that test fails.
"""

import contextlib
import http.client
import io
import json
import os
import socket
import threading
import time
import tempfile
import unittest
from unittest import mock

import availability
from availability import check_name, net, rdap as rdap_module
from availability import results, sources as sources_module
from webapp import server as webapp
from webapp.limits import RateLimiter
from support import (BOOTSTRAP_URL, FakeFetch, bootstrap_payload, domain_body,
                     json_response, status_response)

RDAP = "https://rdap.verisign.com/com/v1/"
CHECKED_AT = "2026-12-09T15:00:00Z"


# ---------------------------------------------------------------------------
# Fixtures


def document(name="brinwold", tlds=("com",), status="taken"):
    """A document in exactly the shape the engine emits."""
    domain = {
        tld: {"status": status,
              "evidence": f"https://rdap.example/{name}.{tld}",
              "checked_at": CHECKED_AT}
        for tld in tlds
    }
    return {
        "name": name,
        "checked_at": CHECKED_AT,
        "sources": {
            "domain": domain,
            "github": {"status": status, "evidence": "https://api.github.com/users/" + name,
                       "checked_at": CHECKED_AT},
            "npm": {"status": status, "evidence": "https://registry.npmjs.org/" + name,
                    "checked_at": CHECKED_AT},
            "pypi": {"status": status, "evidence": "https://pypi.org/pypi/" + name + "/json",
                     "checked_at": CHECKED_AT},
        },
        "controls_failed": [],
        "tool": {"version": availability.__version__},
    }


def route_ok(url, headers=None):
    if url == BOOTSTRAP_URL:
        return json_response(bootstrap_payload({"com": [RDAP]}))
    if url in (RDAP + "domain/brinwold.com", RDAP + "domain/google.com"):
        return json_response(domain_body(url.rsplit("/", 1)[-1]))
    if url.startswith(RDAP + "domain/"):
        return status_response(404)  # the negative control: an honest registry
    if "api.github.com" in url:
        return json_response({"login": "brinwold", "type": "Organization"})
    if "npmjs" in url or "pypi.org" in url:
        return status_response(404)
    return status_response(500)


class Clock:
    """A clock a test can stop, so the token bucket is arithmetic not sleep."""

    def __init__(self, now=1_000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def header(self, name, default=None):
        return self.headers.get(name.lower(), default)


class ServerCase(unittest.TestCase):
    CAPACITY = 20
    REFILL = 10
    CONCURRENT = 8

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.home.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AVAIL_RDAP_BOOTSTRAP", None)
        self.clock = Clock()
        self.calls = []
        self.app = None
        self.server = None

    # -- server lifecycle --------------------------------------------------

    def engine(self, name, tlds, cache=None):
        self.calls.append((name, tuple(tlds)))
        return document(name, tuple(tlds))

    def start(self, engine=None, capacity=None, refill=None, concurrent=None):
        settings = webapp.Settings(
            port=0,
            host="127.0.0.1",
            capacity=self.CAPACITY if capacity is None else capacity,
            refill_per_min=self.REFILL if refill is None else refill,
            max_concurrent_checks=self.CONCURRENT if concurrent is None else concurrent,
        )
        self.app = webapp.App(settings=settings,
                              engine=engine or self.engine,
                              clock=self.clock)
        self.server = webapp.make_server(self.app)
        self.port = self.server.server_address[1]
        quiet = mock.patch.object(webapp.Handler, "log_message", lambda *a, **k: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.stop)
        return self.app

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.app.close()
            self.server = None

    # -- requests ----------------------------------------------------------

    def request(self, method, path, body=None, headers=None, timeout=15):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            raw = conn.getresponse()
            data = raw.read()
            return Response(raw.status,
                            {name.lower(): value for name, value in raw.getheaders()},
                            data)
        finally:
            conn.close()

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, payload, **kwargs):
        body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
        return self.request("POST", "/check", body=body,
                            headers={"Content-Type": "application/json"}, **kwargs)

    # -- assertions --------------------------------------------------------

    def assert_error(self, response, status, code):
        self.assertEqual(response.status, status, response.body)
        payload = response.json()
        self.assertEqual(set(payload), {"error"})
        self.assertEqual(set(payload["error"]), {"code", "message"})
        self.assertEqual(payload["error"]["code"], code, payload)
        self.assertIsInstance(payload["error"]["message"], str)

    def raw_request(self, request_line, headers=(), body=b"", half_close=False):
        """Write a request by hand, for the shapes http.client refuses to send."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.connect()
            conn.sock.sendall(request_line.encode() + b"\r\n")
            for name, value in headers:
                conn.sock.sendall(f"{name}: {value}\r\n".encode())
            conn.sock.sendall(b"\r\n" + body)
            if half_close:
                conn.sock.shutdown(socket.SHUT_WR)
            raw = http.client.HTTPResponse(conn.sock, method="POST")
            raw.begin()
            return Response(raw.status,
                            {name.lower(): value for name, value in raw.getheaders()},
                            raw.read())
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Routes


class HealthAndStaticTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_healthz_is_json_and_touches_no_engine(self):
        response = self.get("/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(self.calls, [])

    def test_the_page_is_served_at_root(self):
        response = self.get("/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.header("content-type"), "text/html")
        self.assertIn(b"availability", response.body)

    def test_static_files_are_served_under_the_static_prefix(self):
        response = self.get("/static/index.html")
        self.assertEqual(response.status, 200)
        self.assertIn(b"<!doctype html>", response.body)

    def test_traversal_out_of_static_is_refused(self):
        for path in ("/../availability/net.py",
                     "/%2e%2e/availability/net.py",
                     "/static/../../availability/net.py",
                     "/..%2favailability%2fnet.py"):
            response = self.get(path)
            self.assert_error(response, 404, "not_found")

    def test_unknown_route_is_404_json(self):
        self.assert_error(self.get("/nope"), 404, "not_found")
        response = self.request("POST", "/nope", body=b"{}",
                                headers={"Content-Length": "2"})
        self.assert_error(response, 404, "not_found")

    def test_posting_to_the_health_route_is_405_with_allow(self):
        response = self.request("POST", "/healthz", body=b"{}",
                                headers={"Content-Length": "2"})
        self.assertEqual(response.status, 405)
        self.assertEqual(response.header("allow"), "GET")
        self.assertEqual(response.json()["error"]["code"], "method_not_allowed")

    def test_deleting_the_check_route_is_405(self):
        response = self.request("DELETE", "/check")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.header("allow"), "GET, POST")

    def test_put_on_a_static_file_is_405_not_404(self):
        response = self.request("PUT", "/")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.header("allow"), "GET")

    def test_no_cors_headers_are_emitted(self):
        for response in (self.get("/check?name=brinwold"), self.get("/healthz")):
            self.assertIsNone(response.header("access-control-allow-origin"))


class GetCheckTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_a_get_returns_the_engine_document(self):
        response = self.get("/check?name=brinwold")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json(), document("brinwold", ("com",)))
        self.assertEqual(self.calls, [("brinwold", ("com",))])

    def test_tlds_are_split_and_passed_through(self):
        response = self.get("/check?name=brinwold&tlds=com,dev")
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls, [("brinwold", ("com", "dev"))])
        self.assertEqual(set(response.json()["sources"]["domain"]), {"com", "dev"})

    def test_a_missing_name_is_400(self):
        self.assert_error(self.get("/check"), 400, "missing_name")
        self.assert_error(self.get("/check?name="), 400, "missing_name")
        self.assert_error(self.get("/check?name=a&name=b"), 400, "missing_name")
        self.assertEqual(self.calls, [])

    def test_an_invalid_name_is_400(self):
        self.assert_error(self.get("/check?name=b%24d"), 400, "invalid_name")
        self.assert_error(self.get("/check?name=brinwold.com"), 400, "invalid_name")
        self.assertEqual(self.calls, [])

    def test_an_invalid_tld_is_400(self):
        self.assert_error(self.get("/check?name=brinwold&tlds=c0m%21"), 400, "invalid_tld")
        self.assert_error(self.get("/check?name=brinwold&tlds="), 400, "invalid_tld")
        self.assertEqual(self.calls, [])

    def test_a_thousand_tlds_is_one_token_and_a_bounded_cost(self):
        # One token per *name* is the plan's price, so the TLD list needs its
        # own bound or a single request could probe every registry there is.
        many = ",".join(f"tld{i}" for i in range(11))
        self.assert_error(self.get(f"/check?name=brinwold&tlds={many}"), 400,
                          "too_many_tlds")
        ten = ",".join(f"tld{i}" for i in range(10))
        self.assertEqual(self.get(f"/check?name=brinwold&tlds={ten}").status, 200)


class PostCheckTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_a_batch_answers_in_input_order(self):
        response = self.post({"names": ["one", "two", "three"], "tlds": ["com"]})
        self.assertEqual(response.status, 200)
        self.assertEqual([doc["name"] for doc in response.json()["results"]],
                         ["one", "two", "three"])
        # The pool may start them in any order; the response order is the promise.
        self.assertCountEqual(self.calls, [("one", ("com",)), ("two", ("com",)),
                                           ("three", ("com",))])

    def test_duplicates_collapse_to_one_document(self):
        response = self.post({"names": ["same", "same", "other"], "tlds": ["com"]})
        self.assertEqual(response.status, 200)
        self.assertEqual([doc["name"] for doc in response.json()["results"]],
                         ["same", "other"])
        self.assertEqual(len(self.calls), 2)

    def test_ten_names_are_allowed(self):
        names = [f"name{i}" for i in range(10)]
        response = self.post({"names": names, "tlds": ["com"]})
        self.assertEqual(response.status, 200)
        self.assertEqual(len(response.json()["results"]), 10)

    def test_eleven_names_are_rejected_before_any_work(self):
        response = self.post({"names": [f"name{i}" for i in range(11)]})
        self.assert_error(response, 400, "batch_too_large")
        self.assertEqual(self.calls, [])

    def test_the_shared_tld_list_applies_to_every_name(self):
        response = self.post({"names": ["a", "b"], "tlds": ["com", "dev"]})
        self.assertEqual(response.status, 200)
        for doc in response.json()["results"]:
            self.assertEqual(set(doc["sources"]["domain"]), {"com", "dev"})
        self.assertTrue(all(tlds == ("com", "dev") for _, tlds in self.calls))

    def test_tlds_default_to_com(self):
        response = self.post({"names": ["solo"]})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls, [("solo", ("com",))])

    def test_an_empty_names_list_is_400(self):
        self.assert_error(self.post({"names": []}), 400, "missing_name")
        self.assert_error(self.post({"names": "one"}), 400, "missing_name")
        self.assert_error(self.post({}), 400, "missing_name")

    def test_non_string_names_are_400(self):
        self.assert_error(self.post({"names": [1, 2]}), 400, "invalid_name")

    def test_tlds_must_be_a_list_of_strings(self):
        self.assert_error(self.post({"names": ["a"], "tlds": [1]}), 400, "invalid_tld")

    def test_malformed_bodies_are_400(self):
        for body in ("{not json", "", "[]", "null", '"a string"'):
            response = self.post_raw(body)
            self.assert_error(response, 400, "malformed_body")

    def post_raw(self, body):
        return self.request("POST", "/check", body=body,
                            headers={"Content-Type": "application/json"})

    def test_bad_json_is_never_a_500(self):
        self.assert_error(self.post_raw(b"\xff\xfe\x00"), 400, "malformed_body")


class BodyLimitTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_an_oversized_body_is_413(self):
        response = self.request("POST", "/check", body=b"{}",
                                headers={"Content-Length": "70000",
                                         "Content-Type": "application/json"})
        self.assert_error(response, 413, "body_too_large")
        self.assertEqual(self.calls, [])

    def test_a_post_without_content_length_is_400(self):
        response = self.raw_request("POST /check HTTP/1.1",
                                    [("Host", "127.0.0.1")])
        self.assert_error(response, 400, "length_required")
        self.assertEqual(self.calls, [])

    def test_a_truncated_body_is_400(self):
        # Promises 40 bytes, sends 2, then closes the write side.
        response = self.raw_request(
            "POST /check HTTP/1.1",
            [("Host", "127.0.0.1"), ("Content-Length", "40"), ("Connection", "close")],
            body=b"{}", half_close=True)
        self.assert_error(response, 400, "malformed_body")


# ---------------------------------------------------------------------------
# Limits


class RateLimitTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_name_after_the_burst_is_429(self):
        for i in range(self.CAPACITY):
            self.assertEqual(self.get(f"/check?name=name{i}").status, 200)
        response = self.get("/check?name=one-too-many")
        self.assert_error(response, 429, "rate_limited")
        retry = int(response.header("retry-after"))
        self.assertGreaterEqual(retry, 1)

    def test_a_batch_costs_one_token_per_name(self):
        # Two 10-name batches exhaust the 20-token bucket; the next check is 429.
        for attempt in range(2):
            response = self.post({"names": [f"b{attempt}n{i}" for i in range(10)]})
            self.assertEqual(response.status, 200, response.body)
        self.assert_error(self.get("/check?name=late"), 429, "rate_limited")

    def test_duplicates_are_charged_once(self):
        self.start(capacity=2)
        # A fresh server, a fresh bucket: same name twice is one name.
        self.assertEqual(self.post({"names": ["a", "a"]}).status, 200)
        self.assertEqual(self.post({"names": ["b"]}).status, 200)
        self.assert_error(self.post({"names": ["c"]}), 429, "rate_limited")

    def test_healthz_and_the_page_stay_open_when_limited(self):
        for i in range(self.CAPACITY):
            self.get(f"/check?name=name{i}")
        self.assert_error(self.get("/check?name=blocked"), 429, "rate_limited")
        self.assertEqual(self.get("/healthz").status, 200)
        self.assertEqual(self.get("/").status, 200)

    def test_the_retry_after_is_the_real_wait(self):
        for i in range(self.CAPACITY):
            self.get(f"/check?name=name{i}")
        response = self.get("/check?name=blocked")
        retry = int(response.header("retry-after"))
        self.assertEqual(retry, 6)  # one token at 10/min = 6 s
        self.clock.advance(retry)
        self.assertEqual(self.get("/check?name=allowed-again").status, 200)

    def test_the_bucket_refills_at_the_configured_rate(self):
        for i in range(self.CAPACITY):
            self.get(f"/check?name=name{i}")
        self.clock.advance(60)  # a full minute: ten more names
        for i in range(self.REFILL):
            self.assertEqual(self.get(f"/check?name=later{i}").status, 200)
        self.assert_error(self.get("/check?name=over"), 429, "rate_limited")


class RateLimiterUnitTests(unittest.TestCase):
    def test_keys_are_independent(self):
        limiter = RateLimiter(capacity=1, refill_per_min=10, clock=Clock())
        self.assertIsNone(limiter.take("1.2.3.4", 1))
        self.assertIsNotNone(limiter.take("1.2.3.4", 1))
        self.assertIsNone(limiter.take("5.6.7.8", 1))

    def test_a_cost_larger_than_capacity_is_never_allowed(self):
        limiter = RateLimiter(capacity=5, refill_per_min=10, clock=Clock())
        self.assertIsNotNone(limiter.take("ip", 10))
        self.assertGreaterEqual(limiter.take("ip", 10), 1)

    def test_zero_refill_is_a_hard_cap_with_an_honest_wait(self):
        limiter = RateLimiter(capacity=2, refill_per_min=0, clock=Clock())
        self.assertIsNone(limiter.take("ip", 2))
        self.assertEqual(limiter.take("ip", 1), 60)

    def test_idle_buckets_are_pruned(self):
        clock = Clock()
        limiter = RateLimiter(capacity=3, refill_per_min=1, clock=clock)
        limiter.take("a", 3)
        clock.advance(3600 * 2)
        limiter.take("b", 1)
        limiter.prune()
        self.assertEqual(len(limiter), 1)


# ---------------------------------------------------------------------------
# Concurrency: the deadlock the plan warns about


class ConcurrencyTests(ServerCase):
    def test_a_batch_fans_out_without_holding_a_slot_itself(self):
        """With 2 slots and 6 names, a batch must complete, two at a time.

        The failure this pins: a handler that acquired a slot itself and then
        submitted 6 tasks would deadlock after the pool filled.
        """
        in_flight = 0
        peak = 0
        guard = threading.Lock()

        def engine(name, tlds, cache=None):
            nonlocal in_flight, peak
            with guard:
                in_flight += 1
                peak = max(peak, in_flight)
            try:
                time.sleep(0.05)
                return document(name, tuple(tlds))
            finally:
                with guard:
                    in_flight -= 1

        self.start(engine=engine, concurrent=2)
        response = self.post({"names": [f"n{i}" for i in range(6)]}, timeout=10)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(peak, 2)

    def test_a_get_holds_one_slot_only(self):
        self.start(concurrent=1)
        self.assertEqual(self.get("/check?name=brinwold", timeout=10).status, 200)
        self.assertEqual(self.get("/check?name=brinwold", timeout=10).status, 200)


# ---------------------------------------------------------------------------
# Honesty: verdicts and the one-engine rule


class UpstreamRateLimitTests(ServerCase):
    def test_an_upstream_429_is_an_error_verdict_inside_a_200_document(self):
        def route(url, headers=None):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload({"com": [RDAP]}))
            if "/domain/" in url:
                return status_response(429, {"retry-after": "3600"})
            return status_response(429, {"retry-after": "3600"})

        self.start(engine=check_name)
        with mock.patch.object(net, "fetch", FakeFetch(route)):
            response = self.get("/check?name=brinwold")

        self.assertEqual(response.status, 200)
        document_json = response.json()
        verdict = document_json["sources"]["domain"]["com"]
        self.assertEqual(verdict["status"], "error")
        self.assertNotEqual(verdict["status"], "free")
        # A rate-limited control is not a control *failure*: the run is intact.
        self.assertEqual(document_json["controls_failed"], [])

    def test_a_broken_bootstrap_is_still_a_200_document(self):
        def route(url, headers=None):
            raise net.TransportError("no network")

        self.start(engine=check_name)
        with mock.patch.object(net, "fetch", FakeFetch(route)):
            response = self.get("/check?name=brinwold")

        self.assertEqual(response.status, 200)
        body = response.json()
        self.assertEqual(body["sources"]["domain"]["com"]["status"], "error")
        self.assertEqual(body["controls_failed"][0]["control"], "bootstrap")

    def test_an_engine_bug_is_a_500_without_a_traceback_in_the_body(self):
        def engine(name, tlds, cache=None):
            raise RuntimeError("disk on fire at /home/agents/secret")

        self.start(engine=engine)
        with contextlib.redirect_stderr(io.StringIO()):
            response = self.get("/check?name=brinwold")
        self.assert_error(response, 500, "internal_error")
        self.assertNotIn("secret", response.body.decode())


class NoForkTests(ServerCase):
    """The AC made mechanical: the service cannot hold a second set of rules."""

    def test_the_service_response_is_exactly_the_engine_document(self):
        self.start(engine=check_name)
        with mock.patch.object(net, "fetch", FakeFetch(route_ok)), \
                mock.patch.object(availability, "utcnow", lambda: CHECKED_AT), \
                mock.patch.object(rdap_module, "utcnow", lambda: CHECKED_AT), \
                mock.patch.object(sources_module, "utcnow", lambda: CHECKED_AT):
            # Warm the bootstrap and control caches so both calls take the same
            # path (the first call ever is the only one that fetches them).
            warm = check_name("brinwold", ("com",))
            self.assertEqual(warm["sources"]["domain"]["com"]["status"], "taken")
            expected = check_name("brinwold", ("com",))
            response = self.get("/check?name=brinwold&tlds=com")

        self.assertEqual(response.status, 200)
        self.assertEqual(response.json(), expected)
        # And the document is the real thing, not the fixture.
        self.assertEqual(expected["sources"]["domain"]["com"]["evidence"],
                         RDAP + "domain/brinwold.com")

    def test_a_batch_document_equals_the_per_name_documents(self):
        self.start(engine=check_name)
        with mock.patch.object(net, "fetch", FakeFetch(route_ok)), \
                mock.patch.object(availability, "utcnow", lambda: CHECKED_AT), \
                mock.patch.object(rdap_module, "utcnow", lambda: CHECKED_AT), \
                mock.patch.object(sources_module, "utcnow", lambda: CHECKED_AT):
            # Warm the bootstrap and control caches: both paths must then be
            # "cached", or the comparison is about the caches, not the engine.
            check_name("warm", ("com",))
            first = check_name("alpha", ("com",))
            second = check_name("beta", ("com",))
            batch = self.post({"names": ["alpha", "beta"], "tlds": ["com"]})
            single = self.get("/check?name=alpha")

        self.assertEqual(batch.status, 200)
        self.assertEqual(batch.json()["results"], [first, second])
        # The follow-up GET is a repeat question, so it comes from the results
        # cache: same document, original timestamp, `cached: true`.
        single_doc = single.json()
        self.assertTrue(single_doc.pop("cached"))
        single_doc.pop("cache")
        self.assertEqual(single_doc, first)


if __name__ == "__main__":
    unittest.main()
