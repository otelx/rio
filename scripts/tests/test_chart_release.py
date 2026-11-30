"""Chart publication boundaries, without registry writes or network access."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(yaml, "PyYAML required")
class ChartReleaseTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "chart_release", ROOT / "scripts/chart_release.py"
        )
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.sha = "a" * 40
        self.env = {
            "GITHUB_REPOSITORY": "otelx/rio",
            "GITHUB_REF_TYPE": "tag",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF_NAME": "chart-v0.1.0",
            "GITHUB_SHA": self.sha,
        }
        self.pull = {
            "merged_at": "2026-01-01",
            "base": {"ref": "main", "repo": {"full_name": "otelx/rio"}},
            "merge_commit_sha": self.sha,
        }
        self.runs = [{"conclusion": "success", "head_sha": self.sha}]

    def run_command(self, *args):
        if args[:2] == ("git", "rev-parse"):
            return self.sha
        if args[0] == "gh" and "pulls" in args[2]:
            return json.dumps([[self.pull]])
        if args[0] == "gh":
            return json.dumps({"workflow_runs": self.runs})
        return ""

    def check(self, **env):
        return self.module.check_source(
            dict(self.env, **env), {"version": "0.1.0"}, self.run_command
        )

    def test_reviewed_validated_tag(self):
        self.assertEqual(self.check(), "0.1.0")

    def test_wrong_repository_event_or_tag(self):
        for env in (
            {"GITHUB_REPOSITORY": "other/rio"},
            {"GITHUB_EVENT_NAME": "workflow_dispatch"},
            {"GITHUB_REF_NAME": "v0.1.0"},
            {"GITHUB_SHA": "short"},
        ):
            with self.assertRaises(ValueError):
                self.check(**env)

    def test_associated_unmerged_or_different_merge_commit(self):
        for patch in (
            {"merged_at": None},
            {"merge_commit_sha": "b" * 40},
            {"base": {"ref": "other", "repo": {"full_name": "otelx/rio"}}},
        ):
            original = dict(self.pull)
            self.pull.update(patch)
            with self.assertRaises(ValueError):
                self.check()
            self.pull = original

    def test_failed_or_different_source_ci(self):
        for runs in (
            [],
            [{"conclusion": "failure", "head_sha": self.sha}],
            [{"conclusion": "success", "head_sha": "b" * 40}],
        ):
            self.runs = runs
            with self.assertRaises(ValueError):
                self.check()

    def test_chart_semver(self):
        for version in ("0.1.0-alpha.1", "1.2.3+build.2"):
            env = dict(self.env, GITHUB_REF_NAME="chart-v" + version)
            self.assertEqual(
                self.module.check_source(env, {"version": version}, self.run_command),
                version,
            )
        for version in ("0.01.0", "0.1.0-alpha.01", "0.1.0+", "1.0.0-"):
            with self.assertRaises(ValueError):
                self.module.check_source(
                    self.env, {"version": version}, self.run_command
                )

    def test_mismatched_checkout_or_unmerged_history(self):
        def other_checkout(*args):
            if args[:2] == ("git", "rev-parse"):
                return "b" * 40
            return self.run_command(*args)

        with self.assertRaises(ValueError):
            self.module.check_source(self.env, {"version": "0.1.0"}, other_checkout)

        def side_branch(*args):
            if args[:2] == ("git", "merge-base"):
                raise RuntimeError("not an ancestor of main")
            return self.run_command(*args)

        with self.assertRaises(RuntimeError):
            self.module.check_source(self.env, {"version": "0.1.0"}, side_branch)

    def test_registry_failure_blocks_release(self):
        image = {"repository": "example/operator", "tag": "v0.1.0", "digest": ""}

        def denied(*args):
            raise RuntimeError("registry unavailable")

        with self.assertRaises(RuntimeError):
            self.module.check_images(
                {"appVersion": "0.1.0"},
                {"image": image, "policy": {"image": image}},
                denied,
            )

    def test_outputs_are_emitted_only_after_source_and_image_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            with (
                patch("sys.argv", ["chart_release.py", "--github-output"]),
                patch.dict(os.environ, GITHUB_OUTPUT=str(output)),
                patch.object(self.module, "check_source", return_value="0.1.0+build.2"),
                patch.object(
                    self.module,
                    "check_images",
                    side_effect=ValueError("missing images"),
                ) as images,
            ):
                with self.assertRaises(ValueError):
                    self.module.main()
                self.assertFalse(output.exists())
                images.side_effect = None
                self.module.main()
            self.assertEqual(output.read_text(), "oci_version=0.1.0_build.2\n")
