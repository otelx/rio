#!/usr/bin/env python3
"""Verify Helm against Git-pinned release signatures, including cached tools."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def select_pin(major, system=None, machine=None):
    system = (system or platform.system()).lower()
    machine = machine or platform.machine()
    architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    target = f"{system}-{architecture}"
    pins = json.loads((ROOT / ".github/helm-tools.json").read_text())["releases"]
    matches = [p for p in pins if p["major"] == major and p["platform"] == target]
    if len(matches) != 1:
        raise ValueError(f"Expected one Helm {major} pin for {target}")
    pin = matches[0]
    if (
        target not in ("linux-amd64", "linux-arm64")
        or not re.fullmatch(rf"v{major}\.\d+\.\d+", pin["version"])
        or not re.fullmatch(r"[a-f0-9]{64}", pin["signatureSha256"])
    ):
        raise ValueError("Invalid Helm tool pin")
    return pin


def fetch(url, destination, limit):
    with urllib.request.urlopen(url, timeout=60) as response, destination.open(
        "wb"
    ) as out:
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise ValueError("Helm download exceeds size limit")
            out.write(chunk)


def verify_signature_pin(pin, signature):
    if hashlib.sha256(signature.read_bytes()).hexdigest() != pin["signatureSha256"]:
        raise ValueError("Helm release signature does not match the Git pin")


def verify_archive(pin, archive, signature, directory):
    # The signature is itself pinned in Git. Even compromise of the download
    # host and its checksum response cannot replace the accepted artifact.
    verify_signature_pin(pin, signature)
    keyring = directory / "release-key.gpg"
    subprocess.run(
        [
            "gpg",
            "--no-options",
            "--homedir",
            str(directory),
            "--batch",
            "--dearmor",
            "--output",
            str(keyring),
            str(ROOT / ".github/helm-release-key.asc"),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "gpgv",
            "--homedir",
            str(directory),
            "--keyring",
            str(keyring),
            str(signature),
            str(archive),
        ],
        check=True,
        capture_output=True,
    )


def archive_binary(archive, target):
    # Read just the expected regular file; never extract archive paths to disk.
    with tarfile.open(archive) as package:
        member = package.getmember(target + "/helm")
        if not member.isfile() or not 0 < member.size <= 256 * 1024 * 1024:
            raise ValueError("Invalid Helm executable in archive")
        with package.extractfile(member) as source:
            return source.read()


def verify_installed(binary, expected):
    if (
        hashlib.sha256(binary.read_bytes()).digest()
        != hashlib.sha256(expected).digest()
    ):
        raise ValueError("Installed Helm executable differs from the pinned release")


def provision(major, destination=None, installed=None):
    pin = select_pin(major)
    filename = f"helm-{pin['version']}-{pin['platform']}.tar.gz"
    for tool in ("gpg", "gpgv"):
        if not shutil.which(tool):
            raise ValueError(f"{tool} is required for Helm release verification")
    with tempfile.TemporaryDirectory(prefix="rio-helm-") as temporary:
        directory = Path(temporary)
        signature = directory / "release.asc"
        archive = directory / "release.tar.gz"
        fetch(
            f"https://github.com/helm/helm/releases/download/{pin['version']}/{filename}.asc",
            signature,
            64 * 1024,
        )
        verify_signature_pin(pin, signature)
        fetch(f"https://get.helm.sh/{filename}", archive, 128 * 1024 * 1024)
        verify_archive(pin, archive, signature, directory)
        expected = archive_binary(archive, pin["platform"])
        if destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=destination.parent, delete=False
            ) as out:
                staged = Path(out.name)
            try:
                staged.write_bytes(expected)
                staged.chmod(0o755)
                os.replace(staged, destination)
            finally:
                staged.unlink(missing_ok=True)
        else:
            binary = installed or shutil.which("helm")
            if not binary:
                raise ValueError("Helm executable not found")
            verify_installed(Path(binary), expected)
    print(
        f"Verified Helm {pin['version']} for {pin['platform']} against its Git-pinned signature"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("major", type=int, choices=(3, 4))
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--install", type=Path, help="Install the verified binary at this path"
    )
    target.add_argument(
        "--binary", type=Path, help="Verify this existing binary instead of PATH's helm"
    )
    args = parser.parse_args()
    provision(args.major, args.install, args.binary)


if __name__ == "__main__":
    main()
