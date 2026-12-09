"""The four engine seams the §8 ruling pins, each tested where it lives.

* ``reason`` / ``retry_after_s`` on error documents -- a closed enum, decided
  where the error is produced.
* ``checked_at`` is ``null`` for ``unverified``: nothing was asked.
* ``net.TIMEOUT`` is 3 s, inside the page's 4 s budget.
* per-source iteration feeds the same per-source documents, and the document it
  assembles is exactly ``check_name``'s.
"""

import contextlib
import os
import tempfile
import unittest
from unittest import mock

import availability
from availability import check_name, iter_checks, net, rdap, results, sources
from availability.bootstrap import Bootstrap
from support import (BOOTSTRAP_URL, FakeFetch, bootstrap_payload, domain_body,
                     json_response, status_response)

CHECKED_AT = "2026-12-09T15:00:00Z"
STAMP = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
RDAP = "https://rdap.verisign.com/com/v1/"
DEV = "https://pubapi.registry.google/rdap/"


def boot():
    return Bootstrap(BOOTSTRAP_URL, {"com": [RDAP], "dev": [DEV]}, "refreshed", 0.0)


def boom(url, headers=None):
    raise net.TransportError("connection refused")


TAKEN = {RDAP + "domain/brinwold.com", RDAP + "domain/google.com",
         DEV + "domain/web.dev"}


def route_ok(url, headers=None):
    if url == BOOTSTRAP_URL:
        return json_response(bootstrap_payload({"com": [RDAP], "dev": [DEV]}))
    # The control seeds must answer 200, or the run is "control failed".
    if url in TAKEN:
        return json_response(domain_body(url.rsplit("/", 1)[-1]))
    if "/domain/" in url:
        return status_response(404)
    if "api.github.com" in url:
        return json_response({"login": "brinwold", "type": "Organization"})
    if "npmjs" in url or "pypi.org" in url:
        return status_response(404)
    return status_response(500)


@contextlib.contextmanager
def frozen(route=route_ok):
    with mock.patch.object(net, "fetch", FakeFetch(route)), \
            mock.patch.object(availability, "utcnow", lambda: CHECKED_AT), \
            mock.patch.object(rdap, "utcnow", lambda: CHECKED_AT), \
            mock.patch.object(sources, "utcnow", lambda: CHECKED_AT):
        yield


class TempHome(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.home.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AVAIL_RDAP_BOOTSTRAP", None)


# ---------------------------------------------------------------------------
# reason / retry_after_s


class DomainReasonTests(unittest.TestCase):
    def test_a_429_is_rate_limited_with_the_registries_own_wait(self):
        fake = FakeFetch(lambda url, headers: status_response(429, {"retry-after": "47"}))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(outcome["reason"], "rate-limited")
        self.assertEqual(outcome["retry_after_s"], 47)
        # The human note stays: the machine enum is an addition, not a swap.
        self.assertIn("rate-limited", outcome["note"])

    def test_a_429_without_a_wait_has_no_retry_after_s(self):
        fake = FakeFetch(lambda url, headers: status_response(429))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["reason"], "rate-limited")
        self.assertNotIn("retry_after_s", outcome)

    def test_every_other_failure_is_upstream(self):
        routes = (
            lambda url, headers: status_response(503),
            boom,
            lambda url, headers: json_response({"objectClassName": "entity"}),
            lambda url, headers: net.Response(200, {}, b"<html>not json"),
        )
        for route in routes:
            outcome = rdap.check_domain("brinwold", "com", boot(), fetch=FakeFetch(route))
            self.assertEqual(outcome["status"], "error")
            self.assertEqual(outcome["reason"], "upstream", outcome)

    def test_the_reason_is_a_closed_enum(self):
        self.assertEqual(rdap.REASONS, ("rate-limited", "upstream"))
        with self.assertRaises(ValueError):
            rdap.verdict("error", "https://x", reason="timeout")
        with self.assertRaises(ValueError):
            rdap.verdict("taken", "https://x", reason="upstream")
        with self.assertRaises(ValueError):
            rdap.verdict("free", "https://x", retry_after_s=10)

    def test_a_rate_limited_verdict_is_recognisable_by_its_reason(self):
        self.assertTrue(rdap.rate_limited({"status": "error", "reason": "rate-limited"}))
        self.assertFalse(rdap.rate_limited({"status": "error", "reason": "upstream"}))
        self.assertFalse(rdap.rate_limited({"status": "free"}))


