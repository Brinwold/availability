import json
import tempfile
import time
import unittest
from pathlib import Path

from availability import controls
from availability.bootstrap import Bootstrap
from support import BOOTSTRAP_URL, FakeFetch, domain_body, json_response, status_response

BASE = {"com": ["https://rdap.verisign.com/com/v1/"],
        "dev": ["https://pubapi.registry.google/rdap/"],
        "org": ["https://rdap.publicinterestregistry.org/rdap/"]}
SEEDS = {"com": "google.com", "dev": "web.dev", "org": "wikipedia.org"}
NOW = 1_800_000_000.0  # a fixed clock: the cache TTLs are the thing under test


def boot(mapping=None):
    return Bootstrap(BOOTSTRAP_URL, BASE if mapping is None else mapping, "refreshed", 0.0)


def seed_route(url, headers):
    """Every real seed is taken; anything else is a 404 (a healthy registry)."""
    if any(url.endswith("/domain/" + seed) for seed in SEEDS.values()):
        return json_response(domain_body("seed"))
    return status_response(404)


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cache = Path(self.dir.name) / "controls.json"


class OnDemandTests(CacheCase):
    def test_only_the_requested_tlds_are_asserted(self):
        fake = FakeFetch(seed_route)
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW)
        self.assertEqual(result["asserted"], 1)
        self.assertEqual(result["from_cache"], 0)
        self.assertEqual(result["failed"], [])
        # The seed and its negative probe -- nothing for dev or org.
        self.assertEqual(len(fake.calls), 2)
        self.assertTrue(all("verisign" in url or url.count("domain/") == 1
                            for url, _ in fake.calls))
        self.assertEqual(result["tlds"]["com"]["status"], "ok")
        self.assertEqual(result["tlds"]["com"]["source"], "live")

    def test_a_second_run_inside_the_ttl_makes_no_control_request(self):
        controls.run_controls(boot(), ("com",), fetch=FakeFetch(seed_route),
                              controls=SEEDS, cache_path=self.cache, now=NOW)
        fake = FakeFetch(lambda url, headers: self.fail("cached assertion re-probed: " + url))
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW + 60)
        self.assertEqual(result["asserted"], 0)
        self.assertEqual(result["from_cache"], 1)
        self.assertEqual(result["tlds"]["com"]["source"], "cache")
        self.assertEqual(result["tlds"]["com"]["age_hours"], round(60 / 3600, 2))

    def test_an_expired_assertion_is_re_asserted(self):
        controls.run_controls(boot(), ("com",), fetch=FakeFetch(seed_route),
                              controls=SEEDS, cache_path=self.cache, now=NOW)
        fake = FakeFetch(seed_route)
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache,
                                       now=NOW + controls.CONTROL_TTL_SECONDS + 1)
        self.assertEqual(result["asserted"], 1)
        self.assertEqual(result["tlds"]["com"]["age_hours"], 0.0)

    def test_a_changed_seed_invalidates_the_cache_entry(self):
        controls.run_controls(boot(), ("com",), fetch=FakeFetch(seed_route),
                              controls=SEEDS, cache_path=self.cache, now=NOW)
        fake = FakeFetch(seed_route)
        controls.run_controls(boot(), ("com",), fetch=fake,
                              controls={"com": "another-seed.com"},
                              cache_path=self.cache, now=NOW + 60)
        self.assertTrue(any("another-seed.com" in url for url, _ in fake.calls))

    def test_unrequested_tlds_are_never_touched(self):
        fake = FakeFetch(seed_route)
        controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                              cache_path=self.cache, now=NOW)
        self.assertFalse(any("web.dev" in url or "wikipedia.org" in url
                             for url, _ in fake.calls))

    def test_tld_without_rdap_is_not_asserted(self):
        fake = FakeFetch(lambda url, headers: self.fail("no RDAP, no probe: " + url))
        result = controls.run_controls(boot(), ("io",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW)
        self.assertEqual(result["tlds"]["io"]["status"], "unverified")
        self.assertEqual(result["failed"], [])

    def test_tld_without_a_seed_is_unseeded_not_failed(self):
        fake = FakeFetch(seed_route)
        result = controls.run_controls(boot(), ("org",), fetch=fake,
                                       controls={"com": "google.com"},
                                       cache_path=self.cache, now=NOW)
        self.assertEqual(result["tlds"]["org"]["status"], "unseeded")
        self.assertEqual(result["failed"], [])
        self.assertEqual(fake.calls, [])

    def test_cache_file_is_valid_json_after_a_run(self):
        controls.run_controls(boot(), ("com", "dev"), fetch=FakeFetch(seed_route),
                              controls=SEEDS, cache_path=self.cache, now=NOW)
        blob = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(set(blob["tlds"]), {"com", "dev"})
        self.assertEqual(blob["tlds"]["com"]["status"], "ok")

    def test_a_corrupt_cache_entry_is_ignored_and_re_asserted(self):
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps({
            "version": 1,
            "tlds": {"com": {"seed": "google.com", "status": "nonsense"}},
            "sweep": None,
        }), encoding="utf-8")
        result = controls.run_controls(boot(), ("com",), fetch=FakeFetch(seed_route),
                                       controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual(result["asserted"], 1)
        self.assertEqual(result["tlds"]["com"]["status"], "ok")


class FailureTests(CacheCase):
    def test_a_seed_that_is_not_taken_fails_its_tld(self):
        def route(url, headers):
            if "/domain/web.dev" in url:
                return status_response(404)
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return status_response(404)

        result = controls.run_controls(boot(), ("com", "dev"), fetch=FakeFetch(route),
                                       controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual([f["tld"] for f in result["failed"]], ["dev"])
        failure = result["failed"][0]
        self.assertEqual(failure["control"], "web.dev")
        self.assertEqual(failure["status"], "error")
        # The requested TLD's verdicts get forced to error using this URL.
        self.assertEqual(result["failed_tlds"]["dev"],
                         "https://pubapi.registry.google/rdap/domain/web.dev")

    def test_a_seed_that_answers_500_fails_too(self):
        def route(url, headers):
            if "/domain/web.dev" in url:
                return status_response(500)
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return status_response(404)

        result = controls.run_controls(boot(), ("dev",), fetch=FakeFetch(route),
                                       controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual([f["tld"] for f in result["failed"]], ["dev"])
        self.assertEqual(result["failed"][0]["status"], "error")

    def test_a_cached_failure_is_not_re_probed_inside_the_ttl(self):
        def route(url, headers):
            return status_response(404)  # the seed does not resolve

        controls.run_controls(boot(), ("dev",), fetch=FakeFetch(route), controls=SEEDS,
                              cache_path=self.cache, now=NOW)
        fake = FakeFetch(lambda url, headers: self.fail("cached failure re-probed: " + url))
        result = controls.run_controls(boot(), ("dev",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW + 60)
        self.assertEqual(result["asserted"], 0)
        self.assertEqual(result["from_cache"], 1)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["source"], "cache")

    def test_negative_control_that_is_not_404_fails(self):
        def route(url, headers):
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return json_response(domain_body("squatted"))  # answers everything

        result = controls.run_controls(boot(), ("com",), fetch=FakeFetch(route),
                                       controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("negative", result["failed"][0]["reason"])
        self.assertEqual(result["failed"][0]["tld"], "com")
        self.assertIn("com", result["failed_tlds"])

    def test_unavailable_bootstrap_fails_without_any_request(self):
        fake = FakeFetch(lambda url, headers: self.fail("no bootstrap, no probes"))
        info = Bootstrap(BOOTSTRAP_URL, {}, "unavailable", None, "bootstrap fetch failed")
        result = controls.run_controls(info, ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW)
        self.assertEqual(result["asserted"], 0)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["control"], "bootstrap")
        self.assertEqual(result["failed"][0]["evidence"], BOOTSTRAP_URL)


class RateLimitTests(CacheCase):
    def test_a_429_seed_is_cached_with_the_registry_retry_after(self):
        def route(url, headers):
            return status_response(429, {"retry-after": "3600"})

        fake = FakeFetch(route)
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW)
        # A refusal is not a control failure: the never-free rule still holds,
        # and this TLD's verdict becomes error in check_name.
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["rate_limited"]["com"]["retry_after"], 3600)
        self.assertEqual(result["tlds"]["com"]["status"], "rate-limited")
        self.assertEqual(len(fake.calls), 1)  # no negative probe behind a 429

    def test_a_repeat_run_inside_the_retry_window_does_not_poll(self):
        def route(url, headers):
            return status_response(429, {"retry-after": "3600"})

        controls.run_controls(boot(), ("com",), fetch=FakeFetch(route), controls=SEEDS,
                              cache_path=self.cache, now=NOW)
        fake = FakeFetch(lambda url, headers: self.fail("polled inside the ban window: " + url))
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW + 3599)
        self.assertEqual(result["asserted"], 0)
        self.assertEqual(result["tlds"]["com"]["status"], "rate-limited")
        self.assertEqual(result["tlds"]["com"]["retry_after"], 3600)
        self.assertIn("rate-limited", result["tlds"]["com"]["status"])

    def test_the_ban_lifts_and_the_tld_is_re_asserted(self):
        def busy(url, headers):
            return status_response(429, {"retry-after": "60"})

        controls.run_controls(boot(), ("com",), fetch=FakeFetch(busy), controls=SEEDS,
                              cache_path=self.cache, now=NOW)
        fake = FakeFetch(seed_route)
        result = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                       cache_path=self.cache, now=NOW + 61)
        self.assertEqual(result["asserted"], 1)
        self.assertEqual(result["tlds"]["com"]["status"], "ok")

    def test_a_429_without_retry_after_uses_the_default_backoff(self):
        result = controls.run_controls(
            boot(), ("com",),
            fetch=FakeFetch(lambda url, headers: status_response(429)),
            controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual(result["tlds"]["com"]["retry_after"],
                         controls.RATE_LIMIT_DEFAULT_SECONDS)


class SweepTests(CacheCase):
    def test_sweep_asserts_every_seed_and_warms_the_cache(self):
        fake = FakeFetch(seed_route)
        result = controls.sweep(boot(), fetch=fake, controls=SEEDS,
                               cache_path=self.cache, now=NOW)
        self.assertEqual(result["checked"], 3)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["rate_limited"], [])
        # One seed plus one negative probe per TLD.
        self.assertEqual(len(fake.calls), 6)

        empty = FakeFetch(lambda url, headers: self.fail("warm cache still probed: " + url))
        run = controls.run_controls(boot(), ("com",), fetch=empty, controls=SEEDS,
                                    cache_path=self.cache, now=NOW + 60)
        self.assertEqual(run["from_cache"], 1)
        self.assertEqual(run["sweep"]["state"], "fresh")
        self.assertLessEqual(run["sweep"]["age_hours"], 0.02)

    def test_a_stale_sweep_reads_stale_but_still_satisfies_nothing_past_the_ttl(self):
        controls.sweep(boot(), fetch=FakeFetch(seed_route), controls=SEEDS,
                       cache_path=self.cache, now=NOW)
        fake = FakeFetch(seed_route)
        run = controls.run_controls(boot(), ("com",), fetch=fake, controls=SEEDS,
                                    cache_path=self.cache,
                                    now=NOW + controls.CONTROL_TTL_SECONDS + 60)
        self.assertEqual(run["sweep"]["state"], "stale")
        self.assertEqual(run["asserted"], 1)

    def test_missing_sweep_reads_missing(self):
        run = controls.run_controls(boot(), ("com",), fetch=FakeFetch(seed_route),
                                    controls=SEEDS, cache_path=self.cache, now=NOW)
        self.assertEqual(run["sweep"]["state"], "missing")
        self.assertIsNone(run["sweep"]["age_hours"])

    def test_sweep_records_rate_limits_without_treating_them_as_failures(self):
        def route(url, headers):
            if "/domain/web.dev" in url:
                return status_response(429, {"retry-after": "1200"})
            return seed_route(url, headers)

        result = controls.sweep(boot(), fetch=FakeFetch(route), controls=SEEDS,
                                cache_path=self.cache, now=NOW)
        self.assertEqual(result["failed"], [])
        self.assertEqual([entry["tld"] for entry in result["rate_limited"]], ["dev"])
        blob = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(blob["sweep"]["rate_limited_tlds"], ["dev"])
        self.assertEqual(blob["tlds"]["dev"]["status"], "rate-limited")

    def test_sweep_without_a_bootstrap_fails_loudly(self):
        info = Bootstrap(BOOTSTRAP_URL, {}, "unavailable", None, "bootstrap fetch failed")
        result = controls.sweep(info, fetch=FakeFetch(seed_route), controls=SEEDS,
                                cache_path=self.cache, now=NOW)
        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["failed"][0]["control"], "bootstrap")


class RepoControlsFileTests(unittest.TestCase):
    def test_repo_controls_file_is_well_formed(self):
        loaded = controls.load_controls()
        self.assertGreaterEqual(len(loaded), 30)
        for tld, seed in loaded.items():
            self.assertTrue(seed.lower().endswith("." + tld), f"{tld}: {seed}")
            self.assertRegex(tld, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


if __name__ == "__main__":
    unittest.main()
