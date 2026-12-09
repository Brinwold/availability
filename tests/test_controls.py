import unittest

from availability import controls
from availability.bootstrap import Bootstrap
from support import BOOTSTRAP_URL, FakeFetch, domain_body, json_response, status_response

BASE = {"com": ["https://rdap.verisign.com/com/v1/"],
        "dev": ["https://pubapi.registry.google/rdap/"]}
SEEDS = {"com": "google.com", "dev": "web.dev"}


def boot(mapping=None):
    return Bootstrap(BOOTSTRAP_URL, BASE if mapping is None else mapping, "refreshed", 0.0)


class ControlSuiteTests(unittest.TestCase):
    def test_all_seeds_taken_and_negative_404_passes(self):
        def route(url, headers):
            if "/domain/google.com" in url or "/domain/web.dev" in url:
                return json_response(domain_body("seed"))
            return status_response(404)

        result = controls.run_controls(boot(), fetch=FakeFetch(route), controls=SEEDS,
                                       negative_tld="com")
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["failed_tlds"], {})
        self.assertEqual(result["checked"], 3)  # two seeds plus one negative probe

    def test_a_seed_that_is_not_taken_fails_its_tld(self):
        def route(url, headers):
            if "/domain/web.dev" in url:
                return status_response(404)
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return status_response(404)

        fake = FakeFetch(route)
        result = controls.run_controls(boot(), fetch=fake, controls=SEEDS, negative_tld="com")
        self.assertEqual(len(result["failed"]), 1)
        failure = result["failed"][0]
        self.assertEqual(failure["tld"], "dev")
        self.assertEqual(failure["control"], "web.dev")
        self.assertEqual(failure["status"], "free")
        # The requested TLD's verdicts get forced to error using this URL.
        self.assertEqual(result["failed_tlds"]["dev"],
                         "https://pubapi.registry.google/rdap/domain/web.dev")

    def test_a_seed_that_answers_error_fails_too(self):
        def route(url, headers):
            if "/domain/web.dev" in url:
                return status_response(500)
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return status_response(404)  # the negative probe still behaves

        result = controls.run_controls(boot(), fetch=FakeFetch(route), controls=SEEDS,
                                       negative_tld="com")
        self.assertEqual([f["tld"] for f in result["failed"]], ["dev"])
        self.assertEqual(result["failed"][0]["status"], "error")

    def test_negative_control_that_is_not_404_fails(self):
        def route(url, headers):
            if url.endswith("google.com") or url.endswith("web.dev"):
                return json_response(domain_body("seed"))
            return json_response(domain_body("squatted"))  # a registry that answers everything

        result = controls.run_controls(boot(), fetch=FakeFetch(route), controls=SEEDS,
                                       negative_tld="com")
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("negative", result["failed"][0]["reason"])
        self.assertEqual(result["failed"][0]["tld"], "com")
        self.assertIn("com", result["failed_tlds"])

    def test_unavailable_bootstrap_fails_the_suite_without_any_request(self):
        fake = FakeFetch(lambda url, headers: self.fail("no bootstrap, no probes"))
        info = Bootstrap(BOOTSTRAP_URL, {}, "unavailable", None, "bootstrap fetch failed")
        result = controls.run_controls(info, fetch=fake, controls=SEEDS)
        self.assertEqual(result["checked"], 0)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["control"], "bootstrap")
        self.assertEqual(result["failed"][0]["evidence"], BOOTSTRAP_URL)

    def test_seed_label_is_split_from_its_tld(self):
        seen = []

        def route(url, headers):
            seen.append(url)
            if "/domain/google.com" in url:
                return json_response(domain_body("seed"))
            return status_response(404)

        controls.run_controls(boot({"com": BASE["com"]}), fetch=FakeFetch(route),
                              controls={"com": "google.com"}, negative_tld="com")
        self.assertIn("https://rdap.verisign.com/com/v1/domain/google.com", seen)

    def test_repo_controls_file_is_well_formed(self):
        loaded = controls.load_controls()
        self.assertGreaterEqual(len(loaded), 30)
        for tld, seed in loaded.items():
            self.assertTrue(seed.lower().endswith("." + tld), f"{tld}: {seed}")
            self.assertRegex(tld, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


if __name__ == "__main__":
    unittest.main()
