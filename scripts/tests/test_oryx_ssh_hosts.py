#!/usr/bin/env python3
"""The laptop's Cloudflare SSH hosts.

oryx's host-key alias comes from the private overlay's ssh/config, which laptop/ssh-config Includes
before its Host blocks; the cases give it a fixture in its place.
"""

from __future__ import annotations

import ipaddress
import os
import pwd
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


DOTFILES = Path(__file__).resolve().parents[2]
SSH = Path("/usr/bin/ssh")
SSH_CONFIG = DOTFILES / "laptop" / "ssh-config"
YUBIKEY_KEY = "~/.ssh/id_ed25519_sk_oryx_sami"
OVERLAY_INCLUDE = "Include ~/.dotfiles/.secrets/dotfiles/ssh/config\n"
OVERLAY_ALIAS = "oryx.example.ts.net"


def host_words() -> list[str]:
    return [
        word
        for line in SSH_CONFIG.read_text(encoding="utf-8").splitlines()
        if line.startswith("Host ")
        for word in line.split()[1:]
        if word != "*"
    ]


class OryxSshHosts(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.home = Path(self.temp_dir.name) / "home"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def ssh_g(self, host: str, overlay: Path | None = None) -> dict[str, list[str]]:
        """ssh -G for HOST under laptop/ssh-config, with its Includes left out, or with the overlay's
        Include naming OVERLAY in its place."""
        config = Path(self.temp_dir.name) / "ssh-config"
        lines = SSH_CONFIG.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = []
        for line in lines:
            if overlay and line == OVERLAY_INCLUDE:
                kept.append(f'Include "{overlay}"\n')
            elif not line.startswith("Include "):
                kept.append(line)
        config.write_text("".join(kept), encoding="utf-8")
        result = subprocess.run(
            [str(SSH), "-F", str(config), "-G", host],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "HOME": str(self.home)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        values: dict[str, list[str]] = {}
        for line in result.stdout.splitlines():
            key, value = line.split(maxsplit=1)
            values.setdefault(key, []).append(value)
        return values

    def test_oryx_uses_cloudflare_access(self) -> None:
        values = self.ssh_g("oryx")
        self.assertEqual(values["hostname"], ["oryx.thecybermonk.com"])
        self.assertEqual(values["user"], ["agent"])
        self.assertNotIn("hostkeyalias", values)
        self.assertEqual(values["forwardagent"], ["yes"])
        self.assertEqual(values["controlmaster"], ["auto"])
        self.assertEqual(len(values["controlpath"]), 1)
        self.assertTrue(values["controlpath"][0].endswith("/.ssh/sockets/agent@oryx.thecybermonk.com-22"))

    def test_the_overlays_alias_applies_to_both_oryx_hosts_and_no_other(self) -> None:
        lines = SSH_CONFIG.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertIn(OVERLAY_INCLUDE, lines)
        first_host = next(i for i, line in enumerate(lines) if line.startswith("Host "))
        self.assertLess(lines.index(OVERLAY_INCLUDE), first_host, "ssh keeps the first value: the Include goes first")
        overlay = Path(self.temp_dir.name) / "overlay-ssh-config"
        overlay.write_text(f"Host oryx oryx-ssm\n  HostKeyAlias {OVERLAY_ALIAS}\n", encoding="utf-8")
        for host in ("oryx", "oryx-ssm"):
            with self.subTest(host=host):
                self.assertEqual(self.ssh_g(host, overlay)["hostkeyalias"], [OVERLAY_ALIAS])
        for host in [host for host in host_words() if host not in {"oryx", "oryx-ssm"}]:
            with self.subTest(host=host):
                self.assertNotEqual(self.ssh_g(host, overlay).get("hostkeyalias"), [OVERLAY_ALIAS])

    def test_oryx_signin_shows_its_url_and_opens_in_brave(self) -> None:
        url = "https://oryx.thecybermonk.com/cdn-cgi/access/cli?token=test"
        (self.home / ".dotfiles").symlink_to(DOTFILES)
        fakes = Path(self.temp_dir.name) / "fakes"
        fakes.mkdir()
        opened = Path(self.temp_dir.name) / "opened"
        scripts = {
            "cloudflared": f"exec xdg-open {shlex.quote(url)}",
            "brave-browser": f'printf "%s %s\\n" "$HOME" "$*" > {shlex.quote(str(opened))}.tmp'
            + f" && mv {shlex.quote(str(opened))}.tmp {shlex.quote(str(opened))}",
        }
        for name, body in scripts.items():
            _ = (fakes / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            (fakes / name).chmod(0o755)
        command = self.ssh_g("oryx")["proxycommand"][0].replace("%h", "oryx.thecybermonk.com")

        result = subprocess.run(
            ["/bin/bash", "-c", f"exec {command}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={"HOME": str(self.home), "PATH": f"{fakes}:/usr/bin:/bin", "WAYLAND_DISPLAY": "wayland-test"},
            start_new_session=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"\n{url}\n", result.stderr)
        deadline = time.monotonic() + 10
        while not opened.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        account_home = pwd.getpwuid(os.getuid()).pw_dir
        self.assertEqual(opened.read_text(encoding="utf-8"), f"{account_home} {url}\n")

    def test_oryx_hosts_offer_1password_then_the_yubikey_key(self) -> None:
        for host in ("oryx", "oryx-ssm"):
            with self.subTest(host=host):
                values = self.ssh_g(host)
                self.assertEqual(len(values["identityagent"]), 1)
                self.assertTrue(values["identityagent"][0].endswith("/.1password/agent.sock"))
                self.assertEqual(values["identitiesonly"], ["no"])
                self.assertEqual(values.get("identityfile"), [YUBIKEY_KEY])

    def test_oryx_host_lines_are_exactly_oryx_and_oryx_ssm(self) -> None:
        oryx_host_lines = [
            line
            for line in SSH_CONFIG.read_text(encoding="utf-8").splitlines()
            if line.startswith("Host ") and "oryx" in line
        ]
        self.assertEqual(oryx_host_lines, ["Host oryx", "Host oryx-ssm"])

    def test_other_hosts_do_not_offer_the_yubikey_key(self) -> None:
        others = [host for host in host_words() if host not in {"oryx", "oryx-ssm"}]
        self.assertTrue(others)
        for host in [*others, "example.invalid"]:
            with self.subTest(host=host):
                values = self.ssh_g(host)
                self.assertNotIn(YUBIKEY_KEY, values.get("identityfile", []))

    def test_no_host_resolves_to_the_oryx_tailnet(self) -> None:
        hosts = host_words()
        self.assertTrue(hosts)
        tailnet_v4 = ipaddress.IPv4Network("100.64.0.0/10")
        tailnet_v6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
        for host in hosts:
            with self.subTest(host=host):
                hostname = self.ssh_g(host)["hostname"][0]
                self.assertFalse(hostname.endswith(".ts.net"))
                try:
                    address = ipaddress.ip_address(hostname)
                except ValueError:
                    continue
                self.assertNotIn(address, tailnet_v4)
                self.assertNotIn(address, tailnet_v6)


if __name__ == "__main__":
    unittest.main()
