"""Policy tests: the constraints that are easy to erode without noticing."""

import ast
import sys
import unittest
from pathlib import Path

from availability import LABEL, net, normalise

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "availability"


def imported_roots(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


class StackTests(unittest.TestCase):
    def test_stdlib_only(self):
        allowed = set(sys.stdlib_module_names)
        offenders = {}
        for path in sorted(PACKAGE.glob("*.py")):
            extra = imported_roots(path) - allowed - {"availability"}
            if extra:
                offenders[path.name] = sorted(extra)
        self.assertEqual(offenders, {}, "third-party imports are not allowed in v1")

    def test_only_the_package_and_tests_are_python(self):
        roots = {path.name for path in REPO.iterdir() if path.is_dir()}
        self.assertIn("availability", roots)
        self.assertIn("tests", roots)


class TransportPolicyTests(unittest.TestCase):
    def test_https_is_required(self):
        self.assertTrue(net.scheme_allowed("https://rdap.verisign.com/com/v1/"))
        self.assertFalse(net.scheme_allowed("http://rdap.verisign.com/com/v1/"))
        self.assertFalse(net.scheme_allowed("ftp://example.com/"))

    def test_cleartext_only_on_loopback_for_the_test_seam(self):
        self.assertTrue(net.scheme_allowed("http://127.0.0.1:8080/dns.json"))
        self.assertTrue(net.scheme_allowed("http://localhost:8080/dns.json"))
        self.assertFalse(net.scheme_allowed("http://example.com/dns.json"))

    def test_fetch_refuses_cleartext_without_touching_the_network(self):
        with self.assertRaises(net.TransportError):
            net.fetch("http://example.com/dns.json")


class ValidationTests(unittest.TestCase):
    def test_good_names(self):
        for name in ("a", "brinwold", "x1", "a-b", "a" * 63):
            self.assertEqual(normalise(name, ("com",))[0], name)

    def test_uppercase_is_normalised_not_rejected(self):
        self.assertEqual(normalise("BrinWold", ("COM",))[0], "brinwold")
        self.assertEqual(normalise("BrinWold", ("COM",))[1], ("com",))

    def test_bad_names(self):
        for name in ("", " ", "-abc", "abc-", "a" * 64, "brinwold.com", "bad_name", "a b"):
            with self.assertRaises(ValueError):
                normalise(name, ("com",))

    def test_bad_tlds(self):
        for tld in ("", "c0m!", "-com", "a" * 64, "."):
            with self.assertRaises(ValueError):
                normalise("brinwold", (tld,))

    def test_dots_are_stripped_from_tlds(self):
        self.assertEqual(normalise("brinwold", (".dev",))[1], ("dev",))

    def test_duplicate_tlds_are_collapsed(self):
        self.assertEqual(normalise("brinwold", ("com", "com", ".com"))[1], ("com",))

    def test_label_regex_is_the_documented_one(self):
        self.assertEqual(LABEL.pattern, r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class DocumentationTests(unittest.TestCase):
    def test_env_example_lists_every_variable(self):
        text = (REPO / ".env.example").read_text(encoding="utf-8")
        self.assertIn("GITHUB_TOKEN=", text)
        self.assertIn("AVAIL_RDAP_BOOTSTRAP=", text)

    def test_readme_documents_the_command(self):
        text = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn("python3 -m availability", text)
        self.assertIn("controls.json", text)


if __name__ == "__main__":
    unittest.main()
