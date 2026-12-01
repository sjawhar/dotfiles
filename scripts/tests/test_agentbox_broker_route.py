#!/usr/bin/env python3
"""The real box launcher forwards only the machine's usable broker route.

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
        self.mounts: Path = dotfiles / "agentbox/mounts"
        self.mounts.parent.mkdir()
        _ = self.mounts.write_text("rw .config/legion\n", encoding="utf-8")
        self.run_args: Path = self.root / "run-args"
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
        }

    def write_config(self, text: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        _ = self.config.write_text(text, encoding="utf-8")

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

    def test_box_route_case_3_pool_token_file_must_be_bound(self) -> None:
        pool = [
            "AGENT_SECRETS_MACHINE_IDENTITY=pool",
            "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-pool",
            "AGENT_SECRETS_POOL_AUDIENCE=pool-audience",
            "AGENT_SECRETS_POOL_ACCOUNT=pool-account",
        ]
        for directory, bound in ((self.launch.root, False), (self.launch.legion, True)):
            with self.subTest(bound=bound):
                token_file = directory / "pool-token"
                token_file.touch()
                config = [*pool, f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"']
                self.launch.write_config("\n".join(config) + "\n")
                expected = [*pool, f"AGENT_SECRETS_MACHINE_TOKEN_FILE={token_file}"] if bound else []
                self.assertCountEqual(self.launch.route(google=False), expected)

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

    def test_box_route_case_7_device_login_on_a_host_without_the_relay_gives_the_route(self) -> None:
        with self.subTest(identity="device-login"):
            (self.launch.legion / "device-login.json").touch()
            self.launch.write_config("AGENT_SECRETS_MACHINE_IDENTITY=device-login\n")
            self.assertEqual(self.launch.route(google=False), ["AGENT_SECRETS_MACHINE_IDENTITY=device-login"])
            values = self.launch.box_env(google=False)
            self.assertNotIn("GCE_METADATA_HOST", {value.partition("=")[0] for value in values})
        with self.subTest(identity="kubernetes"):
            token_file = self.launch.legion / "token"
            token_file.touch()
            self.launch.write_config(
                "AGENT_SECRETS_MACHINE_IDENTITY=kubernetes\n"
                + f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"\n'
            )
            self.assertCountEqual(self.launch.route(google=False), [
                "AGENT_SECRETS_MACHINE_IDENTITY=kubernetes",
                f"AGENT_SECRETS_MACHINE_TOKEN_FILE={token_file}",
            ])

    def test_default_device_login_under_a_writable_bind_gives_a_route(self) -> None:
        (self.launch.legion / "device-login.json").touch()
        self.launch.write_config("AGENT_SECRETS_MACHINE_IDENTITY=device-login\n")
        self.assertEqual(self.launch.route(google=False), ["AGENT_SECRETS_MACHINE_IDENTITY=device-login"])

    def test_default_device_login_with_no_host_writes_gives_no_route(self) -> None:
        (self.launch.legion / "device-login.json").touch()
        self.launch.write_config("AGENT_SECRETS_MACHINE_IDENTITY=device-login\n")
        self.launch.env["AGENTBOX_NO_HOST_WRITES"] = "1"
        self.assertEqual(self.launch.route(google=False), [])

    def test_device_login_under_a_read_only_allow_list_entry_gives_no_route(self) -> None:
        with self.launch.mounts.open("a", encoding="utf-8") as mounts:
            _ = mounts.write("ro .config/agent-session\n")
        device_file = self.launch.legion.parent / "agent-session/device-login.json"
        device_file.parent.mkdir()
        device_file.touch()
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=device-login\n"
            + f'AGENT_SECRETS_DEVICE_LOGIN_FILE="{device_file}"\n'
        )
        self.assertEqual(self.launch.route(google=False), [])

    def test_metadata_on_a_non_google_host_gives_no_route(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"
        )
        self.assertEqual(self.launch.route(google=False), [])

    def test_github_actions_gives_no_route(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=github-actions\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-ci\n"
            + "ACTIONS_ID_TOKEN_REQUEST_URL=https://actions.example\n"
        )
        self.assertEqual(self.launch.route(), [])

    def test_token_file_under_src_gives_no_route(self) -> None:
        token_file = self.launch.src / "token"
        token_file.touch()
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=kubernetes\n"
            + f'AGENT_SECRETS_MACHINE_TOKEN_FILE="{token_file}"\n'
        )
        self.assertEqual(self.launch.route(google=False), [])

    def test_an_embedded_newline_gives_no_route(self) -> None:
        self.launch.write_config(
            "AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            + "AGENT_SECRETS_MACHINE_AUDIENCE=$'a\\nb'\n"
        )
        self.assertEqual(self.launch.route(), [])


if __name__ == "__main__":
    _ = unittest.main()
