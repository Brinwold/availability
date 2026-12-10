"""End-to-end user journeys for the CLI — black box, subprocess only.

The unit suite (``tests/test_cli.py``, ``tests/test_live.py``) already pins the
per-combination behaviour. This file covers what a user actually does with the
tool and what they can reasonably expect from it: one command answering all
four registries, the daily control sweep warming a cache that a full 30-TLD
check then reads from, the same verdicts from the documented library entry
point, exit codes a script can branch on, and the promise that survives every
failure mode — **a check that did not succeed is never reported as free**.

No internals are imported except the public ``availability.check_name`` entry
point described in the README. Network tests are gated on ``RUN_LIVE=1``:

    RUN_LIVE=1 python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUN_LIVE = os.environ.get("RUN_LIVE") == "1"
REPO = Path(__file__).resolve().parents[1]
CHECKED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
VERDICTS = {"free", "taken", "unverified", "error"}
BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"


def gibberish(length=12):
    """A label nobody has registered (same generator the code uses)."""
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def veredicts(document):
    """Every verdict in the document, flattened, as ``(where, status)``."""
    found = []
    for tld, verdict in document["sources"]["domain"].items():
        found.append((f"domain.{tld}", verdict["status"]))
    for source in ("github", "npm", "pypi"):
        found.append((source, document["sources"][source]["status"]))
    return found


class CliCase(unittest.TestCase):
    """Runs the real command from a clean HOME, like a first-time user."""

    def setUp(self):
        self.repo = REPO
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = self.clean_cli_env()

    def clean_cli_env(self, home=None):
        env = dict(os.environ)
        env["HOME"] = home or self.home.name
        for junk in ("AVAIL_RDAP_BOOTSTRAP", "http_proxy", "https_proxy",
                     "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
            env.pop(junk, None)
        return env

    def run_cli(self, *argv, env=None, repo=None):
        return subprocess.run(
            [sys.executable, "-m", "availability", *argv],
            cwd=str(repo or self.repo), env=env or self.env,
            capture_output=True, text=True, timeout=240,
        )

    def document_result(self, *argv, **kwargs):
        result = self.run_cli(*argv, **kwargs)
        document = json.loads(result.stdout) if result.stdout.strip() else {}
        failures = document.get("controls_failed") or []
        limited = [f for f in failures if "429" in json.dumps(f)]
        if result.returncode == 2 and limited:
            # The registries throttled this runner. The tool is behaving
            # correctly (exit 2, error verdicts) but the journey could not be
            # run, so it is a skip — never a green.
            self.skipTest("registry rate-limited this runner ("
                          + ", ".join(str(f.get("tld") or f.get("control")) for f in limited)
                          + "); re-run after a cooldown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(document["controls_failed"], [], result.stderr)
        return result, document

    def document(self, *argv, **kwargs):
        return self.document_result(*argv, **kwargs)[1]

    def assert_contract(self, document):
        """The keys and shapes the README promises to every caller."""
        for key in ("name", "checked_at", "sources", "controls_failed", "tool"):
            self.assertIn(key, document)
        self.assertRegex(document["checked_at"], CHECKED_AT)
        self.assertEqual(set(document["sources"]), {"domain", "github", "npm", "pypi"})
        for where, status in veredicts(document):
            self.assertIn(status, VERDICTS, where)
        for source in ("github", "npm", "pypi"):
            verdict = document["sources"][source]
            self.assertRegex(verdict["checked_at"], CHECKED_AT, source)
            self.assertTrue(verdict["evidence"].startswith("https://"), source)
        self.assertIn(document["tool"]["iana_bootstrap"]["state"],
                      ("cached", "refreshed", "stale", "unavailable"))


class UsageJourneyTests(CliCase):
    """Mistakes a person makes at the prompt: the tool should not overreact."""

    def test_a_dotted_name_is_refused_with_a_hint_not_a_crash(self):
        result = self.run_cli("brinwold.com")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("pass the label alone", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_an_unknown_flag_is_exit_1_not_2(self):
        # 2 is reserved for "the instruments are untrustworthy"; a typo is not that.
        # argparse's prefix matching accepts `--tld`, so this uses a flag that
        # matches nothing.
        result = self.run_cli("brinwold", "--format=json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_version_answers_without_touching_the_network(self):
        result = self.run_cli("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.strip(), r"^availability \d+\.\d+\.\d+$")


class NoNetworkTests(CliCase):
    """Cold cache, dead network: the honest answer is 'error', never 'free'."""

    def test_first_run_offline_never_reports_free(self):
        env = self.clean_cli_env()
        dead = "http://127.0.0.1:1"
        env["https_proxy"] = env["HTTPS_PROXY"] = dead
        env["http_proxy"] = env["HTTP_PROXY"] = dead
        env["NO_PROXY"] = env["no_proxy"] = ""

        result = self.run_cli("brinwold", env=env)

        # A run that could not ask the registries is a control failure, exit 2.
        self.assertEqual(result.returncode, 2, result.stderr)
        document = json.loads(result.stdout)
        self.assertTrue(document["controls_failed"])
        self.assertEqual(document["controls_failed"][0]["control"], "bootstrap")
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "error")
        self.assertEqual(document["sources"]["domain"]["com"]["evidence"], BOOTSTRAP_URL)
        self.assertNotIn("free", dict(veredicts(document)).values())
        self.assertEqual(document["tool"]["iana_bootstrap"]["state"], "unavailable")
        self.assertIn("warning", result.stderr)


@unittest.skipUnless(RUN_LIVE, "set RUN_LIVE=1 to run the live journeys")
class LiveJourneyTests(CliCase):
    def test_one_command_answers_all_four_registries(self):
        document = self.document("brinwold", "--tlds", "com,dev", "--compact")
        self.assert_contract(document)
        self.assertEqual(set(document["sources"]["domain"]), {"com", "dev"})
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")
        self.assertEqual(document["sources"]["domain"]["com"]["evidence"],
                         "https://rdap.verisign.com/com/v1/domain/brinwold.com")
        self.assertEqual(document["sources"]["github"]["type"], "Organization")
        self.assertEqual(document["sources"]["github"]["status"], "taken")
        self.assertEqual(document["sources"]["npm"]["status"], "free")
        self.assertEqual(document["sources"]["pypi"]["status"], "free")

    def test_a_daily_sweep_then_a_full_check_uses_the_cache(self):
        # v1.1: the full 30-seed sweep is a scheduled command, not something a
        # normal run pays for. Warm the cache, then ask about every seeded TLD:
        # the controls must come from cache and the run must cost one probe per
        # name/TLD only.
        sweep = self.run_cli("--sweep", "--compact")
        if sweep.returncode == 2:
            self.skipTest("control sweep failed: " + sweep.stderr.strip())
        sweep_document = json.loads(sweep.stdout)["sweep"]
        if sweep_document["rate_limited"]:
            self.skipTest("registry rate-limited this runner ("
                          + ", ".join(str(entry.get("tld")) for entry in sweep_document["rate_limited"])
                          + "); re-run after a cooldown")

        controls = json.loads((REPO / "controls.json").read_text(encoding="utf-8"))
        tlds = list(controls)
        document = self.document("brinwold", "--tlds", ",".join(tlds), "--compact")

        self.assertEqual(document["controls_failed"], [])
        control_tool = document["tool"]["controls"]
        self.assertEqual(control_tool["asserted"], 0)
        self.assertEqual(control_tool["from_cache"], len(tlds))
        self.assertEqual(control_tool["sweep"]["state"], "fresh")
        for tld, entry in control_tool["tlds"].items():
            self.assertEqual(entry["source"], "cache", tld)
        for tld, seed in controls.items():
            verdict = document["sources"]["domain"][tld]
            self.assertEqual(verdict["status"], "taken", f"{tld}: {verdict}")
            self.assertIn(f"/domain/brinwold.{tld}", verdict["evidence"], tld)

    def test_a_tld_without_rdap_is_unverified_not_free(self):
        document = self.document("brinwold", "--tlds", "io,co,me", "--compact")
        for tld in ("io", "co", "me"):
            verdict = document["sources"]["domain"][tld]
            self.assertEqual(verdict["status"], "unverified", tld)
            self.assertEqual(verdict["evidence"], BOOTSTRAP_URL, tld)

    def test_library_entry_and_cli_agree(self):
        from availability import check_name  # the entry point the README documents

        cli = self.document("brinwold", "--tlds", "com,dev", "--compact")
        saved = os.environ.get("HOME")
        os.environ["HOME"] = self.home.name
        try:
            library = check_name("brinwold", tlds=("com", "dev"))
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved

        self.assert_contract(library)
        self.assertEqual(
            dict(veredicts(library)), dict(veredicts(cli)),
        )

    def test_second_run_uses_the_cached_bootstrap(self):
        first = self.document("brinwold", "--compact")
        second = self.document("brinwold", "--compact")
        self.assertEqual(second["tool"]["iana_bootstrap"]["state"], "cached")
        self.assertLess(second["tool"]["iana_bootstrap"]["age_hours"], 1.0)
        self.assertEqual(dict(veredicts(first)), dict(veredicts(second)))

    def test_compact_output_is_one_parseable_line(self):
        result, _ = self.document_result("brinwold", "--tlds", "io", "--compact")
        self.assertEqual(result.stdout.count("\n"), 1)
        json.loads(result.stdout)


@unittest.skipUnless(RUN_LIVE, "set RUN_LIVE=1 to run the live journeys")
class LyingRegistryTests(CliCase):
    """The control suite earning its keep: a bad seed taints the TLD it guards."""

    def test_a_seed_that_does_not_answer_200_forces_error_not_free(self):
        # A copy of the checkout with the .com seed pointed at an unregistered
        # label — i.e. exactly the "registry is lying" condition, no code edits.
        copy = Path(tempfile.mkdtemp(prefix="avail-")) / "checkout"
        self.addCleanup(shutil.rmtree, copy.parent, True)
        shutil.copytree(REPO, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))

        controls = json.loads((copy / "controls.json").read_text(encoding="utf-8"))
        controls["com"] = f"{gibberish()}.com"
        (copy / "controls.json").write_text(json.dumps(controls, indent=2), encoding="utf-8")

        result = self.run_cli("brinwold", "--tlds", "com", repo=copy)

        self.assertEqual(result.returncode, 2, result.stderr)
        document = json.loads(result.stdout)
        verdict = document["sources"]["domain"]["com"]
        self.assertEqual(verdict["status"], "error")
        self.assertIn(f"/domain/{controls['com']}", verdict["evidence"])
        self.assertTrue(document["controls_failed"])
        self.assertEqual(document["controls_failed"][0]["tld"], "com")
        domain_statuses = [s for where, s in veredicts(document) if where.startswith("domain.")]
        self.assertNotIn("free", domain_statuses)
        self.assertIn("control failed", result.stderr)


if __name__ == "__main__":
    unittest.main()
