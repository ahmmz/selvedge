"""Unit tests for CA isolation, certificate validation, and Traefik dynamic hardening."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import certificates

REPO = Path(__file__).resolve().parents[1]


def generate_self_signed_cert(cert_path: Path, key_path: Path, days: int = 365):
    """Generate a real temporary X.509 certificate and key using OpenSSL."""
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            str(days),
            "-subj",
            "/CN=test.example",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class CertificatesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="selvedge-certs-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.etc = self.root / "etc"
        self.traefik_enabled = self.etc / "traefik" / "enabled"
        self.traefik_enabled.mkdir(parents=True)
        self.mkcert_dir = self.etc / "mkcert"
        self.ca_base_dir = self.etc / "ca"
        self.caroot_dir = self.ca_base_dir / "mkcert"
        self.public_ca_dir = self.ca_base_dir / "public"
        self.legacy_caroot_dir = self.mkcert_dir / "rootCA"
        self.le_config = self.traefik_enabled / "letsencrypt.yml"
        self.mkcert_config = self.traefik_enabled / "mkcert.yml"

        for name, value in (
            ("ETC_DIR", str(self.etc)),
            ("MKCERT_DIR", str(self.mkcert_dir)),
            ("CA_BASE_DIR", str(self.ca_base_dir)),
            ("CAROOT_DIR", str(self.caroot_dir)),
            ("PUBLIC_CA_DIR", str(self.public_ca_dir)),
            ("LEGACY_CAROOT_DIR", str(self.legacy_caroot_dir)),
            ("LE_CONFIG_FILE", str(self.le_config)),
            ("MKCERT_CONFIG_FILE", str(self.mkcert_config)),
        ):
            override = patch.object(certificates, name, value)
            override.start()
            self.addCleanup(override.stop)

    def test_migrate_legacy_caroot_moves_files_and_sets_strict_permissions(self):
        self.legacy_caroot_dir.mkdir(parents=True)
        legacy_cert = self.legacy_caroot_dir / "rootCA.pem"
        legacy_key = self.legacy_caroot_dir / "rootCA-key.pem"
        legacy_cert.write_text("PUBLIC-CERT")
        legacy_key.write_text("PRIVATE-KEY")
        os.chmod(legacy_key, 0o644)
        os.chmod(legacy_cert, 0o644)

        with redirect_stdout(io.StringIO()):
            certificates.migrate_legacy_caroot()

        self.assertFalse(self.legacy_caroot_dir.exists())
        target_cert = self.caroot_dir / "rootCA.pem"
        target_key = self.caroot_dir / "rootCA-key.pem"
        self.assertEqual(target_cert.read_text(), "PUBLIC-CERT")
        self.assertEqual(target_key.read_text(), "PRIVATE-KEY")
        self.assertEqual(stat.S_IMODE(self.caroot_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target_key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(target_cert.stat().st_mode), 0o644)

        # Calling migration again when a legacy folder reappears must not overwrite active CA.
        self.legacy_caroot_dir.mkdir(parents=True)
        (self.legacy_caroot_dir / "rootCA-key.pem").write_text("STALE-KEY")
        with redirect_stdout(io.StringIO()):
            certificates.migrate_legacy_caroot()
        self.assertEqual(target_key.read_text(), "PRIVATE-KEY")

    def test_sync_public_ca_exports_only_public_cert_and_removes_stray_key(self):
        self.caroot_dir.mkdir(parents=True)
        (self.caroot_dir / "rootCA.pem").write_text("PUBLIC-CA-DATA")
        (self.caroot_dir / "rootCA-key.pem").write_text("SECRET-CA-KEY")
        self.public_ca_dir.mkdir(parents=True)
        stray = self.public_ca_dir / "rootCA-key.pem"
        stray.write_text("SHOULD-BE-REMOVED")

        self.assertTrue(certificates.sync_public_ca())
        self.assertFalse(stray.exists())
        exported = self.public_ca_dir / "rootCA.pem"
        self.assertEqual(exported.read_text(), "PUBLIC-CA-DATA")
        self.assertEqual(stat.S_IMODE(exported.stat().st_mode), 0o644)
        self.assertEqual(sorted(os.listdir(self.public_ca_dir)), ["rootCA.pem"])

        # Removing source CA cleans up stale exported public cert.
        (self.caroot_dir / "rootCA.pem").unlink()
        self.assertFalse(certificates.sync_public_ca())
        self.assertFalse(exported.exists())

    def test_cert_valid_and_has_cert_for_check_real_expiry_and_matching_key(self):
        self.mkcert_dir.mkdir(parents=True)
        valid_cert = self.mkcert_dir / "valid.example+1.pem"
        valid_key = self.mkcert_dir / "valid.example+1-key.pem"
        generate_self_signed_cert(valid_cert, valid_key, days=365)

        soon_cert = self.mkcert_dir / "soon.example+1.pem"
        soon_key = self.mkcert_dir / "soon.example+1-key.pem"
        generate_self_signed_cert(soon_cert, soon_key, days=1)

        corrupt_cert = self.mkcert_dir / "corrupt.example+1.pem"
        corrupt_key = self.mkcert_dir / "corrupt.example+1-key.pem"
        corrupt_cert.write_text("not a certificate")
        corrupt_key.write_text("not a key")

        self.assertTrue(certificates.cert_valid(str(valid_cert)))
        self.assertTrue(certificates.has_cert_for("valid.example"))

        self.assertFalse(certificates.cert_valid(str(soon_cert)))
        self.assertFalse(certificates.has_cert_for("soon.example"))
        self.assertTrue(
            certificates.has_cert_for("soon.example", min_seconds=3600)
        )

        self.assertFalse(certificates.cert_valid(str(corrupt_cert)))
        self.assertFalse(certificates.has_cert_for("corrupt.example"))

        # Deleting matching key invalidates has_cert_for.
        valid_key.unlink()
        self.assertFalse(certificates.has_cert_for("valid.example"))

    def test_ensure_mkcert_skips_valid_and_reissues_missing_expiring_or_forced(self):
        self.mkcert_dir.mkdir(parents=True)
        generate_self_signed_cert(
            self.mkcert_dir / "keep.example+1.pem",
            self.mkcert_dir / "keep.example+1-key.pem",
            days=365,
        )
        generate_self_signed_cert(
            self.mkcert_dir / "renew.example+1.pem",
            self.mkcert_dir / "renew.example+1-key.pem",
            days=1,
        )

        with patch.object(certificates, "add_mkcert") as add_mock, patch.object(
            certificates, "generate_mkcert_yaml"
        ) as gen_mock, redirect_stdout(io.StringIO()):
            certificates.ensure_mkcert(
                ["keep.example", "renew.example", "missing.example"]
            )
            add_mock.assert_called_once_with(["renew.example", "missing.example"])
            gen_mock.assert_not_called()

        with patch.object(certificates, "add_mkcert") as add_mock, patch.object(
            certificates, "generate_mkcert_yaml"
        ) as gen_mock, redirect_stdout(io.StringIO()):
            certificates.ensure_mkcert(["keep.example"])
            add_mock.assert_not_called()
            gen_mock.assert_called_once()

        with patch.object(certificates, "add_mkcert") as add_mock, redirect_stdout(
            io.StringIO()
        ):
            certificates.ensure_mkcert(["keep.example"], force=True)
            add_mock.assert_called_once_with(["keep.example"])

        with patch.object(certificates, "add_mkcert") as add_mock, patch.object(
            certificates, "generate_mkcert_yaml"
        ) as gen_mock, redirect_stdout(io.StringIO()):
            certificates.mkcert_ensure(["--min-days", "0", "renew.example"])
            add_mock.assert_not_called()
            gen_mock.assert_called_once()

        for bad_args in (["--min-days", "-1", "keep.example"], ["--bogus", "keep.example"]):
            with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                certificates.mkcert_ensure(bad_args)

    def test_generate_le_yaml_uses_noop_and_rfc1918_never_api_internal(self):
        with redirect_stdout(io.StringIO()):
            certificates.generate_le_yaml(["example.com", "lab.internal"])

        content = self.le_config.read_text()
        self.assertIn("Host(`letsencrypt-trigger.example.com`)", content)
        self.assertIn("Host(`letsencrypt-trigger.lab.internal`)", content)
        self.assertIn("service: noop@internal", content)
        self.assertIn("- rfc1918@file", content)
        self.assertNotIn("api@internal", content)

        acme_file = self.etc / "letsencrypt" / "acme.json"
        self.assertTrue(acme_file.is_file())
        self.assertEqual(stat.S_IMODE(acme_file.stat().st_mode), 0o600)

    def test_generate_mkcert_yaml_emits_mkcert_ca_transport_conditionally(self):
        with redirect_stdout(io.StringIO()):
            certificates.generate_mkcert_yaml()

        without_ca = self.mkcert_config.read_text()
        self.assertNotIn("serversTransports:", without_ca)
        self.assertNotIn("mkcert-ca:", without_ca)
        self.assertIn("defaultCertificate:", without_ca)

        self.caroot_dir.mkdir(parents=True)
        (self.caroot_dir / "rootCA.pem").write_text("PUBLIC-CA")
        (self.caroot_dir / "rootCA-key.pem").write_text("PRIVATE-CA")

        with redirect_stdout(io.StringIO()):
            certificates.generate_mkcert_yaml()

        with_ca = self.mkcert_config.read_text()
        self.assertIn("serversTransports:", with_ca)
        self.assertIn("mkcert-ca:", with_ca)
        self.assertIn("- /etc/ca/rootCA.pem", with_ca)
        self.assertEqual(sorted(os.listdir(self.public_ca_dir)), ["rootCA.pem"])

    def test_traefik_default_yml_hardening_and_internal_api_router(self):
        content = (REPO / "etc/traefik/available/default.yml").read_text()
        self.assertIn("traefik-internal-api:", content)
        self.assertIn("entryPoints:\n        - traefik", content)
        self.assertIn('rule: "PathPrefix(`/api/`)"', content)
        self.assertIn("service: api@internal", content)

        # Extract middleware sections for targeted assertions.
        sec_start = content.index("    security-headers:")
        strict_start = content.index("    security-headers-strict-hsts:")
        gzip_start = content.index("    gzip:")

        sec_block = content[sec_start:strict_start]
        strict_block = content[strict_start:gzip_start]

        self.assertIn("stsSeconds: 31536000", sec_block)
        self.assertNotIn("forceSTSHeader", sec_block)
        self.assertNotIn("stsIncludeSubdomains", sec_block)
        self.assertNotIn("stsPreload", sec_block)
        self.assertNotIn("frameDeny", sec_block)
        self.assertNotIn('Server: "" # prevent version disclosure\n          X-Powered-By: "" # prevent version disclosure\n          X-Forwarded-Proto', sec_block)

        self.assertIn("stsSeconds: 63072000", strict_block)
        self.assertIn("stsIncludeSubdomains: true", strict_block)
        self.assertIn("stsPreload: true", strict_block)


if __name__ == "__main__":
    unittest.main()
