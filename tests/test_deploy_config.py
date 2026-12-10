"""The deploy config is code too: it must agree with the Dockerfile.

Nobody can build the image on this box (no docker socket), so these checks are
the only thing standing between a rename and a red build on the platform. They
are cheap and they fail loudly:

  * every `COPY` source in the Dockerfile exists in the repo
  * `railway.toml`'s start command is byte-identical to the image's `CMD`
  * the healthcheck path is the one the service actually serves
  * replicas stays 1, because the rate bucket and cache are process memory
"""

from __future__ import annotations

import json
import re
import shlex
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
RAILWAY = ROOT / "railway.toml"
SERVER = ROOT / "webapp" / "server.py"


def dockerfile_text() -> str:
    return DOCKERFILE.read_text()


def json_or_shell_list(line: str) -> list[str]:
    """`CMD ["a","b"]` or `CMD a b` -> ['a', 'b']."""
    _, _, rest = line.partition(" ")
    rest = rest.strip()
    if rest.startswith("["):
        return list(json.loads(rest))
    return shlex.split(rest)


class DeployConfigTest(unittest.TestCase):
    def setUp(self):
        self.railway = tomllib.loads(RAILWAY.read_text())
        self.dockerfile = dockerfile_text()

    def test_every_copy_source_exists(self):
        missing = []
        for line in self.dockerfile.splitlines():
            if not line.startswith("COPY "):
                continue
            parts = shlex.split(line)[1:]
            parts = [p for p in parts if not p.startswith("--")]
            # last argument is the destination
            for src in parts[:-1]:
                if any(ch in src for ch in "*?["):
                    if not list(ROOT.glob(src)):
                        missing.append(src)
                elif not (ROOT / src).exists():
                    missing.append(src)
        self.assertEqual(missing, [], f"Dockerfile COPY sources missing from the repo: {missing}")

    def test_railway_builds_from_the_dockerfile(self):
        self.assertEqual(self.railway["build"]["builder"], "DOCKERFILE")
        self.assertEqual(self.railway["build"]["dockerfilePath"], "Dockerfile")
        self.assertTrue(DOCKERFILE.exists())

    def test_start_command_matches_the_image_cmd(self):
        cmd_line = next(
            line for line in self.dockerfile.splitlines() if line.startswith("CMD ")
        )
        self.assertEqual(json_or_shell_list(cmd_line),
                         shlex.split(self.railway["deploy"]["startCommand"]))

    def test_healthcheck_path_is_served(self):
        path = self.railway["deploy"]["healthcheckPath"]
        self.assertEqual(path, "/healthz")
        server = SERVER.read_text()
        self.assertIn(f'"{path}"', server, "healthcheckPath is not a route the service serves")

    def test_container_healthcheck_uses_the_same_path(self):
        self.assertIn("webapp.healthcheck", self.dockerfile)
        healthcheck = (ROOT / "webapp" / "healthcheck.py").read_text()
        self.assertIn("/healthz", healthcheck)

    def test_one_replica_only(self):
        # ADR 0001: the token bucket and the results cache are process memory.
        self.assertEqual(self.railway["deploy"]["numReplicas"], 1)

    def test_port_agrees_everywhere(self):
        expose = re.search(r"^EXPOSE\s+(\d+)", self.dockerfile, re.M)
        assert expose is not None, "Dockerfile has no EXPOSE line"
        exposed = int(expose.group(1))
        self.assertEqual(exposed, 8080)
        self.assertIn(f"PORT={exposed}", self.dockerfile)
        env_example = (ROOT / ".env.example").read_text()
        self.assertIn(f"PORT={exposed}", env_example)

    def test_env_example_covers_every_variable_the_code_reads(self):
        code = "\n".join(
            p.read_text() for p in list((ROOT / "availability").glob("*.py"))
            + list((ROOT / "webapp").glob("*.py"))
        )
        read = set(re.findall(r'"((?:AVAIL|GITHUB|PORT)[A-Z_0-9]*)"', code))
        documented = set(re.findall(r"^([A-Z_0-9]+)=", (ROOT / ".env.example").read_text(), re.M))
        self.assertEqual(read - documented, set(),
                         "these variables are read by the code but missing from .env.example")


if __name__ == "__main__":
    unittest.main()
