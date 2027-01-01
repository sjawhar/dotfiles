#!/usr/bin/env python3
"""forward/omp-browser-relay runs the omp of its own pin, not the omp that `omp` on PATH names.

The dotfiles' mise.toml puts ~/.dotfiles/shims ahead of every tool's bin directory (`[env] _.path`), so under
`mise exec <tool> -- omp` the word `omp` is shims/omp, which launches the omp that mise.toml pins for the OS
(omp 19 on Linux) and not the relay's omp 18. The stand-in mise here does the same: its `exec` puts the shims
first. Each case runs the relay script with a shims/omp and a relay omp that both log, and checks that only the
relay omp ran.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RELAY = REPO / "forward" / "omp-browser-relay"
MISE = """#!/bin/bash
case "$1" in
    where) echo "$RELAY_OMP_DIR" ;;
    exec) shift 2; [ "$1" = -- ] && shift; PATH="$SHIMS:$RELAY_OMP_DIR/bin:$PATH" exec "$@" ;;
    *) echo "unexpected mise arguments: $*" >&2; exit 2 ;;
esac
"""


def executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class OmpBrowserRelay(unittest.TestCase):
    root: Path
    log: Path
    env: dict[str, str]

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "omp.log"
        dotfiles, shims, relay = self.root / "dotfiles", self.root / "dotfiles" / "shims", self.root / "relay-omp"
        executable(dotfiles / "bin" / "mise", MISE)
        executable(shims / "omp", f'#!/bin/bash\necho "shim $*" >> "{self.log}"\n')
        executable(relay / "bin" / "omp", f'#!/bin/bash\necho "relay $*" >> "{self.log}"\n')
        (self.root / "home").mkdir()
        self.env = {"HOME": str(self.root / "home"), "DOTFILES_DIR": str(dotfiles), "SHIMS": str(shims),
                    "RELAY_OMP_DIR": str(relay), "PATH": f"{shims}:/usr/bin:/bin"}

    def relay(self, *args: str) -> list[str]:
        if self.log.exists():
            self.log.unlink()
        done = subprocess.run([str(RELAY), *args], env=self.env, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_install_runs_the_relay_s_own_omp(self) -> None:
        extension = self.root / "home" / ".omp" / "browser-relay" / "extension"
        self.assertEqual(self.relay("install"), [f"relay browser-relay install --dir {extension}"])

    def test_the_service_runs_the_relay_s_own_omp(self) -> None:
        self.assertEqual(self.relay(), ["relay browser-relay --port 9224"])

    def test_a_pin_without_an_omp_stops_with_an_error(self) -> None:
        (self.root / "relay-omp" / "bin" / "omp").unlink()
        done = subprocess.run([str(RELAY)], env=self.env, capture_output=True, text=True, timeout=30, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("has no bin/omp", done.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
