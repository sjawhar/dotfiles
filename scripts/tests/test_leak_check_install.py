#!/usr/bin/env python3
"""devbox/leak-check-install --check passes only when the home copy holds every file of the pinned tag's home
manifest, each matching its checksum line, and the pointer names the copy's launcher. The script runs from a
scratch copy beside a pin of fixture files, with a HOME of its own."""
from __future__ import annotations

import fcntl
import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

DOTFILES = Path(__file__).resolve().parents[2]
HOME_FILES = ("public-leak-check.sh", "public_leak_check.py", "README.md", "must-pass-lines.txt", "gitleaks.toml")


class LeakCheckInstallCheck(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    home: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    copy: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    script: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    pointer: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.copy = self.home / ".local" / "share" / "public-leak-check"
        self.copy.mkdir(parents=True)
        lines: list[str] = []
        for name in (*HOME_FILES, "leak-check-tests.py"):
            data = f"fixture {name}\n".encode()
            if name != "leak-check-tests.py":
                _ = (self.copy / name).write_bytes(data)
            lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
        devbox = self.root / "devbox"
        devbox.mkdir()
        _ = shutil.copy2(DOTFILES / "devbox" / "leak-check-install", devbox / "leak-check-install")
        sums = "\n".join(lines)
        pin = (f"LEAK_CHECK_TAG=leak-check-v1\nLEAK_CHECK_PREV=leak-check-v0\nLEAK_CHECK_COMMIT={'0' * 40}\n"
               + f"LEAK_CHECK_HOME_FILES='{' '.join(HOME_FILES)}'\nLEAK_CHECK_SHA256='{sums}'\n")
        _ = (devbox / "leak-check-tag.env").write_text(pin, encoding="utf-8")
        self.script = devbox / "leak-check-install"
        pointer = self.home / ".config" / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        _ = pointer.write_text(f"{self.copy / 'public-leak-check.sh'}\n", encoding="utf-8")
        self.pointer = pointer

    def install(self, parent: Path) -> subprocess.CompletedProcess[str]:
        """A run of the installer whose agent-infra clone has no remote: it stops at the fetch."""
        clone = self.root / "agent-infra"
        _ = subprocess.run(["git", "init", "-q", str(clone)], check=True)
        return subprocess.run([str(self.script)], capture_output=True, text=True, check=False, timeout=60,
                              env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", "AGENT_INFRA": str(clone),
                                   "LEAK_CHECK_PARENT": str(parent), "GIT_CONFIG_NOSYSTEM": "1"})

    def test_a_new_record_is_started_under_the_lock(self) -> None:
        (self.copy / "gitleaks.toml").unlink()  # the home copy does not hold the tag, so the run installs
        record = self.root / "durable" / "leak-check" / ".editor-slot" / "holder"
        record.parent.mkdir(parents=True)
        record.touch()
        with record.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            blocked = self.install(self.root / "durable")
            fcntl.flock(held, fcntl.LOCK_UN)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("another run of devbox/leak-check-install holds", blocked.stderr)
        self.assertEqual(record.read_text(encoding="utf-8"), "", "a run that did not hold the lock wrote the record")
        result = self.install(self.root / "durable")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot fetch", result.stderr)
        lines = record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"^STARTED .* a new install record; slot FREE$")

    def test_a_child_left_running_does_not_keep_the_lock(self) -> None:
        """git can leave a background process (maintenance) that inherits the run's descriptors."""
        (self.copy / "gitleaks.toml").unlink()
        fake = self.root / "bin" / "git"
        fake.parent.mkdir()
        _ = fake.write_text('#!/bin/bash\n(sleep 30 < /dev/null > /dev/null 2>&1 &)\nexec /usr/bin/git "$@"\n', encoding="utf-8")
        fake.chmod(0o755)
        clone = self.root / "agent-infra"
        _ = subprocess.run(["git", "init", "-q", str(clone)], check=True)
        env = {"HOME": str(self.home), "PATH": f"{fake.parent}:/usr/bin:/bin", "AGENT_INFRA": str(clone),
               "LEAK_CHECK_PARENT": str(self.root / "durable"), "GIT_CONFIG_NOSYSTEM": "1"}
        runs = [subprocess.run([str(self.script)], capture_output=True, text=True, check=False, timeout=60, env=env)
                for _ in range(2)]
        for result in runs:
            self.assertEqual(result.returncode, 1)
            self.assertIn("cannot fetch", result.stderr)
            self.assertNotIn("another run", result.stderr)

    def test_a_run_without_its_own_shared_root_refuses_the_real_one(self) -> None:
        (self.copy / "gitleaks.toml").unlink()  # the home copy does not hold the tag, so the run would install
        # Whatever the script does, an `id` that names no user puts its default root where this user cannot write.
        fake = self.root / "bin" / "id"
        fake.parent.mkdir()
        _ = fake.write_text('#!/bin/bash\n[[ "$*" == -un ]] && { echo leak-check-test-nobody; exit 0; }\nexec /usr/bin/id "$@"\n',
                            encoding="utf-8")
        fake.chmod(0o755)
        real = Path("/mnt/durable/leak-check-test-nobody")
        result = subprocess.run([str(self.script)], capture_output=True, text=True, check=False, timeout=60,
                                env={"HOME": str(self.home), "PATH": f"{fake.parent}:/usr/bin:/bin",
                                     "AGENT_INFRA": str(self.root / "no-clone")})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"refuses the real shared root {real}: set LEAK_CHECK_PARENT", result.stderr)
        self.assertFalse(real.exists())

    def check(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.script), "--check"], capture_output=True, text=True, check=False, timeout=60,
                              env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"})

    def test_the_whole_manifest_passes(self) -> None:
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("leak-check-v1", result.stdout)

    def test_a_missing_or_changed_home_file_fails(self) -> None:
        for name in HOME_FILES:
            with self.subTest(file=name):
                path = self.copy / name
                data = path.read_bytes()
                path.unlink()
                missing = self.check()
                _ = path.write_bytes(data + b"changed\n")
                changed = self.check()
                _ = path.write_bytes(data)
                self.assertEqual((missing.returncode, changed.returncode), (1, 1), missing.stderr + changed.stderr)
                self.assertIn("does not hold leak-check-v1", missing.stderr)
        self.assertEqual(self.check().returncode, 0)

    def test_a_pointer_that_names_another_file_fails(self) -> None:
        _ = self.pointer.write_text("/somewhere/else/public-leak-check.sh\n", encoding="utf-8")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not name", result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
