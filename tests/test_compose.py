"""Run with: python3 -m unittest discover -s tests -p 'test_compose.py'."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
COMPOSE_SH = REPO / "scripts/compose.sh"


def has_docker_compose():
    result = subprocess.run(
        ["docker", "compose", "version"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


@unittest.skipUnless(has_docker_compose(), "docker compose v2 is required")
class ComposeMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="selvedge-compose-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        for rel in (
            "etc/compose/services-available",
            "etc/compose/services-enabled",
            "etc/compose/overrides-available",
            "etc/compose/overrides-enabled",
            "etc/traefik/available",
            "etc/traefik/enabled",
        ):
            (self.root / rel).mkdir(parents=True, exist_ok=True)
        self.write(
            "docker-compose.yml",
            "services:\n  traefik:\n    image: alpine\n",
        )

    def write(self, rel, content):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def run_compose_sh(self, *args):
        env = dict(os.environ)
        env["SELVEDGE_PROJECT_ROOT"] = str(self.root)
        return subprocess.run(
            ["bash", str(COMPOSE_SH), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
        )

    def enable_link(self, kind, name):
        src = self.root / f"etc/compose/{kind}-available/{name}.yml"
        dst = self.root / f"etc/compose/{kind}-enabled/{name}.yml"
        dst.symlink_to(src)

    def test_sync_enable_activates_declared_dependencies(self):
        self.write(
            "etc/compose/services-available/crowdsec.yml",
            "services:\n  crowdsec:\n    image: alpine\n",
        )
        self.write(
            "etc/compose/services-available/monitoring.yml",
            "services:\n  monitoring:\n    image: alpine\n",
        )
        self.write(
            "etc/compose/overrides-available/crowdsec-cti.yml",
            "x-selvedge:\n"
            "  depends_on: [crowdsec, monitoring]\n"
            "services:\n"
            "  crowdsec:\n"
            "    environment:\n"
            "      CTI: '1'\n",
        )

        self.enable_link("overrides", "crowdsec-cti")
        result = self.run_compose_sh("sync", "enable", "crowdsec-cti")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "etc/compose/services-enabled/crowdsec.yml").is_symlink())
        self.assertTrue((self.root / "etc/compose/services-enabled/monitoring.yml").is_symlink())
        self.assertTrue((self.root / "etc/compose/overrides-enabled/crowdsec-cti.yml").is_symlink())

    def test_auto_enable_and_disable_on_dependency_change(self):
        self.write(
            "etc/compose/services-available/dozzle.yml",
            "services:\n  dozzle:\n    image: alpine\n",
        )
        self.write(
            "etc/compose/overrides-available/rootless.yml",
            "services:\n  traefik:\n    user: '1000:1000'\n",
        )
        self.write(
            "etc/compose/overrides-available/rootless-dozzle.yml",
            "x-selvedge:\n"
            "  depends_on: [rootless, dozzle]\n"
            "  auto_enable: true\n"
            "services:\n"
            "  dozzle:\n"
            "    environment:\n"
            "      DOCKER_HOST: tcp://proxy:2375\n",
        )

        self.enable_link("overrides", "rootless")
        first = self.run_compose_sh("sync", "enable", "rootless")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse((self.root / "etc/compose/overrides-enabled/rootless-dozzle.yml").exists())

        self.enable_link("services", "dozzle")
        second = self.run_compose_sh("sync", "enable", "dozzle")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue((self.root / "etc/compose/overrides-enabled/rootless-dozzle.yml").is_symlink())

        (self.root / "etc/compose/services-enabled/dozzle.yml").unlink()
        third = self.run_compose_sh("sync", "disable", "dozzle")
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertFalse((self.root / "etc/compose/overrides-enabled/rootless-dozzle.yml").exists())

    def test_unknown_key_rejected(self):
        self.write(
            "etc/compose/overrides-available/broken.yml",
            "x-selvedge:\n"
            "  depend_on: [crowdsec]\n"
            "services:\n"
            "  crowdsec:\n"
            "    environment:\n"
            "      A: '1'\n",
        )
        result = self.run_compose_sh("sync", "enable", "broken")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("broken.yml", result.stderr)
        self.assertIn("unknown keys: depend_on", result.stderr)

    def test_string_auto_enable_rejected(self):
        self.write(
            "etc/compose/overrides-available/rootless-dozzle.yml",
            "x-selvedge:\n"
            "  depends_on: [rootless]\n"
            "  auto_enable: 'true'\n"
            "services:\n"
            "  dozzle:\n"
            "    environment:\n"
            "      A: '1'\n",
        )
        result = self.run_compose_sh("sync", "enable", "rootless-dozzle")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rootless-dozzle.yml", result.stderr)
        self.assertIn("true or false", result.stderr)

    def test_empty_metadata_block_rejected(self):
        self.write(
            "etc/compose/overrides-available/blank.yml",
            "x-selvedge:\n"
            "services:\n"
            "  traefik:\n"
            "    environment:\n"
            "      A: '1'\n",
        )
        result = self.run_compose_sh("sync", "enable", "blank")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("blank.yml", result.stderr)
        self.assertIn("must be a mapping", result.stderr)

    def test_validate_rejects_comment_header_and_typos(self):
        self.write(
            "etc/compose/overrides-available/legacy.yml",
            "# Selvedge-Depend-On: traefik\n"
            "services:\n"
            "  traefik:\n"
            "    environment:\n"
            "      A: '1'\n",
        )
        result = self.run_compose_sh("validate")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy.yml", result.stderr)
        self.assertIn("move the comment header", result.stderr)

    def test_validate_rejects_service_metadata_even_when_empty_mapping(self):
        self.write(
            "etc/compose/services-available/dozzle.yml",
            "x-selvedge: {}\n"
            "services:\n"
            "  dozzle:\n"
            "    image: alpine\n",
        )
        result = self.run_compose_sh("validate")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dozzle.yml", result.stderr)
        self.assertIn("read only from overrides", result.stderr)

    def test_validate_resolves_custom_override_dependencies_dynamically(self):
        self.write(
            "etc/compose/services-available/authelia.yml",
            "services:\n  authelia:\n    image: alpine\n",
        )
        self.write(
            "etc/compose/overrides-available/authelia-extra.yml",
            "x-selvedge:\n"
            "  depends_on: [authelia]\n"
            "services:\n"
            "  authelia:\n"
            "    environment:\n"
            "      EXTRA: '1'\n",
        )
        result = self.run_compose_sh("validate")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_validate_reports_clean_error_on_broken_yaml(self):
        self.write(
            "etc/compose/overrides-available/bad.yml",
            "services:\n  traefik:\n    ports: [unclosed\n",
        )
        result = self.run_compose_sh("validate")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bad.yml", result.stderr)
        self.assertIn("docker compose could not read this fragment", result.stderr)
        self.assertNotIn("JSONDecodeError", result.stderr)
