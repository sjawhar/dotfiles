#!/usr/bin/env python3
"""Every host session gets this machine's broker route, whatever shell started it.

A session proves the machine's identity to the secrets broker and trades it for the token its
Envoy hub and Dispatch requests carry. Without AGENT_SECRETS_MACHINE_IDENTITY the client trades
nothing and says nothing about it, so every request goes unauthenticated. The route lives in
/etc/profile.d/agent-secrets.sh, which ONLY A LOGIN SHELL reads: on 2026-12-16 two sessions
launched from a tmux server whose shells never sourced it had sent 149 credential-less messages
to the hub in a day, while the sessions launched from login shells on the same machine all
carried tokens (dispatch://INFRA-7414).

Technique: run the real scripts/agent-session with a DOTFILES_DIR of its own (the real
agent-secrets/ is linked in, an agent-secrets-session that just execs), an environment built
from scratch, and the two route files pointed at this tree. The agent is a script that prints
what it was given.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "agent-session"
USER = "agent-session-broker-route-test-user"
ROUTE = (
    "export AGENT_SECRETS_URL=https://broker.example\n"
    "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
    "export AGENT_SECRETS_MACHINE_AUDIENCE=agent-secrets-vm\n"
    "export AGENT_SECRETS_SIGNIN_CLIENT_ID=signin-client\n"
    "export AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE=/signin/client-secret\n"
)
NAMES = (
    "AGENT_SECRETS_MACHINE_IDENTITY",
    "AGENT_SECRETS_MACHINE_AUDIENCE",
    "AGENT_SECRETS_SIGNIN_CLIENT_ID",
    "AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE",
    "AGENT_SECRETS_URL",
    "NATS_AUTH",
)
# The machine's own agent-session/env on sami-devbox since 2026-12-17: every session, a box's
# included, trades the VM's identity and presents the token to the Envoy hub.
SESSION_ENV = (
    'export AGENT_SECRETS_MACHINE_IDENTITY="${AGENT_SECRETS_MACHINE_IDENTITY:-metadata}"\n'
    'export AGENT_SECRETS_MACHINE_AUDIENCE="${AGENT_SECRETS_MACHINE_AUDIENCE:-agent-secrets-vm}"\n'
    'export NATS_AUTH="${NATS_AUTH:-broker}"\n'
)
SID = "01a24c64-e9f0-71b9-b32b-2e35d1f2a493"


def executable(path: Path, body: str) -> None:
    _ = path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class RouteFixture(unittest.TestCase):
    root: Path
    profile: Path
    env_local: Path
    base: dict[str, str]

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-broker-route-"))
        self.addCleanup(shutil.rmtree, self.root)
        dotfiles = self.root / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        executable(dotfiles / "scripts" / "gh-agent-config", f'echo "{self.root}/gh"')
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        (dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets", target_is_directory=True)
        self.profile = self.root / "profile.d-agent-secrets.sh"
        self.env_local = self.root / "env.local"
        # No AGENT_SECRETS_ variable and no session marker of the session running the tests: this
        # is the environment of a shell that never read the route file, which is the case the
        # launcher must cover.
        self.base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(dotfiles),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(self.root / "no-nvme-here"),
            "DOTFILES_AGENT_SECRETS_PROFILE": str(self.profile),
            "DOTFILES_AGENT_SECRETS_ENV_LOCAL": str(self.env_local),
        }

    def launch(self, **env: str) -> dict[str, str]:
        """What the agent was given, for the variables this test reads."""
        agent = self.root / "agent"
        executable(agent, "\n".join(f'printf "{name}=%s\\n" "${{{name}-<unset>}}"' for name in NAMES))
        result = subprocess.run(
            [str(SCRIPT), str(agent)],
            env={**self.base, **env},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


class AgentSessionBrokerRoute(RouteFixture):
    """A host session gets the machine's route from its file."""

    def test_a_session_whose_shell_never_read_the_route_file_still_gets_the_route(self) -> None:
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch()
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "signin-client")
        # The broker's URL is not set here: scripts/agent-secrets-session sources
        # agent-secrets/broker-url.sh, which owns that rule and records DOTFILES_AGENT_SECRETS_URL
        # so a changed broker.env still reaches the session. The stub here does not source it.
        self.assertEqual(given["AGENT_SECRETS_URL"], "<unset>")

    def test_the_machines_own_file_is_read_before_the_provisioned_one(self) -> None:
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        _ = self.env_local.write_text(
            "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            "export AGENT_SECRETS_MACHINE_AUDIENCE=from-env-local\n",
            encoding="utf-8",
        )
        self.assertEqual(self.launch()["AGENT_SECRETS_MACHINE_AUDIENCE"], "from-env-local")

    def test_a_route_reader_that_cannot_be_read_still_lets_the_session_start(self) -> None:
        """A broken install starts the session with the route it was handed, as one without the
        reader does: sourcing an unreadable file under `set -e` would stop the launch."""
        if os.geteuid() == 0:
            self.skipTest("root reads a file of mode 0")
        dotfiles = Path(self.base["DOTFILES_DIR"])
        (dotfiles / "agent-secrets").unlink()
        (dotfiles / "agent-secrets").mkdir()
        reader = dotfiles / "agent-secrets" / "machine-route.sh"
        shutil.copy(DOTFILES / "agent-secrets" / "machine-route.sh", reader)
        reader.chmod(0)
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(AGENT_SECRETS_MACHINE_IDENTITY="metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "<unset>")

    def test_a_route_the_caller_already_has_keeps_its_identity_whole(self) -> None:
        """A test or a caller trading as another machine keeps the identity it was given, and no
        part of the file's route, the sign-in client included, is mixed into it."""
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(AGENT_SECRETS_MACHINE_IDENTITY="kubernetes")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "kubernetes")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE"], "<unset>")

    def test_a_box_or_pod_takes_nothing_from_the_route_file(self) -> None:
        """A box or a pod names its own key directory, which is its identity, and the host's
        sign-in client never goes into one, though its identity kind is the file's."""
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(
            AGENT_SECRETS_KEY_DIR=str(self.root / "key-dir"),
            AGENT_SECRETS_MACHINE_IDENTITY="metadata",
        )
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE"], "<unset>")

    def test_an_identity_set_by_the_session_env_file_still_gets_the_sign_in_client(self) -> None:
        """The machine's agent-session env file sets the identity and its audience, and the
        profile file holds the rest of the route. A session launched from a shell that never
        read the profile file got no sign-in client, and a machine holding a person's sign-in
        then traded no token for its Envoy connection: the client takes the person's sign-in
        and refuses it without the client that renews it."""
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        session_env = self.root / "config" / "agent-session" / "env"
        session_env.parent.mkdir(parents=True)
        _ = session_env.write_text(
            "export AGENT_SECRETS_MACHINE_IDENTITY=metadata\n"
            "export AGENT_SECRETS_MACHINE_AUDIENCE=from-session-env\n",
            encoding="utf-8",
        )
        session_env.chmod(0o600)
        given = self.launch()
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "from-session-env")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "signin-client")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE"], "/signin/client-secret")

    def test_a_caller_with_the_files_identity_kind_gets_each_setting_it_lacks(self) -> None:
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(AGENT_SECRETS_MACHINE_IDENTITY="metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "signin-client")

    def test_a_value_the_caller_set_is_kept(self) -> None:
        """The control: the file fills only what is missing, and never replaces a value the
        caller or the session env file set, though the file holds one for each name here."""
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(
            AGENT_SECRETS_MACHINE_IDENTITY="metadata",
            AGENT_SECRETS_MACHINE_AUDIENCE="callers-audience",
            AGENT_SECRETS_SIGNIN_CLIENT_ID="callers-client",
            AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE="/callers/secret",
        )
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "callers-audience")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "callers-client")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE"], "/callers/secret")

    def test_half_a_sign_in_client_the_caller_set_is_not_completed_from_the_file(self) -> None:
        """The two sign-in client settings are filled together or not at all: the file's secret
        file beside the caller's own client id would be another client's secret."""
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        given = self.launch(AGENT_SECRETS_SIGNIN_CLIENT_ID="callers-client")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_ID"], "callers-client")
        self.assertEqual(given["AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE"], "<unset>")

    def test_a_machine_with_no_route_file_gives_the_session_no_route(self) -> None:
        """The control: without a route file the same launch sets nothing, so the identity above
        came from the file."""
        given = self.launch()
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "<unset>")


