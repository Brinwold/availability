import contextlib
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from availability import __main__ as cli
from availability import controls, net
from support import (BOOTSTRAP_URL, FakeFetch, bootstrap_payload, domain_body,
                     json_response, status_response, write_cache)

REPO = Path(__file__).resolve().parents[1]
CHECKED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
RDAP = "https://rdap.verisign.com/com/v1/"
TAKEN = RDAP + "domain/brinwold.com"


def route_ok(url, headers):
    if url == BOOTSTRAP_URL:
        return json_response(bootstrap_payload({"com": [RDAP]}))
    if url == RDAP + "domain/google.com":
        return json_response(domain_body("google.com"))
    if url == TAKEN:
        return json_response(domain_body("brinwold.com", "2026-12-07T00:00:00Z",
                                         "2027-12-07T00:00:00Z"))
    if "/domain/" in url:
        return status_response(404)
    if "api.github.com" in url:
        return json_response({"login": "brinwold", "type": "Organization"})
    if "npmjs" in url or "pypi.org" in url:
        return status_response(404)
    return status_response(500)


class CliCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        controls_file = Path(self.home.name) / "controls.json"
        controls_file.write_text(json.dumps({"com": "google.com"}), encoding="utf-8")
        patches = [
            mock.patch.dict(os.environ, {"HOME": self.home.name,
                                         "AVAIL_RDAP_BOOTSTRAP": BOOTSTRAP_URL}),
            mock.patch.object(controls, "CONTROLS_PATH", controls_file),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, argv, route=route_ok):
        fake = FakeFetch(route)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(net, "fetch", fake):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), fake


class ContractTests(CliCase):
    def test_full_run_contract(self):
        code, stdout, stderr, _ = self.run_cli(["brinwold", "--tlds", "com"])
        self.assertEqual(code, 0)
        document = json.loads(stdout)  # stdout is exactly one JSON object
        self.assertEqual(document["name"], "brinwold")
        self.assertRegex(document["checked_at"], CHECKED_AT)
        self.assertEqual(set(document["sources"]), {"domain", "github", "npm", "pypi"})
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")
        self.assertEqual(document["sources"]["domain"]["com"]["evidence"], TAKEN)
        self.assertEqual(document["sources"]["domain"]["com"]["events"]["registration"],
                         "2026-12-07")
        self.assertEqual(document["sources"]["github"]["status"], "taken")
        self.assertEqual(document["sources"]["github"]["type"], "Organization")
        self.assertEqual(document["sources"]["npm"]["status"], "free")
        self.assertEqual(document["sources"]["pypi"]["status"], "free")
        self.assertEqual(document["controls_failed"], [])
        self.assertEqual(document["tool"]["version"], "1.0.0")
        self.assertIn("state", document["tool"]["iana_bootstrap"])
        self.assertIn("age_hours", document["tool"]["iana_bootstrap"])
        for source in ("github", "npm", "pypi"):
            verdict = document["sources"][source]
            self.assertRegex(verdict["checked_at"], CHECKED_AT)
            self.assertTrue(verdict["evidence"].startswith("https://"))
        self.assertEqual(set(document["sources"]["domain"]["com"]),
                         {"status", "evidence", "checked_at", "events"})
        # Warnings belong on stderr only, and a clean run has none.
        self.assertEqual(stderr, "")

    def test_compact_is_one_parseable_line(self):
        code, stdout, _, _ = self.run_cli(["brinwold", "--compact"])
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout.strip().splitlines()), 1)
        self.assertEqual(json.loads(stdout)["name"], "brinwold")

    def test_checked_at_is_the_run_window_not_a_constant(self):
        _, first, _, _ = self.run_cli(["brinwold"])
        _, second, _, _ = self.run_cli(["brinwold"])
        self.assertEqual(json.loads(first)["checked_at"][:13],
                         json.loads(second)["checked_at"][:13])

    def test_one_tld_by_default(self):
        code, stdout, _, fake = self.run_cli(["brinwold"])
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(stdout)["sources"]["domain"]), ["com"])


class UnsupportedTldTests(CliCase):
    def test_absent_tld_is_unverified_exit_zero(self):
        def route(url, headers):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload({"com": [RDAP]}))
            if url == RDAP + "domain/google.com":
                return json_response(domain_body("google.com"))
            return status_response(404)

        code, stdout, _, _ = self.run_cli(["brinwold", "--tlds", "io"], route=route)
        self.assertEqual(code, 0)
        outcome = json.loads(stdout)["sources"]["domain"]["io"]
        self.assertEqual(outcome["status"], "unverified")
        self.assertEqual(outcome["evidence"], BOOTSTRAP_URL)


