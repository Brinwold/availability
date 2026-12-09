import json
import os
import unittest
from unittest import mock

from availability import net, sources
from support import FakeFetch, json_response, status_response


def boom(url, headers):
    raise net.TransportError("connection refused")


class GithubTests(unittest.TestCase):
    def test_200_is_taken_and_surfaces_type(self):
        fake = FakeFetch(lambda url, headers: json_response({"login": "brinwold", "type": "Organization"}))
        outcome = sources.check_github("brinwold", fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertEqual(outcome["type"], "Organization")
        self.assertEqual(outcome["evidence"], "https://api.github.com/users/brinwold")

    def test_404_is_free(self):
        fake = FakeFetch(lambda url, headers: status_response(404))
        self.assertEqual(sources.check_github("nobody9k3m2", fetch=fake)["status"], "free")

    def test_403_is_error_with_a_rate_limit_note(self):
        fake = FakeFetch(lambda url, headers: status_response(403))
        outcome = sources.check_github("brinwold", fetch=fake)
        self.assertEqual(outcome["status"], "error")
        self.assertIn("403", outcome["note"])

    def test_5xx_and_transport_are_errors(self):
        self.assertEqual(sources.check_github("x", fetch=FakeFetch(
            lambda url, headers: status_response(500)))["status"], "error")
        self.assertEqual(sources.check_github("x", fetch=FakeFetch(boom))["status"], "error")

    def test_200_unparseable_body_is_error(self):
        fake = FakeFetch(lambda url, headers: net.Response(200, {}, b"<html>not json"))
        self.assertEqual(sources.check_github("x", fetch=fake)["status"], "error")

    def test_token_is_sent_but_never_appears_in_the_verdict(self):
        fake = FakeFetch(lambda url, headers: json_response({"type": "User"}))
        outcome = sources.check_github("someone", fetch=fake, token="secret-token-value")
        self.assertEqual(fake.calls[0][1]["Authorization"], "Bearer secret-token-value")
        self.assertNotIn("secret-token-value", json.dumps(outcome))
        self.assertNotIn("secret-token-value", outcome["evidence"])

    def test_token_comes_from_the_environment_when_not_passed(self):
        fake = FakeFetch(lambda url, headers: status_response(404))
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-token"}):
            sources.check_github("x", fetch=fake)
        self.assertEqual(fake.calls[0][1]["Authorization"], "Bearer env-token")
        self.assertNotIn("env-token", str(fake.urls))

    def test_no_token_means_no_authorization_header(self):
        fake = FakeFetch(lambda url, headers: status_response(404))
        with mock.patch.dict(os.environ, {}, clear=True):
            sources.check_github("x", fetch=fake)
        self.assertNotIn("Authorization", fake.calls[0][1])


class NpmTests(unittest.TestCase):
    def test_200_taken(self):
        fake = FakeFetch(lambda url, headers: json_response({"name": "react"}))
        outcome = sources.check_npm("react", fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertEqual(outcome["evidence"], "https://registry.npmjs.org/react")

    def test_404_free(self):
        self.assertEqual(sources.check_npm("zzqq9", fetch=FakeFetch(
            lambda url, headers: status_response(404)))["status"], "free")

    def test_failures_are_errors(self):
        for fetch in (FakeFetch(lambda url, headers: status_response(500)),
                      FakeFetch(lambda url, headers: status_response(429)),
                      FakeFetch(boom)):
            self.assertEqual(sources.check_npm("x", fetch=fetch)["status"], "error")


class PypiTests(unittest.TestCase):
    def test_200_taken(self):
        fake = FakeFetch(lambda url, headers: json_response({"info": {"name": "requests"}}))
        outcome = sources.check_pypi("requests", fetch=fake)
        self.assertEqual(outcome["status"], "taken")
        self.assertEqual(outcome["evidence"], "https://pypi.org/pypi/requests/json")

    def test_404_free(self):
        self.assertEqual(sources.check_pypi("zzqq9", fetch=FakeFetch(
            lambda url, headers: status_response(404)))["status"], "free")

    def test_failures_are_errors(self):
        for fetch in (FakeFetch(lambda url, headers: status_response(503)),
                      FakeFetch(boom)):
            self.assertEqual(sources.check_pypi("x", fetch=fetch)["status"], "error")


class CheckSourcesTests(unittest.TestCase):
    def test_all_three_sources_present(self):
        def route(url, headers):
            if "api.github.com" in url:
                return status_response(404)
            if "npmjs" in url:
                return status_response(200)
            return status_response(404)

        result = sources.check_sources("x", fetch=FakeFetch(route))
        self.assertEqual(set(result), {"github", "npm", "pypi"})
        self.assertEqual(result["github"]["status"], "free")
        self.assertEqual(result["npm"]["status"], "taken")
        self.assertEqual(result["pypi"]["status"], "free")


if __name__ == "__main__":
    unittest.main()
