import re
import unittest

from availability import net, rdap
from availability.bootstrap import Bootstrap
from support import (BOOTSTRAP_URL, FakeFetch, domain_body, json_response,
                     status_response)

CHECKED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def boot(mapping=None, state="refreshed", url=BOOTSTRAP_URL):
    return Bootstrap(url, mapping if mapping is not None else {
        "com": ["https://rdap.verisign.com/com/v1/"],
        "dev": ["https://pubapi.registry.google/rdap/"],
    }, state, 0.0)


class TakenTests(unittest.TestCase):
    def test_200_with_domain_object_is_taken_with_events(self):
        fake = FakeFetch(lambda url, headers: json_response(
            domain_body("brinwald.com", "2026-11-09T00:00:00Z", "2027-11-09T00:00:00Z")))
        outcome = rdap.check_domain("brinwald", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertEqual(outcome["evidence"],
                         "https://rdap.verisign.com/com/v1/domain/brinwald.com")
        self.assertEqual(outcome["events"], {"registration": "2026-11-09",
                                             "expiration": "2027-11-09"})
        self.assertRegex(outcome["checked_at"], CHECKED_AT)

    def test_200_without_events_still_taken(self):
        fake = FakeFetch(lambda url, headers: json_response(
            domain_body("google.com", None, None)))
        outcome = rdap.check_domain("google", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertNotIn("events", outcome)


class FreeTests(unittest.TestCase):
    def test_404_is_free_from_the_status_line_alone(self):
        # Real .com 404s arrive as headers then a truncated stream: no body at all.
        fake = FakeFetch(lambda url, headers: status_response(404))
        outcome = rdap.check_domain("zzqqxx9k3m2p1", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "free")
        self.assertEqual(outcome["evidence"],
                         "https://rdap.verisign.com/com/v1/domain/zzqqxx9k3m2p1.com")

    def test_free_needs_no_body_parsing(self):
        fake = FakeFetch(lambda url, headers: status_response(404, {"content-type": "application/rdap+json"}))
        self.assertEqual(rdap.check_domain("nobody", "dev", boot(), fetch=fake)["status"], "free")


class ErrorTests(unittest.TestCase):
    def test_5xx_is_error_never_free(self):
        fake = FakeFetch(lambda url, headers: status_response(503))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertIn("503", outcome["note"])

    def test_429_and_403_are_errors(self):
        for code in (429, 403):
            fake = FakeFetch(lambda url, headers, code=code: status_response(code))
            self.assertEqual(rdap.check_domain("brinwold", "com", boot(), fetch=fake)["status"],
                             "error")

    def test_transport_failure_is_error_and_retried_once(self):
        fake = FakeFetch(lambda url, headers: (_ for _ in ()).throw(
            net.TransportError("connection reset")))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(len(fake.calls), 2)  # one retry, then error

    def test_transport_then_success_on_retry_is_taken(self):
        replies = [net.TransportError("reset"), json_response(domain_body("google.com"))]

        def route(url, headers):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        fake = FakeFetch(route)
        self.assertEqual(rdap.check_domain("google", "com", boot(), fetch=fake)["status"], "taken")
        self.assertEqual(len(fake.calls), 2)

    def test_unparseable_200_is_error_never_taken(self):
        fake = FakeFetch(lambda url, headers: net.Response(200, {"content-type": "text/html"}, b"<html>"))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertIn("unparseable", outcome["note"])

    def test_200_that_is_not_a_domain_object_is_error(self):
        fake = FakeFetch(lambda url, headers: json_response({"objectClassName": "entity"}))
        outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertIn("objectClassName", outcome["note"])

    def test_exception_never_maps_to_free(self):
        for exc in (net.TransportError("boom"), TimeoutError("slow")):
            def route(url, headers, exc=exc):
                raise exc
            fake = FakeFetch(route)
            # TimeoutError is not TransportError; the transport wraps it in real
            # life, so assert the strong property here: no exception path is free.
            try:
                outcome = rdap.check_domain("brinwold", "com", boot(), fetch=fake)
            except TimeoutError:
                continue
            self.assertEqual(outcome["status"], "error")


class UnverifiedTests(unittest.TestCase):
    def test_tld_absent_from_bootstrap_is_unverified(self):
        fake = FakeFetch(lambda url, headers: self.fail("must not probe a TLD with no RDAP service"))
        outcome = rdap.check_domain("github", "io", boot(), fetch=fake)
        self.assertEqual(outcome["status"], "unverified")
        self.assertEqual(outcome["evidence"], BOOTSTRAP_URL)
        self.assertIn("no RDAP", outcome["note"])

    def test_http_only_registry_is_unverified_not_free(self):
        fake = FakeFetch(lambda url, headers: self.fail("cleartext registry must not be probed"))
        info = boot({"kg": ["http://rdap.cctld.kg/"]})
        outcome = rdap.check_domain("example", "kg", info, fetch=fake)
        self.assertEqual(outcome["status"], "unverified")
        self.assertIn("HTTPS", outcome["note"])

    def test_absent_bootstrap_gives_error_everywhere(self):
        info = Bootstrap(BOOTSTRAP_URL, {}, "unavailable", None, "bootstrap fetch failed")
        outcome = rdap.unavailable(info)
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(outcome["evidence"], BOOTSTRAP_URL)


class EndpointListTests(unittest.TestCase):
    def setUp(self):
        self.second = "https://backup.example/rdap/"

    def test_first_definitive_answer_wins(self):
        calls = []

        def route(url, headers):
            calls.append(url)
            if url.startswith("https://rdap.verisign.com/"):
                return status_response(404)
            return json_response(domain_body("brinwold.com"))

        fake = FakeFetch(route)
        outcome = rdap.check_domain("brinwold", "com",
                                    boot({"com": ["https://rdap.verisign.com/com/v1/", self.second]}),
                                    fetch=fake)
        self.assertEqual(outcome["status"], "free")
        self.assertEqual(len(calls), 1)  # the second endpoint was never needed

    def test_a_failing_endpoint_falls_through_to_the_next(self):
        def route(url, headers):
            if url.startswith("https://rdap.verisign.com/"):
                return status_response(500)
            return json_response(domain_body("brinwold.com"))

        fake = FakeFetch(route)
        outcome = rdap.check_domain("brinwold", "com",
                                    boot({"com": ["https://rdap.verisign.com/com/v1/", self.second]}),
                                    fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertTrue(outcome["evidence"].startswith(self.second))

    def test_all_endpoints_failing_is_error(self):
        fake = FakeFetch(lambda url, headers: status_response(503))
        outcome = rdap.check_domain("brinwold", "com",
                                    boot({"com": ["https://a.example/", "https://b.example/"]}),
                                    fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertTrue(outcome["evidence"].startswith("https://b.example/"))

    def test_trailing_slash_is_handled_once(self):
        fake = FakeFetch(lambda url, headers: status_response(404))
        rdap.check_domain("x", "com", boot({"com": ["https://base.example/rdap///"]}), fetch=fake)
        self.assertEqual(fake.calls[0][0], "https://base.example/rdap/domain/x.com")


if __name__ == "__main__":
    unittest.main()