class ControlFailureTests(CliCase):
    def test_failed_seed_exits_2_and_forces_error(self):
        def route(url, headers):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload({"com": [RDAP]}))
            if url == RDAP + "domain/google.com":
                return status_response(404)  # the seed no longer resolves
            if url == TAKEN:
                return json_response(domain_body("brinwold.com"))
            return status_response(404)

        code, stdout, stderr, _ = self.run_cli(["brinwold"], route=route)
        self.assertEqual(code, 2)
        document = json.loads(stdout)
        self.assertEqual(len(document["controls_failed"]), 1)
        self.assertEqual(document["controls_failed"][0]["tld"], "com")
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "error")
        self.assertEqual(document["sources"]["domain"]["com"]["evidence"],
                         RDAP + "domain/google.com")
        self.assertIn("control failed", stderr)
        self.assertTrue(stdout.startswith("{"))

    def test_bootstrap_unavailable_exits_2_and_never_says_free(self):
        def route(url, headers):
            raise net.TransportError("no network")

        code, stdout, stderr, _ = self.run_cli(["brinwold"], route=route)
        self.assertEqual(code, 2)
        document = json.loads(stdout)
        outcome = document["sources"]["domain"]["com"]
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(outcome["evidence"], BOOTSTRAP_URL)
        self.assertNotEqual(outcome["status"], "free")
        self.assertEqual(document["tool"]["iana_bootstrap"]["state"], "unavailable")
        self.assertIsNone(document["tool"]["iana_bootstrap"]["age_hours"])
        self.assertIn("unavailable", stderr)


class StaleCacheTests(CliCase):
    def test_stale_cache_is_served_with_state_stale_and_exit_0(self):
        cache = Path(self.home.name) / ".cache" / "availability" / "iana.json"
        write_cache(cache, bootstrap_payload({"com": [RDAP]}),
                    fetched_at=time.time() - 30 * 3600)
        calls = []

        def route(url, headers):
            calls.append((url, headers))
            if url == BOOTSTRAP_URL:
                raise net.TransportError("no network")
            if url == RDAP + "domain/google.com" or url == TAKEN:
                return json_response(domain_body("seed"))
            if "/domain/" in url:
                return status_response(404)
            return status_response(404)

        code, stdout, stderr, _ = self.run_cli(["brinwold"], route=route)
        self.assertEqual(code, 0)
        document = json.loads(stdout)
        self.assertEqual(document["tool"]["iana_bootstrap"]["state"], "stale")
        self.assertGreater(document["tool"]["iana_bootstrap"]["age_hours"], 24)
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")
        self.assertIn("If-None-Match", calls[0][1])
        self.assertIn("stale", stderr)


class UsageErrorTests(CliCase):
    def test_invalid_name_exits_1_with_no_json(self):
        code, stdout, stderr, _ = self.run_cli(["bad_name!"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("invalid name", stderr)

    def test_dotted_name_is_rejected_with_a_hint(self):
        code, stdout, stderr, _ = self.run_cli(["brinwold.com"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("--tlds", stderr)

    def test_empty_tld_list_exits_1(self):
        code, stdout, stderr, _ = self.run_cli(["brinwold", "--tlds", ""])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")

    def test_invalid_tld_exits_1(self):
        code, stdout, _, _ = self.run_cli(["brinwold", "--tlds", "c0m!"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")

    def test_unknown_flag_is_exit_1_not_argparse_2(self):
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stderr(io.StringIO()):
                cli.main(["brinwold", "--bogus"])
        self.assertEqual(caught.exception.code, 1)


class SubprocessTests(unittest.TestCase):
    """The real command, the way QA runs it."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)

    def base_env(self):
        env = dict(os.environ)
        env["HOME"] = self.home.name
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
        env.pop("GITHUB_TOKEN", None)
        return env

    def run_command(self, *argv, env=None):
        return subprocess.run(
            [sys.executable, "-m", "availability", *argv],
            cwd=str(REPO), env=env or self.base_env(),
            capture_output=True, text=True, timeout=120,
        )

    def test_failing_bootstrap_server_gives_error_verdicts_and_exit_2(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(500)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        bootstrap_url = f"http://127.0.0.1:{server.server_port}/dns.json"

        env = self.base_env()
        env["AVAIL_RDAP_BOOTSTRAP"] = bootstrap_url
        result = self.run_command("brinwold", "--tlds", "com", env=env)

        self.assertEqual(result.returncode, 2, result.stderr)
        document = json.loads(result.stdout)
        outcome = document["sources"]["domain"]["com"]
        self.assertEqual(outcome["status"], "error")
        self.assertEqual(outcome["evidence"], bootstrap_url)
        self.assertNotEqual(outcome["status"], "free")
        self.assertTrue(document["controls_failed"])
        self.assertIn("bootstrap", result.stderr)

    def test_usage_error_exit_code_and_empty_stdout(self):
        result = self.run_command("bad name!")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("invalid name", result.stderr)


if __name__ == "__main__":
    unittest.main()
