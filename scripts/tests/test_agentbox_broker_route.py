#!/usr/bin/env python3
"""The real box launcher forwards only a metadata broker route on a Google host.

Source scripts/agentbox and stub Docker and the host-only launch steps, as in the
Envoy launcher test. Read the environment from the arguments sent to `docker run`.
"""

from __future__ import annotations

import stat
import subprocess
import tempfile
import unittest
from functools import cached_property
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    _ = path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


DOCKER_STUB = r"""
[[ "$1" == run ]] && { shift; printf '%s\n' "$@" >"$STUB_RUN_ARGS"; }
exit 0
"""

NO_HOST = (
    "image_tag() { echo agentbox:test; }; build_image() { :; }; ensure_forwarders() { :; }\n"
    "check_box_disk_space() { :; }\n"
    "ensure_network() { NETWORK_GATEWAY=172.31.0.1 NETWORK_SUBNET=172.31.0.0/16; }\n"
    "mount_args() { :; }; clone_checkout() { :; }; close_box() { :; }\n"
    "collect_start() { :; }\n"
)


class BoxLaunch:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        home = self.root / "home"
        self.legion: Path = home / ".config/legion"
        self.legion.mkdir(parents=True)
        self.config: Path = home / ".config/agent-secrets/env.local"
        self.src: Path = self.root / "src"
        (self.src / "repo1").mkdir(parents=True)
        stubs = self.root / "bin"
        write_stub(stubs, "docker", DOCKER_STUB)
        write_stub(stubs, "git", "exit 0")
        write_stub(stubs, "curl", "exit 7")
        write_stub(stubs, "sleep", "exit 0")
        write_stub(stubs, "agent-secrets", "echo none; exit 1")
        dotfiles = self.root / "dotfiles"
        write_stub(dotfiles / "scripts", "on-google-vm", 'exit "$STUB_GOOGLE_VM_STATUS"')
        (dotfiles / "scripts/agentbox-docker-snapshot").symlink_to(DOTFILES / "scripts/agentbox-docker-snapshot")
        (dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        mounts = dotfiles / "agentbox/mounts"
        mounts.parent.mkdir()
        _ = mounts.write_text("rw .config/legion\n", encoding="utf-8")
        self.run_args: Path = self.root / "run-args"
        self.profile: Path = self.root / "profile.d-agent-secrets.sh"
        self.env: dict[str, str] = {
            "HOME": str(home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(dotfiles),
            "AGENTBOX_SRC": str(self.src),
            "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_DISK": "0",
            "AGENTBOX_DISKS": str(self.root / "disks"),
            "AGENTBOX_EXITS": str(self.root / "agentbox-exits.tsv"),
            "AGENT_SECRETS_URL": "https://broker.example",
            "AGENT_SECRETS_MACHINE_IDENTITY": "pool",
            "AGENT_SECRETS_MACHINE_AUDIENCE": "caller-audience",
            "STUB_RUN_ARGS": str(self.run_args),
            # The machine's two route files, in this tree: the launcher must read the files, not
            # what it inherited, and never the running machine's own (which has a route).
            "DOTFILES_AGENT_SECRETS_ENV_LOCAL": str(self.config),
            "DOTFILES_AGENT_SECRETS_PROFILE": str(self.profile),
        }

    def write_config(self, text: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        _ = self.config.write_text(text, encoding="utf-8")

    def write_profile(self, text: str) -> None:
        _ = self.profile.write_text(text, encoding="utf-8")

    def box_env(self, *, google: bool = True) -> list[str]:
        """The -e values `docker run` got for a box."""
        script = f'source "{AGENTBOX}"\n{NO_HOST}cmd_new repo1 -- true\n'
        self.run_args.unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, timeout=60,
            env={**self.env, "STUB_GOOGLE_VM_STATUS": "0" if google else "1"},
        )
        if result.returncode != 0:
            raise AssertionError(f"agentbox exited {result.returncode}: {result.stderr}")
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        return [args[i + 1] for i, arg in enumerate(args) if arg == "-e"]

    def route(self, *, google: bool = True) -> list[str]:
        return [
            value for value in self.box_env(google=google)
            if value.startswith(("AGENT_SECRETS_MACHINE_", "AGENT_SECRETS_POOL_", "ACTIONS_ID_TOKEN_REQUEST_"))
            or value.partition("=")[0] == "AGENT_SECRETS_DEVICE_LOGIN_FILE"
        ]


class AgentboxBrokerRoute(unittest.TestCase):
    @cached_property
    def launch(self) -> BoxLaunch:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        return BoxLaunch(Path(temp_dir.name))

    def test_box_route_case_1_metadata_on_google(self) -> None:
        self.launch.write_config(
            "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=' agent-secrets-vm '\n"
        )
        self.assertCountEqual(self.launch.route(), [
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata",
            "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm",
        ])

    def test_metadata_route_trims_crlf_and_javascript_whitespace(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata\r\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE='\u00a0agent-secrets-vm\ufeff'\r\n"
        )
        self.assertCountEqual(self.launch.route(), [
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata",
            "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm",
        ])

    def test_box_route_case_2_absent_or_url_only_config(self) -> None:
        with self.subTest(config="absent"):
            self.assertEqual(self.launch.route(), [])
        with self.subTest(config="URL only"):
            self.launch.write_config("AGENT_SECRETS_URL=https://broker.example\n")
            self.assertEqual(self.launch.route(), [])

    def test_box_route_case_3_metadata_without_an_audience_gives_no_route(self) -> None:
        for audience, extra in (
            ("absent", ""),
            ("empty", "AGENT_SECRETS_MACHINE_AUDIENCE=\n"),
            ("blank", 'AGENT_SECRETS_MACHINE_AUDIENCE="  "\n'),
        ):
            with self.subTest(audience=audience):
                self.launch.write_config("AGENT_SECRETS_MACHINE_IDENTITY=metadata\n" + extra)
                self.assertEqual(self.launch.route(google=True), [])

    def test_box_route_case_6_refused_kinds_on_a_google_host_give_no_route(self) -> None:
        (self.launch.legion / "device-login.json").touch()
        token_file = self.launch.legion / "token"
        token_file.touch()
        for identity, extra in (
            ("device-login", ""),
            ("kubernetes", f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"\n'),
            (
                "pool",
                "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-pool\n"
                + "AGENT_SECRETS_POOL_AUDIENCE=pool-audience\n"
                + "AGENT_SECRETS_POOL_ACCOUNT=pool-account\n"
                + f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"\n',
            ),
        ):
            with self.subTest(identity=identity):
                self.launch.write_config(f"AGENT_SECRETS_MACHINE_IDENTITY={identity}\n" + extra)
                values = self.launch.box_env(google=True)
                self.assertTrue(any(value.startswith("GCE_METADATA_HOST=") for value in values), values)
                self.assertEqual([
                    value for value in values if value.partition("=")[0] == "AGENT_SECRETS_MACHINE_IDENTITY"
                ], [])

    def test_box_route_case_7_no_route_on_a_host_without_the_relay(self) -> None:
        (self.launch.legion / "device-login.json").touch()
        token_file = self.launch.legion / "token"
        token_file.touch()
        for identity, extra in (
            ("device-login", ""),
            (
                "pool",
                "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-pool\n"
                + "AGENT_SECRETS_POOL_AUDIENCE=pool-audience\n"
                + "AGENT_SECRETS_POOL_ACCOUNT=pool-account\n"
                + f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"\n',
            ),
            ("metadata", "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"),
        ):
            with self.subTest(identity=identity):
                self.launch.write_config(f"AGENT_SECRETS_MACHINE_IDENTITY={identity}\n" + extra)
                values = self.launch.box_env(google=False)
                self.assertEqual([
                    value for value in values
                    if value.partition("=")[0] in {"AGENT_SECRETS_MACHINE_IDENTITY", "GCE_METADATA_HOST"}
                ], [])

    def test_github_actions_gives_no_route(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=github-actions\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-ci\n"
            + "ACTIONS_ID_TOKEN_REQUEST_URL=https://actions.example\n"
        )
        self.assertEqual(self.launch.route(), [])

    def test_an_embedded_newline_gives_no_route(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=$'a\\nb'\n"
        )
        self.assertEqual(self.launch.route(), [])

    # /etc/profile.d/agent-secrets.sh is where machine provisioning writes the route, and only a
    # LOGIN shell reads that directory. Until 2026-12-16 the launcher read env.local alone, so no
    # box on this machine — which has no env.local — got a route, and the sessions in four boxes
    # sent 484 messages to the Envoy hub in a day with no credential (dispatch://INFRA-7414).
    def test_the_profile_file_gives_the_route_when_env_local_is_absent(self) -> None:
        self.launch.write_profile(
            "export AGENT_SECRETS_URL=https://broker.example\n"
            + "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            + "export AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"
            + "export AGENT_SECRETS_SIGNIN_CLIENT_ID=signin-client\n"
        )
        self.assertCountEqual(self.launch.route(), [
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata",
            "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm",
        ])
        # The control: with neither file the same launch gives no route at all, so the two lines
        # above came from the file and not from the launcher's own environment, which holds a
        # pool route throughout (BoxLaunch.env).
        self.launch.profile.unlink()
        self.assertEqual(self.launch.route(), [])

    def test_env_local_wins_over_the_profile_file(self) -> None:
        self.launch.write_profile("AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
                                  + "AGENT_SECRETS_MACHINE_AUDIENCE=from-the-profile-file\n")
        self.launch.write_config("AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
                                 + "AGENT_SECRETS_MACHINE_AUDIENCE=from-env-local\n")
        self.assertCountEqual(self.launch.route(), [
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata",
            "AGENT_SECRETS_MACHINE_AUDIENCE=from-env-local",
        ])

    def test_the_profile_files_route_of_another_kind_still_gives_none(self) -> None:
        self.launch.write_profile("AGENT_SECRETS_MACHINE_IDENTITY=pool\n"
                                  + "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-pool\n")
        self.assertEqual(self.launch.route(), [])


if __name__ == "__main__":
    _ = unittest.main()