class BoxEnrolledAsItsSession(RouteFixture):
    """A box enrolled under its omp session's id presents no broker credential.

    The broker holds the session's name for the person whose machine login enrolled the box, and
    refuses the machine identity's trade under it ("The session name '<id>' belongs to another
    identity"), so NATS_AUTH=broker left the session out of Envoy: 01a24c64 and 01a27705 on
    2026-12-18, after their boxes restarted in place. agentbox writes the session's id to the key
    dir's enrollment-session when it enrolls the box under that id.
    """

    keydir: Path

    def setUp(self) -> None:
        super().setUp()
        _ = self.profile.write_text(ROUTE, encoding="utf-8")
        session_env = self.root / "config" / "agent-session" / "env"
        session_env.parent.mkdir(parents=True)
        _ = session_env.write_text(SESSION_ENV, encoding="utf-8")
        session_env.chmod(0o600)
        self.keydir = self.root / "agent-secrets"
        self.keydir.mkdir()

    def box(self, marker: str | None, **env: str) -> dict[str, str]:
        if marker is not None:
            _ = (self.keydir / "enrollment-session").write_text(marker, encoding="utf-8")
        return self.launch(
            AGENTBOX_BOX="agentbox-test",
            AGENT_SECRETS_KEY_DIR=str(self.keydir),
            DISPATCH_SESSION_ID=SID,
            **env,
        )

    def test_a_box_enrolled_as_its_session_trades_nothing_and_presents_no_token(self) -> None:
        given = self.box(f"{SID}\n")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "<unset>")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "<unset>")
        self.assertEqual(given["NATS_AUTH"], "none")

    def test_a_route_the_box_was_started_with_is_dropped_too(self) -> None:
        """A box started after its launcher passed the route (session_env, box_broker_route)."""
        given = self.box(SID, AGENT_SECRETS_MACHINE_IDENTITY="metadata", NATS_AUTH="broker")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "<unset>")
        self.assertEqual(given["NATS_AUTH"], "none")

    def test_a_box_enrolled_under_its_own_name_keeps_the_route(self) -> None:
        """The control: a box whose session was not known when it enrolled (a fresh `-- omp`
        box, as 01a28232's) holds no name for the person, and its trade is accepted."""
        given = self.box(None)
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_AUDIENCE"], "agent-secrets-vm")
        self.assertEqual(given["NATS_AUTH"], "broker")

    def test_a_box_enrolled_as_another_session_keeps_the_route(self) -> None:
        given = self.box("01a27705-325e-7510-9ec9-632176d63b37\n")
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["NATS_AUTH"], "broker")

    def test_a_link_at_the_marker_is_not_followed(self) -> None:
        target = self.root / "elsewhere"
        _ = target.write_text(f"{SID}\n", encoding="utf-8")
        (self.keydir / "enrollment-session").symlink_to(target)
        self.assertEqual(self.box(None)["NATS_AUTH"], "broker")

    def test_a_host_session_keeps_the_route_whatever_its_key_dir_holds(self) -> None:
        _ = (self.keydir / "enrollment-session").write_text(f"{SID}\n", encoding="utf-8")
        given = self.launch(AGENT_SECRETS_KEY_DIR=str(self.keydir), DISPATCH_SESSION_ID=SID)
        self.assertEqual(given["AGENT_SECRETS_MACHINE_IDENTITY"], "metadata")
        self.assertEqual(given["NATS_AUTH"], "broker")


if __name__ == "__main__":
    _ = unittest.main()
