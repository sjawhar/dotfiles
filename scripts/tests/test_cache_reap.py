"""devbox/cache-reap --dry-run on a scratch HOME: which Bazel output bases and CodeGraph indexes it would remove.

A base whose workspace exists stays and one whose workspace is gone goes; a base whose lock a Bazel command
holds stays (this test process holds the fcntl lock; the run is another process). An index read yesterday
stays where the filesystem records reads, and one untouched for ten days goes.
"""

import fcntl
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import final, override

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "cache-reap"
TEN_DAYS_AGO = time.time() - 10 * 86400


@final
class CacheReap(unittest.TestCase):
    home: Path = Path()

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def reap(self) -> str:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "USER": "cache-reap-test-user"}
        r = subprocess.run(["python3", str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True,
                           timeout=300, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def base(self, name: str, workspace: Path) -> Path:
        base = self.home / ".cache" / "bazel" / "_bazel_cache-reap-test-user" / (name * 32)
        base.mkdir(parents=True)
        _ = (base / "DO_NOT_BUILD_HERE").write_text(str(workspace), encoding="utf-8")
        return base

    def test_a_base_whose_workspace_exists_stays(self) -> None:
        (self.home / "here").mkdir()
        here = self.base("a", self.home / "here")
        gone = self.base("b", self.home / "gone")
        out = self.reap()
        self.assertNotIn(str(here), out)
        self.assertIn(f"would remove {gone}: ", out)

    def test_a_base_in_use_stays(self) -> None:
        base = self.base("c", self.home / "gone")
        with open(base / "lock", "a") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX)
            self.assertNotIn(str(base), self.reap())

    def test_an_index_read_yesterday_stays(self) -> None:
        read, idle = (self.home / "src" / name / ".codegraph" for name in ("read", "idle"))
        for index in (read, idle):
            index.mkdir(parents=True)
            _ = (index / "codegraph.db").write_bytes(b"x" * 4096)
            for p in (index / "codegraph.db", index):
                os.utime(p, (TEN_DAYS_AGO, TEN_DAYS_AGO))
        os.utime(read / "codegraph.db", (time.time() - 86400, TEN_DAYS_AGO))
        out = self.reap()
        self.assertIn(f"would remove {idle}: ", out)
        if not os.statvfs(self.home).f_flag & os.ST_NOATIME:
            self.assertNotIn(str(read), out)


if __name__ == "__main__":
    _ = unittest.main()
