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
from availability import controls, net, results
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
    #: Tests in this class are about one cache layer at a time. The results
    #: cache is disabled by default (TTL 0) so a repeat run still exercises the
    #: control/bootstrap caches underneath; ``CliResultsCacheTests`` turns it
    #: back on to pin the layer itself.
    RESULT_TTL = 0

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
        if self.RESULT_TTL is not None:
            patches.append(mock.patch.object(results, "TTL_SECONDS", self.RESULT_TTL))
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

    def set_controls(self, mapping):
        (Path(self.home.name) / "controls.json").write_text(
            json.dumps(mapping), encoding="utf-8")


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
        self.assertEqual(document["tool"]["version"], "1.2.0")
        self.assertIn("state", document["tool"]["iana_bootstrap"])
        self.assertIn("age_hours", document["tool"]["iana_bootstrap"])
        control_tool = document["tool"]["controls"]
        self.assertEqual(control_tool["mode"], "on-demand")
        self.assertEqual(control_tool["asserted"], 1)
        self.assertEqual(control_tool["from_cache"], 0)
        self.assertEqual(control_tool["tlds"]["com"]["status"], "ok")
        self.assertEqual(control_tool["tlds"]["com"]["source"], "live")
        self.assertRegex(control_tool["tlds"]["com"]["checked_at"], CHECKED_AT)
        self.assertIn("age_hours", control_tool["tlds"]["com"])
        self.assertEqual(control_tool["sweep"]["state"], "missing")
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


class CachedControlTests(CliCase):
    def test_repeat_runs_reuse_the_control_assertion(self):
        code, _, _, _ = self.run_cli(["brinwold"])
        self.assertEqual(code, 0)
        code, stdout, _, second = self.run_cli(["brinwold"])
        self.assertEqual(code, 0)
        document = json.loads(stdout)
        control_tool = document["tool"]["controls"]
        self.assertEqual(control_tool["asserted"], 0)
        self.assertEqual(control_tool["from_cache"], 1)
        self.assertEqual(control_tool["tlds"]["com"]["source"], "cache")
        # Only the name itself was asked about; the seed stayed cached.
        self.assertEqual([url for url in second.urls if "/domain/" in url], [TAKEN])

    def test_an_unrequested_tld_failure_does_not_fail_the_run(self):
        self.set_controls({"com": "google.com", "dev": "web.dev"})

        def route(url, headers):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload(
                    {"com": [RDAP], "dev": ["https://pubapi.registry.google/rdap/"]}))
            if url.endswith("/domain/web.dev"):
                return status_response(404)  # dev's seed is dead
            return route_ok(url, headers)

        code, stdout, stderr, fake = self.run_cli(["brinwold"], route=route)
        self.assertEqual(code, 0, stderr)
        document = json.loads(stdout)
        self.assertEqual(document["controls_failed"], [])
        self.assertNotIn("web.dev", " ".join(fake.urls))
        self.assertEqual(set(document["tool"]["controls"]["tlds"]), {"com"})


class RateLimitTests(CliCase):
    def test_a_rate_limited_tld_is_an_error_verdict_not_a_failure(self):
        self.set_controls({"au": "auda.au"})
        AU = "https://rdap.cctld.au/rdap/"

        def route(url, headers):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload({"com": [RDAP], "au": [AU]}))
            if url == AU + "domain/auda.au":
                return status_response(429, {"retry-after": "3600"})
            if "/domain/" in url:
                return status_response(404)
            return status_response(404)

        code, stdout, stderr, _ = self.run_cli(["brinwold", "--tlds", "com,au"], route=route)
        self.assertEqual(code, 0, stderr)
        document = json.loads(stdout)
        verdict = document["sources"]["domain"]["au"]
        self.assertEqual(verdict["status"], "error")
        self.assertIn("rate-limited (retry after 3600s)", verdict["note"])
        self.assertEqual(verdict["evidence"], AU + "domain/auda.au")
        self.assertEqual(document["controls_failed"], [])
        self.assertEqual(document["tool"]["controls"]["tlds"]["au"]["status"], "rate-limited")
        self.assertIn("rate-limited", stderr)

        # Inside the window: no polling at all, not even the name.
        def explode(url, headers):
            if "/domain/" in url:
                self.fail("polled a rate-limited registry: " + url)
            return route(url, headers)

        code, stdout, _, fake = self.run_cli(["brinwold", "--tlds", "au"], route=explode)
        self.assertEqual(code, 0)
        self.assertEqual([url for url in fake.urls if "/domain/" in url], [])
        self.assertEqual(json.loads(stdout)["sources"]["domain"]["au"]["status"], "error")


