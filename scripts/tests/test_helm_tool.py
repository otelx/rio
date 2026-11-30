"""Fail-closed tool verification and publication privilege boundaries."""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "helm_tool", ROOT / "scripts/helm_tool.py"
)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class HelmToolTests(unittest.TestCase):
    def test_supported_pins_and_unknown_platform(self):
        for major in (3, 4):
            for architecture in ("x86_64", "aarch64"):
                pin = tool.select_pin(major, "Linux", architecture)
                self.assertTrue(pin["version"].startswith(f"v{major}."))
        with self.assertRaises(ValueError):
            tool.select_pin(3, "Linux", "riscv64")

    def test_unreviewed_signature_fails_before_gpg(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            signature = path / "release.asc"
            signature.write_bytes(b"replaced release signature")
            with patch.object(tool.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "Git pin"):
                    tool.verify_archive(
                        {"signatureSha256": "0" * 64}, path / "missing", signature, path
                    )
                run.assert_not_called()

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgv"), "GnuPG required")
    def test_invalid_archive_signature_blocks_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            signature = path / "release.asc"
            signature.write_bytes(b"signature")
            archive = path / "archive"
            archive.write_bytes(b"untrusted archive")
            pin = {
                "signatureSha256": hashlib.sha256(signature.read_bytes()).hexdigest()
            }
            with self.assertRaises(subprocess.CalledProcessError):
                tool.verify_archive(pin, archive, signature, path)

    def test_only_regular_executable_is_read(self):
        for kind in (tarfile.REGTYPE, tarfile.SYMTYPE):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "helm.tar.gz"
                with tarfile.open(archive, "w:gz") as package:
                    member = tarfile.TarInfo("linux-amd64/helm")
                    member.type = kind
                    member.linkname = "../../outside" if kind == tarfile.SYMTYPE else ""
                    member.size = 4 if kind == tarfile.REGTYPE else 0
                    package.addfile(
                        member, io.BytesIO(b"helm") if member.size else None
                    )
                if kind == tarfile.REGTYPE:
                    self.assertEqual(
                        tool.archive_binary(archive, "linux-amd64"), b"helm"
                    )
                else:
                    with self.assertRaisesRegex(ValueError, "Invalid Helm executable"):
                        tool.archive_binary(archive, "linux-amd64")

    def test_poisoned_cache_is_rejected_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "helm"
            binary.write_bytes(b"malicious cached executable")
            with patch.object(tool.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "differs"):
                    tool.verify_installed(binary, b"verified release executable")
                run.assert_not_called()

    @unittest.skipUnless(yaml, "PyYAML required")
    def test_setup_versions_and_signature_pins_stay_together(self):
        pins = json.loads((ROOT / ".github/helm-tools.json").read_text())["releases"]
        expected = {
            major: {p["version"] for p in pins if p["major"] == major}
            for major in (3, 4)
        }
        self.assertTrue(all(len(versions) == 1 for versions in expected.values()))
        for name in ("ci.yml", "charts.yml"):
            workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
            for job in workflow["jobs"].values():
                for step in job.get("steps", []):
                    if step.get("uses", "").startswith("azure/setup-helm@"):
                        version = step["with"]["version"]
                        self.assertIn(version, expected[int(version[1])])
                        self.assertEqual(step["with"]["checksum-policy"], "required")

    @unittest.skipUnless(yaml, "PyYAML required")
    def test_publisher_has_no_validation_or_setup_actions(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/charts.yml").read_text())
        jobs = workflow["jobs"]
        self.assertNotIn("packages", jobs["validate"]["permissions"])
        publisher = jobs["publish"]
        self.assertEqual(publisher["needs"], "validate")
        self.assertEqual(
            publisher["permissions"], {"contents": "read", "packages": "write"}
        )
        self.assertIn("github.event_name == 'push'", publisher["if"])
        for step in publisher["steps"]:
            if "uses" in step:
                self.assertTrue(
                    step["uses"].startswith(
                        ("actions/checkout@", "actions/download-artifact@")
                    )
                )
            self.assertNotIn("pip install", step.get("run", ""))
            self.assertNotIn("make ", step.get("run", ""))
        download = next(
            s
            for s in publisher["steps"]
            if s.get("uses", "").startswith("actions/download-artifact@")
        )
        self.assertEqual(
            download["with"]["artifact-ids"],
            "${{ needs.validate.outputs.artifact_id }}",
        )

    @unittest.skipUnless(yaml, "PyYAML required")
    def test_package_handoff_rejects_tampering(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/charts.yml").read_text())
        script = next(
            s["run"]
            for s in workflow["jobs"]["publish"]["steps"]
            if s.get("name") == "Verify the package handoff"
        )
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / ".artifacts/chart-publication/rio.tgz"
            package.parent.mkdir(parents=True)
            package.write_bytes(b"validated chart")
            env = dict(
                os.environ,
                EXPECTED_SHA256=hashlib.sha256(package.read_bytes()).hexdigest(),
            )
            result = subprocess.run(
                ["bash", "-c", script], cwd=directory, env=env, capture_output=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            package.write_bytes(b"replaced chart")
            result = subprocess.run(
                ["bash", "-c", script], cwd=directory, env=env, capture_output=True
            )
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
