#!/usr/bin/env python3
"""The box network is created with a fixed subnet.

agent-infra's SSH monitor exempts box-to-host logins by the network's CIDR (monitoring/Pulumi.prod.yaml,
sshTrustedCidrs: 172.25.0.0/24). A network created without --subnet takes whatever range Docker picks,
so a recreated network could leave that exemption pointing at the wrong addresses.

Technique, as test_agentbox_dirs.py: source scripts/agentbox (its source guard runs nothing) with a
`docker` stub first on PATH that records each call, and run ensure_network.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"

DOCKER_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >>"$STUB_CALLS"
case "$1 $2" in
  "network inspect")
    [[ -e "$STUB_CREATED" ]] || exit 1
    case "$*" in
      *Gateway*) echo 172.25.0.1 ;;
      *Subnet*) echo 172.25.0.0/24 ;;
    esac ;;
  "network create") : >"$STUB_CREATED" ;;
  inspect*) exit 1 ;;
esac
exit 0
"""


class BoxNetwork(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        stubs = self.root / "bin"
        stubs.mkdir()
        docker = stubs / "docker"
        docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        self.calls = self.root / "calls"
        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(self.root),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "STUB_CALLS": str(self.calls),
            "STUB_CREATED": str(self.root / "created"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_a_missing_network_is_created_with_the_monitored_subnet(self) -> None:
        done = subprocess.run(
            ["bash", "-c", 'source "$1"; ensure_network; echo "$NETWORK_SUBNET $NETWORK_GATEWAY"',
             "bash", str(AGENTBOX)],
            env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        creates = [line for line in self.calls.read_text().splitlines() if line.startswith("network create")]
        self.assertEqual(creates, ["network create --subnet 172.25.0.0/24 --gateway 172.25.0.1 agentbox"])
        self.assertEqual(done.stdout.split()[-2:], ["172.25.0.0/24", "172.25.0.1"])

    def test_an_existing_network_is_not_created_again(self) -> None:
        (self.root / "created").touch()
        done = subprocess.run(
            ["bash", "-c", 'source "$1"; ensure_network', "bash", str(AGENTBOX)],
            env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("network create", self.calls.read_text())


if __name__ == "__main__":
    unittest.main()