class SweepCommandTests(CliCase):
    def cache_path(self):
        return Path(self.home.name) / ".cache" / "availability" / "controls.json"

    def test_sweep_asserts_every_seed_and_warms_the_cache(self):
        self.set_controls({"com": "google.com"})
        code, stdout, stderr, fake = self.run_cli(["--sweep"])
        self.assertEqual(code, 0, stderr)
        document = json.loads(stdout)
        self.assertEqual(document["sweep"]["checked"], 1)
        self.assertEqual(document["sweep"]["failed"], [])
        self.assertEqual(document["sweep"]["tlds"], {"com": "ok"})
        self.assertEqual(len([url for url in fake.urls if "/domain/" in url]), 2)

        code, stdout, _, second = self.run_cli(["brinwold"])
        self.assertEqual(code, 0)
        document = json.loads(stdout)
        self.assertEqual(document["tool"]["controls"]["tlds"]["com"]["source"], "cache")
        self.assertEqual(document["tool"]["controls"]["sweep"]["state"], "fresh")
        self.assertEqual([url for url in second.urls if "/domain/" in url], [TAKEN])

    def test_a_stale_sweep_warns_but_does_not_fail(self):
        self.cache_path().parent.mkdir(parents=True, exist_ok=True)
        self.cache_path().write_text(json.dumps({
            "version": 1,
            "tlds": {},
            "sweep": {"checked_at": time.time() - 30 * 3600, "checked": 30,
                      "failed_tlds": [], "rate_limited_tlds": []},
        }), encoding="utf-8")

        code, stdout, stderr, _ = self.run_cli(["brinwold"])
        self.assertEqual(code, 0, stderr)
        document = json.loads(stdout)
        self.assertEqual(document["tool"]["controls"]["sweep"]["state"], "stale")
        self.assertGreater(document["tool"]["controls"]["sweep"]["age_hours"], 24)
        self.assertIn("control sweep is", stderr)
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")

    def test_sweep_takes_no_name_and_a_run_needs_one(self):
        code, stdout, stderr, _ = self.run_cli(["--sweep", "brinwold"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        code, stdout, stderr, _ = self.run_cli([])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("--sweep", stderr)


class RequestBudgetTests(CliCase):
    """The v1.1 acceptance criterion, offline: five consecutive runs of three
    names against com + dev + a rate-limited au.

    30 name probes are the honest floor (the name's own verdict is a fresh
    probe); the controls cost five requests on the first run and nothing after,
    and the banned registry is never asked again. 35 <= 40, exit 0 throughout.
    """

    DEV = "https://pubapi.registry.google/rdap/"
    AU = "https://rdap.cctld.au/rdap/"

    def test_five_runs_of_three_names_on_three_tlds_stay_under_40_rdap_requests(self):
        self.set_controls({"com": "google.com", "dev": "web.dev", "au": "auda.au"})

        def route(url, headers):
            if url == BOOTSTRAP_URL:
                return json_response(bootstrap_payload(
                    {"com": [RDAP], "dev": [self.DEV], "au": [self.AU]}))
            if url.endswith("/domain/google.com") or url.endswith("/domain/web.dev"):
                return json_response(domain_body("seed"))
            if self.AU in url:
                return status_response(429, {"retry-after": "86400"})
            if "/domain/" in url:
                return status_response(404)
            return status_response(404)

        total = 0
        for _ in range(5):
            for name in ("alpha1", "beta2", "gamma3"):
                code, stdout, stderr, fake = self.run_cli(
                    [name, "--tlds", "com,dev,au"], route=route)
                self.assertEqual(code, 0, stderr)
                document = json.loads(stdout)
                self.assertEqual(document["controls_failed"], [])
                self.assertEqual(document["sources"]["domain"]["au"]["status"], "error")
                self.assertIn("rate-limited", document["sources"]["domain"]["au"]["note"])
                total += len([url for url in fake.urls if "/domain/" in url])

        self.assertEqual(total, 35)  # 30 name probes + com(2) + dev(2) + au(1) once
        self.assertLessEqual(total, 40)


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


class CliResultsCacheTests(CliCase):
    """The CLI's half of the results seam: ~/.cache/availability/results/."""

    RESULT_TTL = None  # use the real 600 s policy

    def test_a_repeat_run_is_served_from_disk_without_asking_anyone(self):
        _, first, _, first_fake = self.run_cli(["brinwold"])
        document = json.loads(first)
        self.assertNotIn("cached", document)
        self.assertTrue(document["sources"]["domain"]["com"]["evidence"].startswith("https://"))

        code, second, _, second_fake = self.run_cli(["brinwold"])
        self.assertEqual(second_fake.calls, [])
        self.assertEqual(code, 0)
        cached = json.loads(second)
        self.assertEqual(cached["name"], "brinwold")
        self.assertTrue(cached["cached"])
        # The age of an answer is part of the answer: checked_at is not rewritten.
        self.assertEqual(cached["checked_at"], document["checked_at"])
        self.assertEqual(cached["sources"], document["sources"])
        self.assertEqual(cached["cache"]["ttl_seconds"], results.TTL_SECONDS)
        self.assertGreaterEqual(cached["cache"]["age_seconds"], 0)

    def test_a_different_tld_list_is_a_different_question(self):
        self.run_cli(["brinwold"])
        _, second, _, fake = self.run_cli(["brinwold", "--tlds", "com,org"],
                                          route=route_two_tlds)
        document = json.loads(second)
        self.assertNotIn("cached", document)
        self.assertTrue(fake.calls)
        # com came from the disk cache underneath; org was asked about (org has
        # no control seed in this fixture, so it is unseeded but still checked).
        self.assertIn("org", document["sources"]["domain"])

    def test_an_error_document_is_never_stored(self):
        def route(url, headers):
            if "api.github.com" in url:
                return status_response(500)
            return route_ok(url, headers)

        code, first, _, _ = self.run_cli(["brinwold"], route=route)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(first)["sources"]["github"]["status"], "error")
        # Nothing stored, so the second run has to ask again.
        _, second, _, fake = self.run_cli(["brinwold"], route=route)
        self.assertNotIn("cached", json.loads(second))
        self.assertTrue(any("api.github.com" in url for url in fake.urls))

    def test_an_expired_document_is_asked_again(self):
        self.run_cli(["brinwold"])
        _, _, _, fake = self.run_cli(["brinwold"])
        self.assertEqual(fake.calls, [])  # inside the TTL
        # Age the file past the TTL rather than waiting ten minutes.
        for path in (Path(self.home.name) / ".cache" / "availability" / "results").glob("*.json"):
            blob = json.loads(path.read_text(encoding="utf-8"))
            blob["expires_at"] = 0
            path.write_text(json.dumps(blob), encoding="utf-8")
        _, third, _, fake = self.run_cli(["brinwold"])
        self.assertNotIn("cached", json.loads(third))
        self.assertTrue(fake.calls)


def route_two_tlds(url, headers):
    if "/domain/organization-wide" in url:
        return status_response(404)
    if "/domain/brinwold.org" in url:
        return status_response(404)
    return route_ok(url, headers)


if __name__ == "__main__":
    unittest.main()
