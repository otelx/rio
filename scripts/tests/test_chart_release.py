"""Exercise the workflow's release checks without registry writes or network."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(yaml, "PyYAML required")
class ChartReleaseTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/charts.yml").read_text())
        self.script = next(
            step["run"]
            for step in workflow["jobs"]["validate"]["steps"]
            if step.get("id") == "release"
        )
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.chart_dir = self.root / "charts/rio"
        self.chart_dir.mkdir(parents=True)
        self.chart = {"version": "0.1.0", "appVersion": "0.1.0"}
        self.values = {
            "image": {"repository": "example/operator", "tag": "v0.1.0", "digest": ""},
            "policy": {
                "image": {
                    "repository": "example/payload",
                    "tag": "v0.1.0",
                    "digest": "",
                }
            },
        }
        self.output = self.root / "outputs"
        self.calls = self.root / "calls"
        docker = self.root / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['DOCKER_CALLS'], 'a') as log:\n"
            "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "sys.exit(int(os.environ.get('DOCKER_EXIT', '0')))\n"
        )
        docker.chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            GITHUB_REF_NAME="chart-v0.1.0",
            GITHUB_OUTPUT=str(self.output),
            DOCKER_CALLS=str(self.calls),
            DOCKER_EXIT="0",
        )

    def run_checks(self, succeeds=True):
        (self.chart_dir / "Chart.yaml").write_text(yaml.safe_dump(self.chart))
        (self.chart_dir / "values.yaml").write_text(yaml.safe_dump(self.values))
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail"],
            input=self.script,
            text=True,
            cwd=self.root,
            env=self.env,
            capture_output=True,
        )
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.output.exists())
        return result

    def test_matching_release_checks_both_images(self):
        self.run_checks()
        self.assertEqual(self.output.read_text(), "oci_version=0.1.0\n")
        self.assertEqual(
            [json.loads(line) for line in self.calls.read_text().splitlines()],
            [
                ["manifest", "inspect", "example/operator:v0.1.0"],
                ["manifest", "inspect", "example/payload:v0.1.0"],
            ],
        )

    def test_wrong_tag_fails_before_registry_access(self):
        self.env["GITHUB_REF_NAME"] = "chart-v0.2.0"
        self.run_checks(succeeds=False)
        self.assertFalse(self.calls.exists())

    def test_mismatched_or_digest_selected_images_fail(self):
        for key, value in (("tag", "v0.0.1"), ("digest", "sha256:" + "a" * 64)):
            for image in (self.values["image"], self.values["policy"]["image"]):
                with self.subTest(key=key, repository=image["repository"]):
                    previous = image[key]
                    image[key] = value
                    self.run_checks(succeeds=False)
                    image[key] = previous

    def test_registry_failure_prevents_output(self):
        self.env["DOCKER_EXIT"] = "1"
        self.run_checks(succeeds=False)

    def test_chart_only_release_retains_application_version(self):
        self.chart["version"] = "0.1.1"
        self.env["GITHUB_REF_NAME"] = "chart-v0.1.1"
        self.run_checks()
        self.assertEqual(self.output.read_text(), "oci_version=0.1.1\n")

    def test_build_metadata_is_normalized_for_oci(self):
        self.chart["version"] = "0.1.0+build.2"
        self.env["GITHUB_REF_NAME"] = "chart-v0.1.0+build.2"
        self.run_checks()
        self.assertEqual(self.output.read_text(), "oci_version=0.1.0_build.2\n")
