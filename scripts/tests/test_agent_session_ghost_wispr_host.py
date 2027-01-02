#!/usr/bin/env python3
"""Every agent session knows the Ghost Wispr unit's address, as a session pod does.

The Ghost Wispr skill reads the unit's address from GHOST_WISPR_HOST, an https URL that names a host
alone; without it the skill falls back to localhost, which serves nothing. A session pod gets
the variable from its launcher. On a machine of these dotfiles, scripts/ghost-wispr-host prints the
address that this machine's own Tailscale client knows for the unit: the MagicDNS name of the peer
called ghost-wispr on this machine's tailnet. It prints nothing when the machine has no Tailscale
client, the client does not answer or is not running, MagicDNS is off, or the tailnet holds no such
peer, so no launcher sets a wrong address. scripts/agent-session (every host launcher) and
session_env in scripts/agentbox (every box) export what it prints. A value the launcher's env file or
the caller set is kept, the env file's first, and the helper is not run for it.

Technique: a stand-in `tailscale` on PATH answers `status --json` with a fixture, so no case needs
a tailnet. "No Tailscale client" is the test's own PATH with each directory that holds a tailscale
replaced by links to its other commands. agent-session launches a stand-in agent that prints the
variable, as
test_agent_session_codegraph_telemetry.py does; session_env is sourced from scripts/agentbox and its
`-e` arguments read.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
HELPER = DOTFILES / "scripts" / "ghost-wispr-host"
SCRIPT = DOTFILES / "scripts" / "agent-session"
AGENTBOX = DOTFILES / "scripts" / "agentbox"
USER = "agent-session-ghost-wispr-test-user"
SUFFIX = "tailnet.example"
WANT = f"https://ghost-wispr.{SUFFIX}"
KEPT = "https://kept.example"
NAME = "GHOST_WISPR_HOST"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def status(*peers: str, suffix: str = SUFFIX, magic_dns: bool = True, state: str = "Running",
           connected: bool = True, legacy: bool = True) -> dict[str, object]:
    """`tailscale status --json` in the shape of Tailscale's ipn/ipnstate Status: the client in
    STATE, on a tailnet whose MagicDNS suffix is SUFFIX with MagicDNS on or off, and the peers whose
    DNS names are PEERS, each with its final dot as Tailscale prints it. CurrentTailnet, which holds
    the suffix even where MagicDNS is off, is absent when the client is not CONNECTED; LEGACY adds
    the deprecated top-level copy of the suffix."""
    data: dict[str, object] = {
        "BackendState": state,
        "Self": {"HostName": "devbox", "DNSName": f"devbox.{suffix}."},
        "Peer": {
            f"nodekey:{index}": {"HostName": name.partition(".")[0], "DNSName": name, "Online": True}
            for index, name in enumerate(peers)
        },
    }
    if legacy:
        data["MagicDNSSuffix"] = suffix
    if connected:
        data["CurrentTailnet"] = {"Name": "example.org", "MagicDNSSuffix": suffix, "MagicDNSEnabled": magic_dns}
    return data


def path_without_tailscale(root: Path) -> str:
    """This process's PATH with no tailscale on it: each directory that holds none as it is, and
    for each one that holds it, a directory in ROOT that links every other command of it."""
    kept: list[str] = []
    for index, directory in enumerate(os.environ["PATH"].split(os.pathsep)):
        if not directory or not os.path.isdir(directory):
            continue
        if not os.path.lexists(os.path.join(directory, "tailscale")):
            kept.append(directory)
            continue
        copy = root / f"path-{index}"
        copy.mkdir()
        for entry in os.scandir(directory):
            if entry.name != "tailscale":
                (copy / entry.name).symlink_to(entry.path)
        kept.append(str(copy))
    return os.pathsep.join(kept)


# setUpModule fills these: the directory of the links, and the PATH that holds no tailscale.
LINKS: list[tempfile.TemporaryDirectory[str]] = []
PATHS: dict[str, str] = {}


def setUpModule() -> None:
    LINKS.append(tempfile.TemporaryDirectory())
    PATHS["no tailscale"] = path_without_tailscale(Path(LINKS[0].name))


def tearDownModule() -> None:
    for links in LINKS:
        links.cleanup()


class Tailnet:
    """A stand-in tailscale in BIN, put before a PATH that holds no other tailscale."""

    def __init__(self, root: Path) -> None:
        self.bin = root / "tailscale-bin"
        self.bin.mkdir()
        self.fixture = root / "status.json"
        self.calls = root / "tailscale-calls"
        executable(self.bin / "tailscale", "\n".join([
            f'printf "%s\\n" "$*" >>{shlex.quote(str(self.calls))}',
            'if [[ "$*" != "status --json" ]]; then exit 2; fi',
            f'[[ -s {shlex.quote(str(self.fixture))} ]] || {{ echo "failed to connect to local tailscaled" >&2; exit 1; }}',
            f"cat {shlex.quote(str(self.fixture))}",
        ]))

    def answer(self, data: dict[str, object] | None) -> None:
        """Make `tailscale status --json` print DATA, or fail as a stopped tailscaled does (None)."""
        self.fixture.write_text(json.dumps(data) if data is not None else "", encoding="utf-8")

    def path(self, client: bool = True) -> str:
        bare = PATHS["no tailscale"]
        return f"{self.bin}{os.pathsep}{bare}" if client else bare

    def asked(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []


class GhostWisprHost(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tailnet = Tailnet(self.root)

    def run_helper(self, client: bool = True) -> subprocess.CompletedProcess[str]:
        self.assertTrue(HELPER.is_file(), f"{HELPER} does not exist")
        return subprocess.run([str(HELPER)], env={"PATH": self.tailnet.path(client), "HOME": str(self.root)},
                              capture_output=True, text=True, timeout=60, check=False)

    def test_the_peer_named_ghost_wispr_on_this_tailnet_is_the_address(self) -> None:
        for case, data in (
            ("as Tailscale prints it", status(f"other.{SUFFIX}.", f"ghost-wispr.{SUFFIX}.")),
            ("without the deprecated top-level suffix", status(f"ghost-wispr.{SUFFIX}.", legacy=False)),
        ):
            with self.subTest(case):
                self.tailnet.answer(data)
                run = self.run_helper()
                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, f"{WANT}\n", ""))

    def test_no_address_where_the_tailnet_cannot_name_the_unit(self) -> None:
        unit = f"ghost-wispr.{SUFFIX}."
        cases: dict[str, dict[str, object] | None] = {
            "no such peer": status(f"other.{SUFFIX}."),
            "no peers at all": {key: value for key, value in status().items() if key != "Peer"},
            "a unit of another tailnet": status("ghost-wispr.elsewhere.example."),
            "a longer name that starts the same": status(f"ghost-wispr-2.{SUFFIX}."),
            "MagicDNS off": status(unit, magic_dns=False),
            "no MagicDNS suffix": status(unit, suffix=""),
            "a suffix that is no DNS name": status("ghost-wispr.a b/c.", suffix="a b/c"),
            "client stopped, its last peers still listed": status(unit, state="Stopped"),
            "client logged out": status(unit, state="NeedsLogin"),
            "connected to no tailnet": status(unit, connected=False),
            "tailscaled not running": None,
        }
        for case, data in cases.items():
            with self.subTest(case):
                self.tailnet.answer(data)
                run = self.run_helper()
                self.assertEqual((run.returncode, run.stdout), (0, ""), run.stderr)

    def test_no_address_and_no_error_without_a_tailscale_client(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        run = self.run_helper(client=False)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertEqual(self.tailnet.asked(), [])


class AgentSessionGhostWisprHost(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tailnet = Tailnet(self.root)
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "scripts").mkdir(parents=True)
        (self.dotfiles / "shims").mkdir()
        executable(self.dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        for name in ("agent-spend-env.sh", "ghost-wispr-host"):
            if (DOTFILES / "scripts" / name).exists():
                shutil.copy2(DOTFILES / "scripts" / name, self.dotfiles / "scripts" / name)
        nvme = self.root / "nvme" / USER
        nvme.mkdir(parents=True)
        self.config = self.root / "config"
        self.base = {
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(self.dotfiles),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(nvme),
        }

    def launch(self, client: bool = True, given: dict[str, str] | None = None) -> str:
        """The GHOST_WISPR_HOST a stand-in agent that agent-session starts sees, or "<unset>";
        GIVEN is more of the caller's environment."""
        agent = self.root / "agent"
        executable(agent, f'printf "%s\\n" "${{{NAME}-<unset>}}"')
        env = {**self.base, "PATH": self.tailnet.path(client), **(given or {})}
        result = subprocess.run([str(SCRIPT), str(agent)], env=env,
                                cwd=self.root, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_session_gets_the_address_this_machine_s_tailnet_gives(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        self.assertEqual(self.launch(), WANT)

    def test_a_value_the_caller_set_is_kept_and_the_tailnet_is_not_asked(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        self.assertEqual(self.launch(given={NAME: KEPT}), KEPT)
        self.assertEqual(self.tailnet.asked(), [])

    def test_a_value_the_launchers_env_file_sets_is_kept(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        env_file = self.config / "agent-session" / "env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text(f"export {NAME}={KEPT}\n", encoding="utf-8")
        env_file.chmod(0o600)
        self.assertEqual(self.launch(), KEPT)
        self.assertEqual(self.tailnet.asked(), [])

    def test_the_env_files_value_wins_over_the_callers(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        env_file = self.config / "agent-session" / "env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text(f"export {NAME}={KEPT}\n", encoding="utf-8")
        env_file.chmod(0o600)
        self.assertEqual(self.launch(given={NAME: "https://caller.example"}), KEPT)
        self.assertEqual(self.tailnet.asked(), [])

    def test_no_variable_where_the_tailnet_cannot_name_the_unit(self) -> None:
        for case, client, data in (
            ("no Tailscale client", False, status(f"ghost-wispr.{SUFFIX}.")),
            ("tailscaled not running", True, None),
            ("no such peer", True, status(f"other.{SUFFIX}.")),
        ):
            with self.subTest(case):
                self.tailnet.answer(data)
                self.assertEqual(self.launch(client), "<unset>")


class AgentboxSessionEnvGhostWisprHost(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tailnet = Tailnet(self.root)

    def session_env(self, client: bool = True, given: dict[str, str] | None = None) -> list[str]:
        """The values of the `-e` arguments session_env gives a box that name GHOST_WISPR_HOST;
        GIVEN is more of the launcher's environment."""
        base = {**os.environ, "PATH": self.tailnet.path(client), "HOME": str(self.root),
                "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"), "AGENTBOX_BOX": "",
                "AGENTBOX_HOST": "devbox", "AGENTBOX_BOXES": str(self.root / "boxes"),
                "AGENTBOX_DISKS": str(self.root / "disks"), "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
                "XDG_CONFIG_HOME": str(self.root / "config"), "DOTFILES_DIR": str(DOTFILES)}
        base.pop(NAME, None)
        body = ("NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; "
                "session_env agentbox-ghostwisprtest")
        result = subprocess.run(["bash", "-c", f"source {shlex.quote(str(AGENTBOX))}\n{body}"],
                                env={**base, **(given or {})}, text=True, capture_output=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        return [value for flag, value in zip(lines, lines[1:]) if flag == "-e" and value.partition("=")[0] == NAME]

    def test_a_box_session_gets_the_address_this_machine_s_tailnet_gives(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        self.assertEqual(self.session_env(), [f"{NAME}={WANT}"])

    def test_the_launchers_own_value_is_kept_and_the_tailnet_is_not_asked(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        self.assertEqual(self.session_env(given={NAME: KEPT}), [f"{NAME}={KEPT}"])
        self.assertEqual(self.tailnet.asked(), [])

    def test_a_value_the_launchers_env_file_sets_is_the_one_value(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        env_file = self.root / "config" / "agent-session" / "env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text(f"export {NAME}={KEPT}\n", encoding="utf-8")
        env_file.chmod(0o600)
        self.assertEqual(self.session_env(), [f"{NAME}={KEPT}"])
        self.assertEqual(self.tailnet.asked(), [])

    def test_the_env_files_value_wins_over_the_launchers_and_is_the_one_value(self) -> None:
        self.tailnet.answer(status(f"ghost-wispr.{SUFFIX}."))
        env_file = self.root / "config" / "agent-session" / "env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text(f"export {NAME}={KEPT}\n", encoding="utf-8")
        env_file.chmod(0o600)
        self.assertEqual(self.session_env(given={NAME: "https://caller.example"}), [f"{NAME}={KEPT}"])
        self.assertEqual(self.tailnet.asked(), [])

    def test_no_variable_where_the_tailnet_cannot_name_the_unit(self) -> None:
        for case, client, data in (
            ("no Tailscale client", False, status(f"ghost-wispr.{SUFFIX}.")),
            ("tailscaled not running", True, None),
            ("no such peer", True, status(f"other.{SUFFIX}.")),
        ):
            with self.subTest(case):
                self.tailnet.answer(data)
                self.assertEqual(self.session_env(client), [])


if __name__ == "__main__":
    unittest.main()
