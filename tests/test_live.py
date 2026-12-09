"""Live registry checks. Off by default; run with RUN_LIVE=1.

These are the canonical regression cases from the spec: names that are
registered with no (or insufficient) DNS, which is the failure a DNS-based
checker ships as "free".
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from availability import bootstrap

RUN_LIVE = os.environ.get("RUN_LIVE") == "1"
REPO = Path(__file__).resolve().parents[1]
CHECKED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


@unittest.skipUnless(RUN_LIVE, "set RUN_LIVE=1 to hit the real registries")
class LiveCliTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = dict(os.environ)
        self.env["HOME"] = self.home.name
        self.env.pop("AVAIL_RDAP_BOOTSTRAP", None)

    def run_cli(self, *argv):
        return subprocess.run(
            [sys.executable, "-m", "availability", *argv],
            cwd=str(REPO), env=self.env, capture_output=True, text=True, timeout=180,
        )

    def document(self, *argv):
        result = self.run_cli(*argv)
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["controls_failed"], [], result.stderr)
        return document

    def test_the_two_sprint_traps_are_taken(self):
        for name in ("brinwald", "cinderlab"):
            document = self.document(name, "--compact")
            verdict = document["sources"]["domain"]["com"]
            self.assertEqual(verdict["status"], "taken", name)
            self.assertEqual(verdict["evidence"],
                             f"https://rdap.verisign.com/com/v1/domain/{name}.com")
            self.assertRegex(verdict["checked_at"], CHECKED_AT)

    def test_our_own_name_is_taken_and_packages_are_free(self):
        document = self.document("brinwold", "--compact")
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")
        self.assertEqual(document["sources"]["github"]["status"], "taken")
        self.assertEqual(document["sources"]["github"]["type"], "Organization")
        self.assertEqual(document["sources"]["npm"]["status"], "free")
        self.assertEqual(document["sources"]["pypi"]["status"], "free")

    def test_random_gibberish_is_free(self):
        document = self.document("zzqqxx9k3m2p1", "--tlds", "com,dev", "--compact")
        for tld in ("com", "dev"):
            self.assertEqual(document["sources"]["domain"][tld]["status"], "free")

    def test_no_rdap_tld_is_unverified_never_free(self):
        document = self.document("github", "--tlds", "io,co,me", "--compact")
        for tld in ("io", "co", "me"):
            verdict = document["sources"]["domain"][tld]
            self.assertEqual(verdict["status"], "unverified")
            self.assertEqual(verdict["evidence"], "https://data.iana.org/rdap/dns.json")

    def test_bootstrap_shape_is_tld_first_and_has_no_rdap_for_io(self):
        info = bootstrap.load(cache_path=Path(self.home.name) / "cache" / "iana.json")
        self.assertIn(info.state, ("cached", "refreshed"))
        self.assertGreater(len(info.tlds), 1000)
        self.assertIn("com", info.tlds)
        self.assertNotIn("io", info.tlds)
        self.assertTrue(all(url.startswith("http") for urls in info.tlds.values() for url in urls))


if __name__ == "__main__":
    unittest.main()
