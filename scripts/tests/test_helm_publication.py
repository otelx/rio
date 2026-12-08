"""Publication privilege boundaries and validated package handoff."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]


class HelmPublicationTests(unittest.TestCase):
    @unittest.skipUnless(yaml, "PyYAML required")
    def test_publisher_has_no_validation_dependencies(self):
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
                        (
                            "actions/checkout@",
                            "actions/download-artifact@",
                            "azure/setup-helm@",
                        )
                    )
                )
            if step.get("uses", "").startswith("azure/setup-helm@"):
                self.assertRegex(step["uses"], r"@[a-f0-9]{40}$")
                self.assertEqual(step["with"]["checksum-policy"], "required")
                self.assertEqual(step["with"]["token"], "")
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
