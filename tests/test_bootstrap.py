import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from availability import bootstrap, net
from support import BOOTSTRAP_URL, bootstrap_payload, json_response, status_response, write_cache

MAP = {"com": ["https://rdap.verisign.com/com/v1/"],
       "dev": ["https://pubapi.registry.google/rdap/"]}


class ParseShapeTests(unittest.TestCase):
    def test_live_shape_tld_list_first_parses(self):
        parsed = bootstrap.parse_bootstrap(bootstrap_payload(MAP, tld_first=True))
        self.assertEqual(parsed["com"], ["https://rdap.verisign.com/com/v1/"])
        self.assertIn("dev", parsed)

    def test_rfc_shape_url_list_first_parses_too(self):
        parsed = bootstrap.parse_bootstrap(bootstrap_payload(MAP, tld_first=False))
        self.assertEqual(set(parsed), {"com", "dev"})

    def test_entry_shape_is_detected_by_content_not_position(self):
        # The live file puts TLDs first; an index-blind parser maps zero TLDs.
        payload = {"services": [[["com"], ["https://one.example/"]],
                                [["https://two.example/"], ["org"]]]}
        parsed = bootstrap.parse_bootstrap(payload)
        self.assertEqual(parsed, {"com": ["https://one.example/"],
                                  "org": ["https://two.example/"]})

    def test_tlds_are_lowercased_and_unprefixed(self):
        parsed = bootstrap.parse_bootstrap(
            bootstrap_payload({".COM": ["https://x.example/"]}))
        self.assertIn("com", parsed)

    def test_garbage_payload_raises(self):
        for payload in ({}, {"services": []}, {"services": "nope"}, [], None,
                        {"services": [[["a"], ["b"]]]}):
            with self.assertRaises(ValueError):
                bootstrap.parse_bootstrap(payload)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "iana.json"
        self.addCleanup(self.tmp.cleanup)

    def load(self, fetch):
        with mock.patch.object(net, "fetch", fetch):
            return bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)

    def test_first_fetch_is_refreshed_and_written(self):
        fake = mock.Mock(return_value=json_response(bootstrap_payload(MAP)))
        info = self.load(fake)
        self.assertEqual(info.state, "refreshed")
        self.assertEqual(info.tlds["com"], MAP["com"])
        self.assertTrue(self.path.exists())
        cached = self.path.read_text()
        self.assertIn("rdap.verisign.com", cached)
        self.assertIn("etag", cached)

    def test_fresh_cache_makes_no_request(self):
        write_cache(self.path, bootstrap_payload(MAP))

        def boom(url, headers=None):
            raise AssertionError(f"network used despite a fresh cache: {url}")

        with mock.patch.object(net, "fetch", boom):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(info.state, "cached")
        self.assertLess(info.age_hours, 1.0)
        self.assertIn("com", info.tlds)

    def test_stale_cache_sends_if_none_match_and_304_keeps_body(self):
        write_cache(self.path, bootstrap_payload(MAP), fetched_at=time.time() - 30 * 3600)
        seen = {}

        def fetch(url, headers=None):
            seen.update(headers or {})
            return status_response(304)

        with mock.patch.object(net, "fetch", fetch):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(seen.get("If-None-Match"), 'W/"fixture"')
        self.assertEqual(info.state, "cached")
        self.assertEqual(info.age_hours, 0.0)
        self.assertIn("com", info.tlds)
        # the timestamp was refreshed, the body survived
        self.assertLess(time.time() - __import__("json").loads(self.path.read_text())["fetched_at"], 5)

    def test_stale_cache_served_when_fetch_fails(self):
        write_cache(self.path, bootstrap_payload(MAP), fetched_at=time.time() - 30 * 3600)

        def fail(url, headers=None):
            raise net.TransportError("connection refused")

        with mock.patch.object(net, "fetch", fail):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(info.state, "stale")
        self.assertIn("com", info.tlds)
        self.assertTrue(info.age_hours > 24)

    def test_5xx_with_cache_is_stale_not_unavailable(self):
        write_cache(self.path, bootstrap_payload(MAP), fetched_at=time.time() - 30 * 3600)

        with mock.patch.object(net, "fetch", lambda url, headers=None: status_response(500)):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(info.state, "stale")
        self.assertIn("com", info.tlds)

    def test_no_cache_and_no_network_is_unavailable(self):
        with mock.patch.object(net, "fetch",
                               lambda url, headers=None: (_ for _ in ()).throw(
                                   net.TransportError("connection refused"))):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(info.state, "unavailable")
        self.assertEqual(info.tlds, {})
        self.assertIsNone(info.age_hours)
        self.assertEqual(info.url, BOOTSTRAP_URL)

    def test_cache_for_another_url_is_ignored(self):
        write_cache(self.path, bootstrap_payload(MAP), url="https://other.example/dns.json")
        fake = mock.Mock(return_value=json_response(bootstrap_payload({"org": ["https://x.example/"]})))
        with mock.patch.object(net, "fetch", fake):
            info = bootstrap.load(url=BOOTSTRAP_URL, cache_path=self.path)
        self.assertEqual(info.state, "refreshed")
        self.assertEqual(set(info.tlds), {"org"})
        fake.assert_called_once()

    def test_bootstrap_url_env_override(self):
        with mock.patch.dict("os.environ", {"AVAIL_RDAP_BOOTSTRAP": "http://127.0.0.1:9/dns.json"}):
            self.assertEqual(bootstrap.default_url(), "http://127.0.0.1:9/dns.json")
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(bootstrap.default_url(), bootstrap.DEFAULT_URL)


if __name__ == "__main__":
    unittest.main()