class SourceReasonTests(unittest.TestCase):
    def test_a_source_429_is_rate_limited(self):
        fake = FakeFetch(lambda url, headers: status_response(429, {"retry-after": "60"}))
        outcome = sources.check_pypi("brinwold", fetch=fake)
        self.assertEqual(outcome["reason"], "rate-limited")
        self.assertEqual(outcome["retry_after_s"], 60)

    def test_a_github_403_that_is_a_rate_limit_says_so(self):
        fake = FakeFetch(lambda url, headers: status_response(
            403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000000"}))
        outcome = sources.check_github("brinwold", fetch=fake, token="t")
        self.assertEqual(outcome["reason"], "rate-limited")
        self.assertIsInstance(outcome.get("retry_after_s", 0), int)

    def test_a_github_403_that_is_not_a_rate_limit_is_upstream(self):
        fake = FakeFetch(lambda url, headers: status_response(403))
        outcome = sources.check_github("brinwold", fetch=fake, token="t")
        self.assertEqual(outcome["reason"], "upstream")
        self.assertNotIn("retry_after_s", outcome)

    def test_a_transport_failure_is_upstream(self):
        outcome = sources.check_npm("brinwold", fetch=FakeFetch(boom))
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(outcome["reason"], "upstream")


# ---------------------------------------------------------------------------
# checked_at


class CheckedAtTests(unittest.TestCase):
    def test_unverified_has_the_key_and_a_null_value(self):
        outcome = rdap.check_domain("brinwold", "zz", boot())
        self.assertEqual(outcome["status"], "unverified")
        self.assertIn("checked_at", outcome)
        self.assertIsNone(outcome["checked_at"])

    def test_a_free_or_error_verdict_still_carries_a_time(self):
        for route in (lambda url, headers: status_response(404),
                      lambda url, headers: status_response(503)):
            outcome = rdap.check_domain("brinwold", "com", boot(), fetch=FakeFetch(route))
            self.assertRegex(outcome["checked_at"], STAMP)


# ---------------------------------------------------------------------------
# the transport timeout


class TransportTests(unittest.TestCase):
    def test_the_source_timeout_fits_inside_the_page_budget(self):
        self.assertEqual(net.TIMEOUT, 3.0)
        self.assertLess(net.TIMEOUT, 4.0)


# ---------------------------------------------------------------------------
# per-source iteration


class IterationTests(TempHome):
    def test_the_rows_are_the_documents_own_verdicts(self):
        with frozen():
            check_name("warm", ("com", "dev"))  # warm boot + control caches
            document = check_name("brinwold", ("com", "dev"))
            received = {}
            rows = list(iter_checks("brinwold", ("com", "dev"), document=received))

        self.assertEqual(received, document)
        self.assertEqual(len(rows), 5)  # two TLDs + three sources
        self.assertEqual(set(key for key, _ in rows),
                         {("domain", "com"), ("domain", "dev"), "github", "npm", "pypi"})
        for key, verdict in rows:
            expected = (document["sources"]["domain"][key[1]] if isinstance(key, tuple)
                        else document["sources"][key])
            self.assertEqual(verdict, expected, key)

    def test_the_stream_fills_the_cache_check_name_would_read(self):
        cache = results.memory_cache()
        with frozen():
            check_name("warm", ("com",))  # warm boot + control caches
            list(iter_checks("brinwold", ("com",), cache=cache))
            cached = cache.get("brinwold", ("com",))
            through_check_name = check_name("brinwold", ("com",), cache=cache)

        self.assertIsNotNone(cached)
        self.assertTrue(cached["cached"])
        self.assertEqual(through_check_name["checked_at"], cached["checked_at"])

    def test_an_error_document_never_enters_the_cache(self):
        cache = results.memory_cache()
        with frozen(lambda url, headers: status_response(503)):
            list(iter_checks("brinwold", ("com",), cache=cache))
        self.assertIsNone(cache.get("brinwold", ("com",)))

    def test_a_cache_hit_streams_every_row_without_asking_again(self):
        cache = results.memory_cache()
        with frozen():
            check_name("warm", ("com",))
            document = check_name("brinwold", ("com",), cache=cache)
        rows = list(iter_checks("brinwold", ("com",), cache=cache))
        self.assertEqual(len(rows), 4)
        self.assertEqual([verdict for _, verdict in rows],
                         [document["sources"]["domain"]["com"], document["sources"]["github"],
                          document["sources"]["npm"], document["sources"]["pypi"]])


if __name__ == "__main__":
    unittest.main()
