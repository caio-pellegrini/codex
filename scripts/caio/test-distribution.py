#!/usr/bin/env python3
"""Regression tests for installing, verifying and rolling back releases."""
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
import unittest

UPDATE = Path(__file__).with_name("codex-update")
TARGET = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}[platform.system(), platform.machine()]
TAG = "caio-v0.177.4-r1"
SECOND = "caio-v0.177.4-r2"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Distribution(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.installation = self.root / "installation"
        self.links = self.root / "bin"
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.official = self.root / "official"
        self.official.write_text("#!/bin/sh\necho codex-cli 0.177.3\n")
        self.official.chmod(0o755)
        self.invoke("original", self.official)

    def invoke(self, *args, check=True):
        return subprocess.run(
            [sys.executable, UPDATE, "--root", self.installation, "--bin-dir", self.links, *args],
            check=check, capture_output=True, text=True,
        )

    def make_package(self, tag, *, traversal=False):
        source = self.root / "source" / tag
        executable = source / "bin/codex"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\necho codex-cli 0.177.4\n")
        executable.chmod(0o755)
        (source / "codex-package.json").write_text(json.dumps({"version": "0.177.4", "target": TARGET}))
        (source / "codex-build.json").write_text(json.dumps({
            "tag": tag, "commit": "a" * 40, "binary_sha256": digest(executable),
        }))
        filename = self.assets / f"codex-{tag}-{TARGET}.tar.gz"
        with tarfile.open(filename, "w:gz") as bundle:
            for member in source.iterdir():
                bundle.add(member, arcname=member.name)
            if traversal:
                bundle.add(executable, arcname="bin/../../escaped")
        (self.assets / "SHA256SUMS").write_text(f"{digest(filename)}  {filename.name}\n")
        return filename

    def test_stage_keeps_current_link_and_rollback_restores_versions(self):
        self.links.joinpath("codex").symlink_to(self.official)
        self.make_package(TAG)
        first = Path(self.invoke("stage", TAG, "--from-dir", self.assets).stdout.strip())
        self.assertEqual(self.links.joinpath("codex").resolve(), self.official)
        self.invoke("activate", TAG)
        self.assertEqual(self.links.joinpath("codex").resolve(), first)
        self.make_package(SECOND)
        second = Path(self.invoke("update", SECOND, "--from-dir", self.assets).stdout.strip())
        self.assertEqual(self.links.joinpath("codex").resolve(), second)
        self.invoke("rollback")
        self.assertEqual(self.links.joinpath("codex").resolve(), first)
        self.invoke("rollback")
        self.assertEqual(self.links.joinpath("codex").resolve(), self.official)
        self.assertEqual(self.links.joinpath("codex-original").resolve(), self.official)

    def test_integrity_failure_and_archive_validation(self):
        package = self.make_package(TAG)
        with package.open("ab") as stream:
            stream.write(b"unexpected")
        result = self.invoke("stage", TAG, "--from-dir", self.assets, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum", result.stderr)
        self.assertFalse(self.installation.joinpath("versions", TAG).exists())
        self.make_package(SECOND, traversal=True)
        result = self.invoke("stage", SECOND, "--from-dir", self.assets, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.installation.joinpath("versions", SECOND).exists())

    def test_preserves_user_executable_and_rejects_modified_installation(self):
        self.make_package(TAG)
        installed = Path(self.invoke("stage", TAG, "--from-dir", self.assets).stdout.strip())
        link = self.links / "codex"
        link.write_bytes(b"user file")
        result = self.invoke("activate", TAG, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(link.read_bytes(), b"user file")
        installed.write_text("#!/bin/sh\necho codex-cli 0.177.4\n# modified\n")
        result = self.invoke("activate", TAG, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum", result.stderr)


if __name__ == "__main__":
    unittest.main()
