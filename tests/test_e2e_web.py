"""End-to-end journeys against the running service — visitor and API client.

``python3 -m webapp`` is started as a child process on an ephemeral loopback
port with an isolated ``HOME``, then driven over HTTP only: no handler imported
in-process, no monkeypatching, no knowledge of the modules behind a route. What
is asserted is what a person using the page or a client calling ``/check`` can
see — the form, the rows, the words the page chooses, the status codes and the
headers a cache or a proxy would act on.

The browser journey uses the headless Chromium the E2E toolchain installs and
skips when it is absent. It is the only check here that proves the streamed
table actually paints in a browser without JavaScript, which is the open
question on the zero-JS page (§6A).

Offline by default *except* for the registry calls a real check makes — that is
the product. Run it with:

    python3 -m unittest tests.test_e2e_web -v

Against a deployed service, same file, no boot:

    AVAIL_E2E_BASE_URL=https://avail.brinwold.com python3 -m unittest tests.test_e2e_web -v

The rate-limit journey is local-only (it shrinks the bucket with an env var at
boot, which a remote deploy does not let us do) and skips there.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHROME = Path.home() / ".cache" / "ms-playwright" / "chromium-1255" / "chrome-linux64" / "chrome"
SYSROOT = Path.home() / "work" / "qa" / "toolchain" / "sysroot"

STATES = ("free", "taken", "rate-limited", "unverified", "error")
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
ROW = re.compile(r'<tr data-state="([a-z-]+)">')

#: Point the whole suite at a deploy instead of booting the checkout.
REMOTE_URL = (os.environ.get("AVAIL_E2E_BASE_URL") or "").rstrip("/")


def gibberish(length=12):
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Service:
    """The real process, on a port nobody else is using — or a remote deploy.

    Set ``AVAIL_E2E_BASE_URL`` (e.g. ``https://avail.brinwold.com``) to run the
    same journeys against a deployed service instead of booting the checkout.
    """

    def __init__(self, **env):
        self.home = None
        self.proc = None
        if REMOTE_URL:
            self.url = REMOTE_URL
            self.wait_ready()
            return
        self.home = tempfile.TemporaryDirectory()
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        child_env = {key: value for key, value in os.environ.items()
                     if not key.lower().endswith("_proxy")}
        child_env["HOME"] = self.home.name
        child_env["PORT"] = str(self.port)
        child_env["AVAIL_HOST"] = "127.0.0.1"
        child_env.update({key: str(value) for key, value in env.items()})
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "webapp"], cwd=str(REPO), env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.wait_ready()

    def wait_ready(self, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise AssertionError("webapp exited before it served: " + (stderr or "no stderr"))
            try:
                status, _, _ = self.get("/healthz", timeout=2)
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.05)
        self.close()
        raise AssertionError(f"webapp did not answer /healthz within {timeout:.0f}s")

    def get(self, path, timeout=60, headers=None):
        request = urllib.request.Request(self.url + path)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, dict(response.headers), response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read().decode("utf-8")

    def close(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            for pipe in (self.proc.stdout, self.proc.stderr):
                if pipe is not None:
                    pipe.close()
        if self.home is not None:
            self.home.cleanup()


class ServiceCase(unittest.TestCase):
    """One real process per test, booted from the checkout under test."""

    env = {}

    def setUp(self):
        self.service = Service(**self.env)
        self.addCleanup(self.service.close)


class VisitorJourneys(ServiceCase):
    """What someone with a browser in front of them does and sees."""

    def test_the_landing_page_asks_for_a_label_and_ships_no_javascript(self):
        status, headers, body = self.service.get("/")
        self.assertEqual(status, 200)
        self.assertIn('<input id="name" name="name"', body)
        self.assertIn('<button type="submit">Check</button>', body)
        self.assertIn('id="tlds"', body)
        self.assertNotIn("<script", body.lower(),
                         "the page promises no JavaScript; a script tag breaks that promise")

    def test_checking_a_name_answers_every_source_and_counts_them(self):
        status, headers, body = self.service.get("/?name=google&tlds=com")
        self.assertEqual(status, 200, body[:400])
        self.assertIn("no-store", headers.get("Cache-Control", ""),
                      "a name-specific answer must not be cached by a shared cache")
        self.assertNotIn('role="alert"', body)
        states = ROW.findall(body)
        self.assertEqual(len(states), 4, f"expected 4 source rows, saw {states}")
        self.assertTrue(set(states) <= set(STATES), states)
        self.assertIn('<th scope="row">.com</th>', body)
        self.assertIn('data-state="taken"', body, "google.com is registered; the row must say taken")
        self.assertIn('<p class="summary">', body)
        self.assertIn("Checked 4 sources.", body)
        self.assertNotIn("all free", body.lower())

    def test_a_dotted_name_is_refused_and_nothing_is_checked(self):
        status, _, body = self.service.get("/?name=google.com")
        self.assertEqual(status, 400)
        self.assertIn('class="alert" id="alert" role="alert"', body)
        self.assertIn('aria-describedby="alert"', body)
        self.assertIn("Nothing was checked", body)
        self.assertIn('<form method="get" action="/">', body)
        self.assertNotIn("<table", body)

    def test_more_than_ten_tlds_is_refused_before_any_probe(self):
        tlds = ",".join(f"t{i}" for i in range(11))
        status, _, body = self.service.get(f"/?name=google&tlds={tlds}")
        self.assertEqual(status, 400)
        self.assertIn('role="alert"', body)
        self.assertNotIn("<table", body)

    def test_the_alerts_are_the_pinned_copy_and_never_cli_syntax(self):
        cases = (
            ("/?name=google.com",
             "Not a name we can check: dots are not allowed — type cinderlab, not cinderlab.com."),
            ("/?name=" + "a" * 64,
             "Not a name we can check: 63 characters is the limit for a label."),
            ("/?name=google&tlds=",
             "Pick at least one TLD, or there is no domain row to check."),
        )
        for path, pinned in cases:
            status, _, body = self.service.get(path)
            self.assertEqual(status, 400, path)
            self.assertIn(pinned, body, path)
            self.assertNotIn("--tlds", body, f"{path}: CLI syntax leaked onto a web page")

    def test_a_mistyped_url_in_a_browser_is_a_page_not_raw_json(self):
        browser = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        status, headers, body = self.service.get("/nope", headers=browser)
        self.assertEqual(status, 404)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn("<!doctype html>", body.lower())
        self.assertNotIn('"error"', body, "a browser should not be handed the JSON error body")

        # ... and the API client that sends no Accept still gets the document.
        status, headers, body = self.service.get("/nope")
        self.assertEqual(status, 404)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")

    def test_a_tld_with_no_rdap_is_unverified_and_never_called_free(self):
        label = gibberish()
        status, _, body = self.service.get(f"/?name={label}&tlds=io")
        self.assertEqual(status, 200, body[:400])
        self.assertIn('<th scope="row">.io</th>', body)
        self.assertIn('data-state="unverified"', body)
        self.assertNotIn("all free", body.lower())
        self.assertIn("not a free answer", body)

    def test_healthz_answers_for_the_platform(self):
        status, headers, body = self.service.get("/healthz")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(json.loads(body)["status"], "ok")


class ApiJourneys(ServiceCase):
    """A client calling the documented API, including the ways it goes wrong."""

    def test_get_check_returns_the_documented_document(self):
        status, headers, body = self.service.get("/check?name=google&tlds=com")
        self.assertEqual(status, 200, body[:400])
        self.assertIn("application/json", headers.get("Content-Type", ""))
        document = json.loads(body)
        for key in ("name", "checked_at", "sources", "controls_failed", "tool"):
            self.assertIn(key, document)
        self.assertEqual(set(document["sources"]), {"domain", "github", "npm", "pypi"})
        self.assertEqual(document["sources"]["domain"]["com"]["status"], "taken")

    def test_an_unknown_path_is_a_json_404_not_a_page(self):
        status, headers, body = self.service.get("/nope")
        self.assertEqual(status, 404)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")

    def test_a_missing_name_is_a_400_with_a_reason(self):
        status, _, body = self.service.get("/check")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "missing_name")


class LimitedVisitor(ServiceCase):
    """A visitor who runs out of allowance gets a banner, not a free answer."""

    env = {"AVAIL_RATE_CAPACITY": 1, "AVAIL_RATE_REFILL_PER_MIN": 1}

    def setUp(self):
        if REMOTE_URL:
            self.skipTest("needs to boot the service with a shrunken bucket")
        super().setUp()

    def test_the_second_check_is_a_429_banner_that_says_nothing_was_checked(self):
        label = gibberish()
        first, _, _ = self.service.get(f"/?name={label}&tlds=io")
        self.assertEqual(first, 200)

        second_label = gibberish()
        status, headers, body = self.service.get(f"/?name={second_label}&tlds=io")
        self.assertEqual(status, 429, body[:400])
        self.assertIn("Retry-After", headers)
        self.assertIn('role="status"', body)
        self.assertIn("Nothing was checked", body)
        self.assertIn("not a free answer", body)
        self.assertNotIn("<table", body)


@unittest.skipUnless(CHROME.exists(), "no headless Chromium in the E2E toolchain")
class BrowserJourney(ServiceCase):
    """The streamed table paints in a real browser without a line of JavaScript."""

    def dump_dom(self, path, timeout=60):
        env = dict(os.environ)
        if SYSROOT.exists():
            loader = str(SYSROOT / "usr" / "lib" / "x86_64-linux-gnu")
            env["LD_LIBRARY_PATH"] = loader + (
                ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
        with tempfile.TemporaryDirectory() as profile:
            result = subprocess.run(
                [str(CHROME), "--headless=new", "--no-sandbox", "--disable-gpu",
                 "--disable-dev-shm-usage", f"--user-data-dir={profile}",
                 "--virtual-time-budget=20000", "--dump-dom", self.service.url + path],
                capture_output=True, text=True, timeout=timeout, env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        return result.stdout

    def test_the_rows_are_in_the_dom_the_browser_built(self):
        dom = self.dump_dom("/?name=google&tlds=com")
        states = ROW.findall(dom)
        self.assertEqual(len(states), 4, f"the browser painted {len(states)} rows: {states}")
        self.assertTrue(set(states) <= set(STATES), states)
        self.assertIn('<p class="summary">', dom)
        self.assertIn('<th scope="row">.com</th>', dom)
        self.assertNotIn("<script", dom.lower())


if __name__ == "__main__":
    unittest.main()
