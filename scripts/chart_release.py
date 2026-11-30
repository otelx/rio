#!/usr/bin/env python3
"""Check chart publication authority before any registry authentication."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[1]


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def check_source(env, chart, run=command):
    if (
        env.get("GITHUB_REPOSITORY"),
        env.get("GITHUB_REF_TYPE"),
        env.get("GITHUB_EVENT_NAME"),
    ) != ("otelx/rio", "tag", "push"):
        raise ValueError("Chart publication requires a tag push in otelx/rio")
    version = chart["version"]
    number = r"(?:0|[1-9][0-9]*)"
    identifier = r"[0-9A-Za-z-]+"
    pattern = rf"{number}\.{number}\.{number}(?:-({identifier}(?:\.{identifier})*))?(?:\+({identifier}(?:\.{identifier})*))?"
    match = re.fullmatch(pattern, version)
    if not match or (
        match[1]
        and any(p.isdigit() and len(p) > 1 and p[0] == "0" for p in match[1].split("."))
    ):
        raise ValueError("Expected a SemVer chart version")
    if env.get("GITHUB_REF_NAME") != "chart-v" + version:
        raise ValueError("Chart version must match chart-vVERSION tag")
    commit = env.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Expected exact source commit")
    run(
        "git",
        "fetch",
        "--no-tags",
        "https://github.com/otelx/rio.git",
        "+refs/heads/main:refs/rio-chart/main",
        f"+refs/tags/chart-v{version}:refs/rio-chart/tag",
    )
    if (
        run("git", "rev-parse", "HEAD") != commit
        or run("git", "rev-parse", "refs/rio-chart/tag^{commit}") != commit
    ):
        raise ValueError("Checkout and tag must match the workflow commit")
    run("git", "merge-base", "--is-ancestor", commit, "refs/rio-chart/main")
    pulls = json.loads(
        run(
            "gh",
            "api",
            f"repos/otelx/rio/commits/{commit}/pulls",
            "--paginate",
            "--slurp",
        )
    )
    if not any(
        p.get("merged_at")
        and p["base"]["ref"] == "main"
        and p["base"]["repo"]["full_name"] == "otelx/rio"
        and p["merge_commit_sha"] == commit
        for page in pulls
        for p in page
    ):
        raise ValueError("Source must be the exact result of a merged PR to main")
    runs = json.loads(
        run(
            "gh",
            "api",
            "--method",
            "GET",
            "repos/otelx/rio/actions/workflows/ci.yml/runs",
            "-f",
            "branch=main",
            "-f",
            "event=push",
            "-f",
            "head_sha=" + commit,
            "-f",
            "status=completed",
        )
    )
    if not any(
        r["conclusion"] == "success" and r["head_sha"] == commit
        for r in runs["workflow_runs"]
    ):
        raise ValueError("Exact source commit must pass CI on main")
    return version


def check_images(chart, values, run=command):
    for image in (values["image"], values["policy"]["image"]):
        if (
            image["tag"] != ("v" + str(chart["appVersion"])).replace("+", "_")
            or image["digest"]
        ):
            raise ValueError(
                "Release defaults must select the matching appVersion image tags"
            )
        run("docker", "manifest", "inspect", image["repository"] + ":" + image["tag"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--github-output", action="store_true")
    args = parser.parse_args()
    chart = yaml.safe_load((ROOT / "charts/rio/Chart.yaml").read_text())
    values = yaml.safe_load((ROOT / "charts/rio/values.yaml").read_text())
    version = check_source(os.environ, chart)
    check_images(chart, values)
    if args.github_output:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("oci_version=" + version.replace("+", "_") + "\n")
    print("Verified chart source and published application defaults: " + version)


if __name__ == "__main__":
    main()
