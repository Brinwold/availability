"""The results cache: one policy, two stores. No network, no sleeping."""

import json
import tempfile
import unittest
from pathlib import Path

from availability import results


def doc(status="taken", domain_status=None, checked_at="2026-12-09T15:00:00Z"):
    return {
        "name": "brinwold",
        "checked_at": checked_at,
        "sources": {
            "domain": {"com": {"status": domain_status or status,
                               "evidence": "https://rdap.verisign.com/com/v1/domain/brinwold.com",
                               "checked_at": checked_at}},
            "github": {"status": status, "evidence": "https://api.github.com/users/brinwold",
                       "checked_at": checked_at},
            "npm": {"status": status, "evidence": "https://registry.npmjs.org/brinwold",
                    "checked_at": checked_at},
            "pypi": {"status": status, "evidence": "https://pypi.org/pypi/brinwold/json",
                     "checked_at": checked_at},
        },
        "controls_failed": [],
        "tool": {"version": "1.2.0"},
    }


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class PolicyTests(unittest.TestCase):
    def test_every_honest_verdict_is_cacheable(self):
        for status in ("free", "taken", "unverified"):
            self.assertTrue(results.cacheable(doc(status)), status)

    def test_an_error_anywhere_makes_the_document_uncacheable(self):
        for location in ("github", "npm", "pypi"):
            document = doc()
            document["sources"][location]["status"] = "error"
            self.assertFalse(results.cacheable(document), location)
        document = doc(domain_status="error")
        self.assertFalse(results.cacheable(document))

    def test_a_document_with_no_domain_verdict_is_not_cacheable(self):
        document = doc()
        document["sources"]["domain"] = {}
        self.assertFalse(results.cacheable(document))
        self.assertFalse(results.cacheable({}))
        self.assertFalse(results.cacheable(None))

    def test_the_key_is_the_question_not_the_spelling(self):
        self.assertEqual(results.cache_key("brinwold", ("com", "dev")),
                         results.cache_key("brinwold", ("dev", "com", "com")))


class MemoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.cache = results.ResultCache(results.MemoryStore(), ttl=600, clock=self.clock)

    def test_a_hit_keeps_the_original_timestamp_and_says_so(self):
        original = doc(checked_at="2026-12-09T15:00:00Z")
        self.assertTrue(self.cache.put("brinwold", ("com",), original))
        cached = self.cache.get("brinwold", ("com",))
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["checked_at"], "2026-12-09T15:00:00Z")
        self.assertEqual(cached["sources"], original["sources"])
        self.assertEqual(cached["cache"]["ttl_seconds"], 600)
        self.assertEqual(cached["cache"]["age_seconds"], 0.0)

    def test_a_fresh_document_carries_no_marker(self):
        self.cache.put("brinwold", ("com",), doc())
        self.assertIsNone(self.cache.get("brinwold", ("dev",)))
        self.assertNotIn("cached", doc())

    def test_it_expires(self):
        self.cache.put("brinwold", ("com",), doc())
        self.clock.now += 599
        self.assertIsNotNone(self.cache.get("brinwold", ("com",)))
        self.clock.now += 2
        self.assertIsNone(self.cache.get("brinwold", ("com",)))

    def test_an_error_document_is_refused_by_put(self):
        self.assertFalse(self.cache.put("brinwold", ("com",), doc(status="error")))
        self.assertIsNone(self.cache.get("brinwold", ("com",)))
        self.assertEqual(len(self.cache.store), 0)

    def test_a_hand_edited_error_is_not_served(self):
        # Even if something else put an error document in the store, the policy
        # runs again on the way out and drops it.
        self.cache.store.put(results.cache_key("brinwold", ("com",)), {
            "stored_at": self.clock.now, "expires_at": self.clock.now + 600,
            "document": doc(status="error"),
        })
        self.assertIsNone(self.cache.get("brinwold", ("com",)))

    def test_a_hit_is_a_copy(self):
        self.cache.put("brinwold", ("com",), doc())
        first = self.cache.get("brinwold", ("com",))
        first["sources"]["domain"]["com"]["status"] = "tampered"
        second = self.cache.get("brinwold", ("com",))
        self.assertEqual(second["sources"]["domain"]["com"]["status"], "taken")

    def test_putting_does_not_alias_the_callers_document(self):
        document = doc()
        self.cache.put("brinwold", ("com",), document)
        document["sources"]["github"]["status"] = "error"
        cached = self.cache.get("brinwold", ("com",))
        self.assertEqual(cached["sources"]["github"]["status"], "taken")

    def test_idle_entries_are_pruned_on_a_write(self):
        for i in range(results.PRUNE_EVERY - 1):
            self.cache.put(f"name{i}", ("com",), doc())
        self.clock.now += 601
        self.cache.put("last", ("com",), doc())  # write #PRUNE_EVERY triggers the sweep
        self.assertEqual(len(self.cache.store), 1)

    def test_a_different_tld_set_is_a_different_entry(self):
        self.cache.put("brinwold", ("com", "dev"), doc())
        self.assertIsNone(self.cache.get("brinwold", ("com",)))
        self.assertIsNotNone(self.cache.get("brinwold", ("dev", "com")))


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = Clock()
        self.cache = results.ResultCache(
            results.FileStore(Path(self.dir.name) / "results"), ttl=600, clock=self.clock)

    def test_round_trip_through_disk(self):
        self.cache.put("brinwold", ("com",), doc(checked_at="2026-12-09T15:00:00Z"))
        files = list((Path(self.dir.name) / "results").glob("*.json"))
        self.assertEqual(len(files), 1)
        # A second cache object (the next CLI process) reads the same answer.
        other = results.ResultCache(results.FileStore(Path(self.dir.name) / "results"),
                                    ttl=600, clock=self.clock)
        cached = other.get("brinwold", ("com",))
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["checked_at"], "2026-12-09T15:00:00Z")

    def test_no_tmp_file_is_left_behind(self):
        self.cache.put("brinwold", ("com",), doc())
        self.assertEqual(list((Path(self.dir.name) / "results").glob("*.tmp")), [])

    def test_a_corrupt_file_is_a_miss_not_a_crash(self):
        self.cache.put("brinwold", ("com",), doc())
        for path in (Path(self.dir.name) / "results").glob("*.json"):
            path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.cache.get("brinwold", ("com",)))
        self.cache.put("brinwold", ("com",), doc())  # and it heals
        self.assertIsNotNone(self.cache.get("brinwold", ("com",)))

    def test_an_unwritable_directory_is_not_fatal(self):
        cache = results.ResultCache(results.FileStore(Path(self.dir.name) / "nope" / "deeper"),
                                    ttl=600, clock=self.clock)
        # A file where the directory should be: mkdir fails, the check still runs.
        (Path(self.dir.name) / "nope").write_text("", encoding="utf-8")
        self.assertTrue(cache.put("brinwold", ("com",), doc()))
        self.assertIsNone(cache.get("brinwold", ("com",)))

    def test_expired_files_are_pruned(self):
        self.cache.put("brinwold", ("com",), doc())
        self.clock.now += 601
        self.cache.store.prune(self.clock.now)
        self.assertEqual(list((Path(self.dir.name) / "results").glob("*.json")), [])

    def test_the_fixture_shape_is_what_the_engine_emits(self):
        """Guard against the policy silently accepting a document the engine
        would never produce: the real shape has these keys."""
        document = doc()
        self.assertEqual(set(document), {"name", "checked_at", "sources",
                                         "controls_failed", "tool"})
        self.assertEqual(set(document["sources"]), {"domain", "github", "npm", "pypi"})


if __name__ == "__main__":
    unittest.main()
