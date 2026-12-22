#!/usr/bin/env python3
"""scripts/agent-secrets-session, and the agent launchers that exec their agent through it.

On a host with the agent-secrets helper's unit installed, the session execs the agent under
`agent-secrets register --exec --`, keeping the pid, and adds `--wait 10` only while `agent-secrets
machine login-status` prints `issued`. It registers nothing when `login-status` prints no state
(the helper does not answer, or the client cannot run), when agent-secrets is missing, in a box
(AGENT_SECRETS_KEY_DIR) or on a machine without the helper; the agent starts either way. In a role
pod of Sami's image (DOTFILES_AGENT_SECRETS_POD_DIR), whose projected token names the account
agent-session of the role namespace engineering or research, it enrolls the pod with `agent-secrets
enroll --pod` and keeps the pod's key dir; in an agent box of that image (AGENTBOX_BOX) whose key
dir holds its enrollment or the launcher's enrollment.pending, it keeps the key dir and registers
nothing; in any other pod, a pod of the legacy namespace agent-sessions among them, it starts the
pod's own helper first, files no machine login (it prints the command that starts one), and
registers with the pod's key dir unset.

scripts/agent-secrets-login names the operator by the email they sign in to Dispatch with: a GitHub
login is refused (exit 2) before the operator file is written.

Every consumer of agent-secrets/broker.env (agent-secrets-session, agent-secrets-login, .bashrc,
scripts/agentbox) ends with the same AGENT_SECRETS_URL,
by agent-secrets/broker-url.sh: broker.env's, or env.local's over it, exported with its record
DOTFILES_AGENT_SECRETS_URL, when the caller has no URL or has the one a dotfiles load recorded (a
stale default); a URL the caller chose itself stays.

Technique: stub `agent-secrets` (login-status answers as the case needs; `register` prints the
flags and environment it got, then execs the command after `--`), the agents themselves and, for
the login, `systemctl`, first on PATH.
"""

from __future__ import annotations

import base64
import json
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SESSION = DOTFILES / "scripts" / "agent-secrets-session"
LOGIN = DOTFILES / "scripts" / "agent-secrets-login"
HELPER_WRAPPER = DOTFILES / "agent-secrets" / "agent-secrets-helper"
BROKER_URL = next(
    line.split("=", 1)[1].strip()
    for line in (DOTFILES / "agent-secrets" / "broker.env").read_text().splitlines()
    if line.startswith("AGENT_SECRETS_URL=")
)
BASHRC = DOTFILES / ".bashrc"
AGENTBOX = DOTFILES / "scripts" / "agentbox"
STALE_URL = "https://stale.example"
CHOSEN_URL = "http://127.0.0.1:8443"
LOCAL_URL = "https://local.example"
# case -> (the caller's environment, env.local's URL or None, the URL and record the consumer ends
# with; "unset" is no record). A stale default is a URL a dotfiles load recorded before broker.env
# changed. A chosen URL is one exported from outside the dotfiles (Legion's dev-broker.sh prints
# one for a local broker), also in a shell whose own load recorded the default.
URL_CASES: dict[str, tuple[dict[str, str], str | None, tuple[str, str]]] = {
    "unset": ({}, None, (BROKER_URL, BROKER_URL)),
    "stale default": (
        {"AGENT_SECRETS_URL": STALE_URL, "DOTFILES_AGENT_SECRETS_URL": STALE_URL},
        None,
        (BROKER_URL, BROKER_URL),
    ),
    "chosen URL": ({"AGENT_SECRETS_URL": CHOSEN_URL}, None, (CHOSEN_URL, "unset")),
    "chosen URL over a recorded default": (
        {"AGENT_SECRETS_URL": CHOSEN_URL, "DOTFILES_AGENT_SECRETS_URL": BROKER_URL},
        None,
        (CHOSEN_URL, BROKER_URL),
    ),
    "env.local": ({}, LOCAL_URL, (LOCAL_URL, LOCAL_URL)),
    "env.local over a stale default": (
        {"AGENT_SECRETS_URL": STALE_URL, "DOTFILES_AGENT_SECRETS_URL": STALE_URL},
        LOCAL_URL,
        (LOCAL_URL, LOCAL_URL),
    ),
}


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def write_env_local(home: Path, url: str | None) -> None:
    """~/.config/agent-secrets/env.local naming url, or no env.local at all."""
    path = home / ".config" / "agent-secrets" / "env.local"
    if url is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"AGENT_SECRETS_URL={url}\n", encoding="utf-8")


AGENT_SECRETS_STUB = r"""
case "$1" in
    machine)
        if [[ "$2" == login ]]; then
            echo "LOGIN URL=${AGENT_SECRETS_URL:-unset} MARK=${DOTFILES_AGENT_SECRETS_URL:-unset}"
            exit 0
        fi
        echo login-status >>"$STUB_LOG"
        # The first call after a pin bump: mise's auto-install progress on stderr, before the state.
        [[ -n "${STUB_AUTOINSTALL:-}" ]] && echo "mise agent-secrets@legion-envoy-v9.9.9 [1/3] download agent-secrets-amd64.tar.gz" >&2
        case "${STUB_LOGIN_STATE:-none}" in
            issued) echo issued; exit 0 ;;
            unreachable) echo "agent-secrets machine login-status: dial unix $AGENT_SECRETS_HELPER_SOCK: connect: no such file or directory" >&2; exit 1 ;;
            broken) echo "mise ERROR Tool not installed for shim: agent-secrets" >&2; exit 1 ;;
            # A failed auto-install: progress first, the cause last, nothing on stdout.
            installfail) echo "mise agent-secrets@legion-envoy-v9.9.9 [1/3] download agent-secrets-amd64.tar.gz" >&2; echo "mise ERROR Failed to install github:sjawhar/legion@legion-envoy-v9.9.9: checksum mismatch" >&2; exit 1 ;;
            # The legion-envoy-v9.0.0 client prints the state on stdout and what to do about it on
            # stderr (cmd/agent-secrets/machine.go, cmdMachineLoginStatus, at 011b572a).
            pending) echo pending; echo "agent-secrets machine login-status: a machine login is waiting for approval (code ABCD-EFGH)" >&2; exit 1 ;;
            none) echo none; echo "agent-secrets machine login-status: no machine login has run on this helper; run: agent-secrets machine login" >&2; exit 1 ;;
            *) echo "$STUB_LOGIN_STATE"; echo "agent-secrets machine login-status: the last machine login is $STUB_LOGIN_STATE; run: agent-secrets machine login" >&2; exit 1 ;;
        esac
        ;;
    register)
        shift
        flags=()
        while [[ "$1" != -- ]]; do flags+=("$1"); shift; done
        shift
        echo "REGISTER ${flags[*]} SOCK=${AGENT_SECRETS_HELPER_SOCK:-unset} URL=${AGENT_SECRETS_URL:-unset} MARK=${DOTFILES_AGENT_SECRETS_URL:-unset}"
        exec "$@"
        ;;
esac
echo "unexpected agent-secrets $*" >&2
exit 99
"""


# name -> (argv, the line the agent stub prints once it runs)
LAUNCHERS: dict[str, tuple[list[str], str]] = {
    "omp": ([str(DOTFILES / "shims" / "omp"), "--version"], "AGENT omp --version"),
    "cld": ([str(DOTFILES / "scripts" / "cld"), "--version"], "AGENT claude"),
}


class AgentSecretsSession(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        self.stub_dir = self.root / "bin"
        self.stub_dir.mkdir()
        self.log = self.root / "agent-secrets.log"
        self.sock = self.root / "run" / "agent-secrets" / "helper.sock"
        write_stub(self.stub_dir, "agent-secrets", AGENT_SECRETS_STUB)
        # The agent reports its pid: registration must keep the session's.
        write_stub(self.stub_dir, "agent", 'echo "AGENT pid=$$ $*"')
        # shims/omp gets the pinned release's install dir on PATH from `mise env -s bash`; cld
        # execs its agent by name.
        tool_dir = self.home / ".mise" / "installs" / "github-sjawhar-oh-my-pi" / "1.0.0" / "bin"
        tool_dir.mkdir(parents=True)
        write_stub(tool_dir, "omp", 'echo "AGENT omp $*"')
        write_stub(self.stub_dir, "mise", f"echo 'export PATH=\"{tool_dir}:$PATH\"'")
        write_stub(self.stub_dir, "claude", 'echo "AGENT claude"')
        self.env = {
            "DOTFILES_DIR": str(DOTFILES),
            "HOME": str(self.home),
            "PATH": f"{self.stub_dir}:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_RUNTIME_DIR": str(self.root / "run"),
            "STUB_LOG": str(self.log),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def install_helper_unit(self) -> None:
        unit = self.home / ".config" / "systemd" / "user" / "agent-secrets-helper.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("", encoding="utf-8")

    def session(self, **extra: str) -> tuple[subprocess.CompletedProcess[str], int]:
        proc = subprocess.Popen(
            [str(SESSION), "agent", "--flag"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**self.env, **extra},
        )
        out, err = proc.communicate(timeout=60)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), proc.pid

    def status_calls(self) -> int:
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def test_credential_issued_registers_and_waits_keeping_the_pid(self) -> None:
        self.install_helper_unit()
        for extra in ({}, {"STUB_AUTOINSTALL": "1"}):
            with self.subTest(**extra):
                result, pid = self.session(STUB_LOGIN_STATE="issued", **extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.splitlines(),
                    [
                        f"REGISTER --wait 10 --exec SOCK={self.sock} URL={BROKER_URL} MARK={BROKER_URL}",
                        f"AGENT pid={pid} --flag",
                    ],
                )
                self.assertEqual(result.stderr, "")

    def test_caller_socket_and_url_are_kept(self) -> None:
        self.install_helper_unit()
        result, _ = self.session(
            STUB_LOGIN_STATE="issued",
            AGENT_SECRETS_HELPER_SOCK="/elsewhere/helper.sock",
            AGENT_SECRETS_URL="https://b.example",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines()[0],
            "REGISTER --wait 10 --exec SOCK=/elsewhere/helper.sock URL=https://b.example MARK=unset",
        )

    def test_url_follows_broker_env_unless_the_caller_chose_one(self) -> None:
        self.install_helper_unit()
        for case, (caller, local, (url, mark)) in URL_CASES.items():
            with self.subTest(case=case):
                write_env_local(self.home, local)
                result, _ = self.session(STUB_LOGIN_STATE="issued", **caller)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.splitlines()[0],
                    f"REGISTER --wait 10 --exec SOCK={self.sock} URL={url} MARK={mark}",
                )

    def test_no_credential_registers_without_waiting(self) -> None:
        """Every state but issued; stderr around the state (auto-install, #1589's remedy) aside."""
        self.install_helper_unit()
        for state in ("none", "pending", "denied", "expired"):
            for extra in ({}, {"STUB_AUTOINSTALL": "1"}):
                with self.subTest(state=state, **extra):
                    result, pid = self.session(STUB_LOGIN_STATE=state, **extra)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        result.stdout.splitlines(),
                        [
                            f"REGISTER --exec SOCK={self.sock} URL={BROKER_URL} MARK={BROKER_URL}",
                            f"AGENT pid={pid} --flag",
                        ],
                    )
                    self.assertEqual(result.stderr, "")

    def test_no_state_launches_unregistered_and_says_why(self) -> None:
        """A stopped helper, or a client that cannot run, costs the launch nothing."""
        self.install_helper_unit()
        for state, cause in (
            ("unreachable", "connect: no such file or directory"),
            ("broken", "Tool not installed for shim: agent-secrets"),
            ("installfail", "Failed to install github:sjawhar/legion@legion-envoy-v9.9.9"),
        ):
            with self.subTest(state=state):
                result, pid = self.session(STUB_LOGIN_STATE=state)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} --flag"])
                self.assertIn(cause, result.stderr)
                self.assertNotIn("[1/3] download", result.stderr)

    def test_missing_client_launches_unregistered(self) -> None:
        self.install_helper_unit()
        (self.stub_dir / "agent-secrets").unlink()
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} --flag"])
        self.assertIn("agent-secrets is not on PATH", result.stderr)

    def test_a_closed_stderr_still_launches_unregistered(self) -> None:
        """Both unregistered paths write one stderr line first; under set -e a closed stderr (2>&-)
        must not stop the launch there."""
        self.install_helper_unit()
        for case in ("no state", "no client"):
            with self.subTest(case=case):
                if case == "no client":
                    (self.stub_dir / "agent-secrets").unlink()
                result = subprocess.run(
                    ["sh", "-c", 'exec "$@" 2>&-', "sh", str(SESSION), "agent", "--flag"],
                    capture_output=True,
                    text=True,
                    env={**self.env, "STUB_LOGIN_STATE": "unreachable"},
                    check=False,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stdout)
                lines = result.stdout.splitlines()
                self.assertTrue(lines and lines[-1].startswith("AGENT pid="), result.stdout)

    def test_box_or_machine_without_the_helper_never_asks(self) -> None:
        cases = {
            "no helper unit": {},
            "box": {"AGENT_SECRETS_KEY_DIR": str(self.root / "keys")},
        }
        for name, extra in cases.items():
            with self.subTest(case=name):
                if name == "box":
                    self.install_helper_unit()
                result, pid = self.session(STUB_LOGIN_STATE="issued", **extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} --flag"])
                self.assertEqual(result.stderr, "")
        self.assertEqual(self.status_calls(), 0)

    def test_usage(self) -> None:
        result = subprocess.run(
            [str(SESSION)], capture_output=True, text=True, env=self.env, check=False, timeout=30
        )
        self.assertEqual(result.returncode, 2)

    def test_login_refuses_a_github_login_before_writing_the_operator(self) -> None:
        """With the client and the helper's unit both answering, only the email check stands
        between a GitHub login and the operator file."""
        write_stub(self.stub_dir, "systemctl", "exit 0")
        result = subprocess.run(
            [str(LOGIN), "sjawhar"],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("'sjawhar' is not an email", result.stderr)
        self.assertFalse((self.home / ".config" / "agent-secrets" / "operator").exists())

    def test_login_url_follows_broker_env_unless_the_caller_chose_one(self) -> None:
        """The login reaches `agent-secrets machine login` once the helper's socket is there."""
        write_stub(self.stub_dir, "systemctl", "exit 0")
        self.sock.parent.mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.sock))
        for case, (caller, local, (url, mark)) in URL_CASES.items():
            with self.subTest(case=case):
                write_env_local(self.home, local)
                result = subprocess.run(
                    [str(LOGIN), "operator@example.com"],
                    capture_output=True,
                    text=True,
                    env={**self.env, **caller},
                    check=False,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [f"LOGIN URL={url} MARK={mark}"])

    def test_each_launcher_registers_its_agent(self) -> None:
        self.install_helper_unit()
        for name, (argv, agent_line) in LAUNCHERS.items():
            with self.subTest(launcher=name):
                result = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    env={**self.env, "STUB_LOGIN_STATE": "issued"},
                    check=False,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(
                    lines[0],
                    f"REGISTER --wait 10 --exec SOCK={self.sock} URL={BROKER_URL} MARK={BROKER_URL}",
                )
                self.assertTrue(lines[1].startswith(agent_line), result.stdout)


# The pod's agent-secrets: login-status answers once the stub helper has started (helper-up), with
# the state in `state`; a login records the Dispatch address it got and the helper socket it dials
# (AGENT_SECRETS_HELPER_SOCK, else the client's default under XDG_RUNTIME_DIR), prints a code and
# leaves the login pending; register prints its flags and the environment the agent's client reads;
# enroll --pod records its arguments, one per bracket, and the key dir it got, then enrolls unless
# STUB_ENROLL_REFUSED is set, when it exits 1 with a progress line and the broker's refusal last.
POD_AGENT_SECRETS_STUB = r"""
case "$1 ${2:-}" in
    "machine login-status")
        echo login-status >>"$STUB_ROOT/calls"
        [[ -e "$STUB_ROOT/helper-up" ]] || { echo "agent-secrets machine login-status: dial unix $AGENT_SECRETS_HELPER_SOCK: connect: no such file or directory" >&2; exit 1; }
        cat "$STUB_ROOT/state" 2>/dev/null || echo none
        exit 0
        ;;
    "machine login")
        echo "LOGIN APPROVE=${AGENT_SECRETS_APPROVE_URL:-unset} SOCK=${AGENT_SECRETS_HELPER_SOCK:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/agent-secrets/helper.sock}" >>"$STUB_ROOT/logins"
        echo "machine login code: TEST-CODE"
        echo "enter it at ${AGENT_SECRETS_APPROVE_URL:-<Dispatch>}/credentials/machine"
        echo pending >"$STUB_ROOT/state"
        exit 0
        ;;
    register\ *)
        shift
        flags=()
        while [[ "$1" != -- ]]; do flags+=("$1"); shift; done
        shift
        echo "REGISTER ${flags[*]} KEYDIR=${AGENT_SECRETS_KEY_DIR:-unset} SOCK=${AGENT_SECRETS_HELPER_SOCK:-unset}"
        exec "$@"
        ;;
    "enroll --pod")
        shift
        { printf 'ENROLL'; printf ' [%s]' "$@"; echo " KEYDIR=${AGENT_SECRETS_KEY_DIR:-unset}"; } >>"$STUB_ROOT/enrolls"
        if [[ -n "${STUB_ENROLL_REFUSED:-}" ]]; then
            echo "mise agent-secrets@legion-envoy-v9.9.9 [1/3] download agent-secrets-amd64.tar.gz" >&2
            echo "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) could not log in: HTTP 403 PERSON_NOT_ENTITLED: the pod's owner is not a member of its namespace's roster group now: the roster group engineering@theorem.dev of the namespace \"engineering\" does not list nobody-x@theorem.dev (the owner of the pod engineering/agent-session-x); asked https://broker.example" >&2
            exit 1
        fi
        echo "agent-secrets enroll --pod: enrolled; keep this lease alive with: AGENT_SECRETS_KEY_DIR=dir agent-secrets renew --pod-token-file file" >&2
        echo enr_test
        exit 0
        ;;
esac
echo "unexpected agent-secrets $*" >&2
exit 99
"""

# The pod's agent-secrets-helper: `serve` records its environment and, unless STUB_HELPER_DEAD is
# set, answers from then on.
POD_HELPER_STUB = r"""
[[ "$1" == serve ]] || exit 99
echo "SERVE MACHINE_FILE=${AGENT_SECRETS_MACHINE_FILE:-unset} IDENTITY=${AGENT_SECRETS_MACHINE_IDENTITY:-unset} TOKEN_FILE=${AGENT_SECRETS_MACHINE_TOKEN_FILE:-unset} KEYDIR=${AGENT_SECRETS_KEY_DIR:-unset} XDG=${XDG_RUNTIME_DIR:-unset}" >>"$STUB_ROOT/serves"
[[ -n "${STUB_HELPER_DEAD:-}" ]] || touch "$STUB_ROOT/helper-up"
"""


def encode_part(value: object) -> str:
    """One part of a JWT: compact JSON, base64url without padding."""
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def pod_token(subject: str, pod: str = "agent-session-x") -> str:
    """A projected token's shape (header.claims.signature) whose claims name subject and the pod
    named pod. Its signature is no signature: the session verifies nothing, and the broker verifies
    the token. Nine of ~ and nine of ? hold a run of three at each offset, which base64url writes as
    - and _, the two letters it does not share with base64, so the claims carry both."""
    claims = {
        "aud": ["agent-secrets"],
        "iss": "https://container.googleapis.com/v1/projects/theorem-agent-infra/locations/us-central1/clusters/theorem-us-central1",
        "sub": subject,
        "kubernetes.io": {"namespace": subject.split(":")[2], "pod": {"name": pod, "uid": "5a1d"}},
        "jti": "~~~~~~~~~?????????",
    }
    return f"{encode_part({'alg': 'RS256', 'kid': 'test'})}.{encode_part(claims)}.c2lnbmF0dXJl"


class PodHelper(unittest.TestCase):
    """A pod of Sami's image (DOTFILES_AGENT_SECRETS_POD_DIR, with a broker in AGENT_SECRETS_URL).
    When its projected token names a role pod's account, agent-session of the role namespace
    engineering or research, the session enrolls the pod with `enroll --pod` and the agent keeps the
    pod's key dir. In an agent box (AGENTBOX_BOX) whose key dir holds its enrollment, or the
    launcher's marker that it is on its way, the agent keeps the key dir and nothing registers.
    Otherwise, with one line on stderr that says why, it starts the pod's own helper unless it
    answers and registers with the pod's key dir unset. It files no machine login: while the helper
    holds none and none is pending, one more line names the command that starts one on purpose. A
    helper that never answers leaves the agent the pod's identity."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        stub_dir = self.root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "agent-secrets", POD_AGENT_SECRETS_STUB)
        write_stub(stub_dir, "agent-secrets-helper", POD_HELPER_STUB)
        write_stub(
            stub_dir,
            "agent",
            'date +%s%N >"$STUB_ROOT/agent-at"; echo "AGENT pid=$$ KEYDIR=${AGENT_SECRETS_KEY_DIR:-unset}"',
        )
        self.pod_dir = self.root / "work" / ".agent-secrets"
        self.run_dir = self.root / "run"
        self.sock = self.run_dir / "agent-secrets" / "helper.sock"
        self.key_dir = self.root / "pod-keys"
        # Where the pod's projected token is read. A pod of today's template mounts none there, so
        # setUp writes none: each case that needs one writes it (write_token).
        self.token = self.root / "pod-token"
        self.env = {
            "DOTFILES_DIR": str(DOTFILES),
            "HOME": str(self.home),
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(self.run_dir),
            "STUB_ROOT": str(self.root),
            "DOTFILES_AGENT_SECRETS_POD_DIR": str(self.pod_dir),
            "AGENT_SECRETS_URL": "https://broker.example",
            "AGENT_SECRETS_KEY_DIR": str(self.key_dir),
            "AGENT_SECRETS_MACHINE_IDENTITY": "kubernetes",
            "AGENT_SECRETS_MACHINE_TOKEN_FILE": str(self.root / "token"),
            "DISPATCH_PUBLIC_URL": "https://dispatch.example",
            "DOTFILES_AGENT_SECRETS_POD_TOKEN_FILE": str(self.token),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def session(self, **extra: str) -> tuple[subprocess.CompletedProcess[str], int]:
        proc = subprocess.Popen(
            [str(SESSION), "agent"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**self.env, **extra},
        )
        out, err = proc.communicate(timeout=60)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), proc.pid

    def lines(self, name: str) -> list[str]:
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def helper_answers(self, state: str) -> None:
        (self.root / "helper-up").touch()
        (self.root / "state").write_text(f"{state}\n")

    def test_starts_the_helper_and_no_login_and_registers_as_the_helper(self) -> None:
        """A new pod's helper holds no login. The start files none (one filed at each start reached
        Sami's Inbox with its code only in the pod's log, and lapsed before anyone typed it), says
        how to start one, and the agent registers without waiting."""
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.lines("serves"),
            [f"SERVE MACHINE_FILE={self.pod_dir}/machine.json IDENTITY=unset TOKEN_FILE=unset KEYDIR=unset XDG={self.run_dir}"],
        )
        self.assertEqual(self.lines("logins"), [])
        self.assertFalse((self.pod_dir / "machine-login.txt").exists())
        self.assertEqual(
            result.stderr.splitlines(),
            [self.not_enrolled(f"this pod has no readable projected token at {self.token}"), self.no_login()],
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [f"REGISTER --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
        )

    def test_an_issued_login_starts_nothing_and_registers_waiting(self) -> None:
        self.helper_answers("issued")
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("serves"), [])
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(f"this pod has no readable projected token at {self.token}")])
        self.assertEqual(
            result.stdout.splitlines(),
            [f"REGISTER --wait 10 --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
        )

    def test_a_pending_login_starts_no_second_one(self) -> None:
        self.helper_answers("pending")
        result, _ = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("serves"), [])
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(result.stdout.splitlines()[0], f"REGISTER --exec KEYDIR=unset SOCK={self.sock}")
        self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(f"this pod has no readable projected token at {self.token}")])

    def test_a_pod_that_does_not_enroll_says_only_what_is_true_of_its_login(self) -> None:
        """The line that says why the pod does not enroll as its owner names the helper and claims
        nothing of a machine login: the start learns the login's state only once the helper
        answers. The command that starts a login is on stderr exactly when the helper holds none and
        none is pending."""
        why = f"this pod has no readable projected token at {self.token}"
        for state in ("none", "denied", "expired", "issued", "pending"):
            with self.subTest(state=state):
                self.helper_answers(state)
                result, _ = self.session()
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stderr.splitlines()
                self.assertIn(why, lines[0])
                self.assertIn("helper", lines[0])
                self.assertNotIn("machine login", lines[0])
                commands = [line for line in lines if line.endswith(" agent-secrets machine login")]
                self.assertEqual(len(commands), 0 if state in ("issued", "pending") else 1, lines)

    def test_a_lapsed_login_starts_none_and_says_how_to_start_one(self) -> None:
        for state in ("none", "denied", "expired"):
            with self.subTest(state=state):
                (self.root / "logins").unlink(missing_ok=True)
                self.helper_answers(state)
                result, _ = self.session()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lines("serves"), [])
                self.assertEqual(self.lines("logins"), [])
                self.assertEqual(
                    result.stderr.splitlines(),
                    [self.not_enrolled(f"this pod has no readable projected token at {self.token}"), self.no_login()],
                )
                self.assertEqual(result.stdout.splitlines()[0], f"REGISTER --exec KEYDIR=unset SOCK={self.sock}")

    def test_the_command_it_names_starts_a_login_at_the_pods_helper(self) -> None:
        """Run as the line prints it, from a shell with none of the pod's settings (as kubectl exec
        gives), the command dials the socket the start's helper serves (the client's default under
        XDG_RUNTIME_DIR) and names Dispatch: AGENT_SECRETS_APPROVE_URL where the pod sets it, else
        DISPATCH_PUBLIC_URL; with neither, the command sets no address."""
        cases: dict[str, tuple[dict[str, str], str | None]] = {
            "DISPATCH_PUBLIC_URL": ({}, "https://dispatch.example"),
            "AGENT_SECRETS_APPROVE_URL": ({"AGENT_SECRETS_APPROVE_URL": "https://approve.example"}, "https://approve.example"),
            "neither": ({"DISPATCH_PUBLIC_URL": ""}, None),
        }
        self.helper_answers("none")
        for case, (extra, approve) in cases.items():
            with self.subTest(case=case):
                (self.root / "logins").unlink(missing_ok=True)
                (self.root / "state").write_text("none\n")
                result, _ = self.session(**extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lines("logins"), [])
                line = result.stderr.splitlines()[-1]
                self.assertEqual(line, self.no_login(approve))
                command = line.split("run in the pod: ", 1)[1]
                login = subprocess.run(
                    ["bash", "-c", command],
                    capture_output=True,
                    text=True,
                    env={"PATH": self.env["PATH"], "HOME": str(self.home), "STUB_ROOT": str(self.root)},
                    check=False,
                    timeout=60,
                )
                self.assertEqual(login.returncode, 0, login.stderr)
                self.assertIn("machine login code: TEST-CODE", login.stdout)
                self.assertEqual(self.lines("logins"), [f"LOGIN APPROVE={approve or 'unset'} SOCK={self.sock}"])

    def test_a_helper_that_never_answers_leaves_the_pod_identity(self) -> None:
        result, pid = self.session(STUB_HELPER_DEAD="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={self.key_dir}"])
        self.assertEqual(
            result.stderr.splitlines(),
            [
                self.not_enrolled(f"this pod has no readable projected token at {self.token}"),
                f"agent-secrets-session: this pod's agent-secrets helper is not running: it did not answer ({self.pod_dir}/helper.log); this session acts as the pod",
            ],
        )

    def test_storage_that_cannot_be_made_says_so_once_and_leaves_the_pod_identity(self) -> None:
        blocker = self.root / "work"
        blocker.write_text("a file where the pod's directory goes\n")
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("serves"), [])
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={self.key_dir}"])
        self.assertEqual(
            result.stderr.splitlines(),
            [
                self.not_enrolled(f"this pod has no readable projected token at {self.token}"),
                f"agent-secrets-session: this pod's agent-secrets helper is not running: {self.pod_dir} or {self.run_dir} cannot be made; this session acts as the pod",
            ],
        )

    def write_token(self, token: str) -> None:
        self.token.write_text(f"{token}\n")

    @staticmethod
    def not_enrolled(why: str) -> str:
        """The one line a pod that does not enroll as its owner prints before its helper starts."""
        return f"agent-secrets-session: this pod does not enroll as its owner: {why}; it uses its own agent-secrets helper"

    @staticmethod
    def not_a_role_pod(subject: str) -> str:
        """Why a pod whose token names subject, no role pod's account, does not enroll."""
        return f"this pod's projected token names {subject}, not a role pod's account, agent-session of the role namespace engineering or research"

    def no_login(self, approve: str | None = "https://dispatch.example") -> str:
        """The line a pod start prints while its helper holds no machine login and none is pending:
        the command that starts one, with the pod's runtime dir and Dispatch's address."""
        url = f" AGENT_SECRETS_APPROVE_URL={approve}" if approve else ""
        return (
            "agent-secrets-session: this pod's helper holds no machine login; to start one, run in the pod: "
            f"XDG_RUNTIME_DIR={self.run_dir}{url} agent-secrets machine login"
        )

    def test_a_role_pod_enrolls_itself_and_starts_no_machine_login(self) -> None:
        """The token names the account agent-session of a role namespace, engineering or research
        (INFRA-9191 S30): the session enrolls the pod into its key dir with no --service (the broker
        reads the person from the pod's owner label) and with AGENT_SECRETS_PROJECTS as --projects
        where it is set, and the agent keeps that key dir. No helper starts, login-status is never
        asked, and no machine login waits for Sami."""
        cases = {
            "system:serviceaccount:engineering:agent-session": ("agent-session-x", "INFRA SAMI"),
            "system:serviceaccount:research:agent-session": ("agent-session-xy", None),
        }
        residues: set[int] = set()
        for subject, (pod, projects) in cases.items():
            with self.subTest(subject=subject):
                (self.root / "enrolls").unlink(missing_ok=True)
                token = pod_token(subject, pod)
                claims = token.split(".")[1]
                self.assertLessEqual({"-", "_"}, set(claims))
                residues.add(len(claims) % 4)
                self.write_token(token)
                result, pid = self.session(**({"AGENT_SECRETS_PROJECTS": projects} if projects else {}))
                self.assertEqual(result.returncode, 0, result.stderr)
                flags = f"[--pod] [--pod-token-file] [{self.token}] [--out] [{self.key_dir}]"
                if projects:
                    flags += f" [--projects] [{projects}]"
                self.assertEqual(self.lines("enrolls"), [f"ENROLL {flags} KEYDIR=unset"])
                self.assertEqual(self.lines("calls"), [])
                self.assertEqual(self.lines("serves"), [])
                self.assertEqual(self.lines("logins"), [])
                self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={self.key_dir}"])
                self.assertEqual(result.stderr, "")
        # The two claims need two and one = of padding (the pods' names differ in length for it), so
        # the session's padding is exercised both ways.
        self.assertEqual(residues, {2, 3})

    def test_a_pod_of_the_legacy_namespace_keeps_the_helper_and_says_why(self) -> None:
        """agent-sessions, the namespace of today's template, runs its pods as agent-session too, and
        is no role namespace: the broker's roster setting (BROKER_PERSON_ROSTER_GROUPS) names no
        group for it, so the broker takes no person from a pod there. The pod keeps today's path: no
        enrollment, and the helper, with no machine login filed, after one line naming the account."""
        subject = "system:serviceaccount:agent-sessions:agent-session"
        self.write_token(pod_token(subject))
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("enrolls"), [])
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(self.not_a_role_pod(subject)), self.no_login()])
        self.assertEqual(
            result.stdout.splitlines(),
            [f"REGISTER --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
        )

    def test_another_account_keeps_the_helper_and_says_why(self) -> None:
        """A box account's pod, which mounts its token where a role pod does, and a person's own
        account of the previous design (person-<name>, which INFRA-4518's design version 8 removed):
        no enrollment, and the helper, with no machine login filed, after one line naming the
        account."""
        self.helper_answers("issued")
        for subject in (
            "system:serviceaccount:agent-sessions:dev-box",
            "system:serviceaccount:engineering:person-sami",
        ):
            with self.subTest(subject=subject):
                self.write_token(pod_token(subject))
                result, pid = self.session()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lines("enrolls"), [])
                self.assertEqual(self.lines("logins"), [])
                self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(self.not_a_role_pod(subject))])
                self.assertEqual(
                    result.stdout.splitlines(),
                    [f"REGISTER --wait 10 --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
                )

    def test_accounts_that_only_look_like_a_role_pods_do_not_enroll(self) -> None:
        """A suffix or a prefix on the account or on the namespace, the two swapped, the plural
        group form, a subject with one part more, and trial, which has no role pods yet (the broker
        refuses a roster for it)."""
        self.helper_answers("issued")
        for subject in (
            "system:serviceaccount:engineering:agent-session-x",
            "system:serviceaccount:engineering:not-agent-session",
            "system:serviceaccount:engineering-x:agent-session",
            "system:serviceaccount:xresearch:agent-session",
            "system:serviceaccount:agent-session:engineering",
            "system:serviceaccounts:engineering:agent-session",
            "system:serviceaccount:engineering:agent-session:x",
            "system:serviceaccount:trial:agent-session",
        ):
            with self.subTest(subject=subject):
                self.write_token(pod_token(subject))
                result, _ = self.session()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lines("enrolls"), [])
                self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(self.not_a_role_pod(subject))])
                self.assertEqual(result.stdout.splitlines()[0], f"REGISTER --wait 10 --exec KEYDIR=unset SOCK={self.sock}")

    def test_a_malformed_token_keeps_the_helper_and_says_why(self) -> None:
        self.write_token("not-a-jwt")
        result, pid = self.session()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("enrolls"), [])
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(
            result.stderr.splitlines()[0],
            self.not_enrolled(f"this pod's projected token at {self.token} is not a JWT"),
        )
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")

    def test_each_unreadable_token_says_why_and_never_prints_the_token(self) -> None:
        header = encode_part({"alg": "RS256"})
        cases = {
            "claims that are not base64url": (
                f"{header}.!!!!.c2ln",
                f"the claims of this pod's projected token at {self.token} are not base64url",
            ),
            "claims with no subject": (
                f"{header}.{encode_part({'aud': ['agent-secrets']})}.c2ln",
                f"the claims of this pod's projected token at {self.token} name no subject (sub)",
            ),
            "claims that decode to NUL bytes": (
                f"{header}.AAAA.c2ln",
                f"the claims of this pod's projected token at {self.token} name no subject (sub)",
            ),
        }
        self.helper_answers("issued")
        for case, (token, why) in cases.items():
            with self.subTest(case=case):
                self.write_token(token)
                result, _ = self.session()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lines("enrolls"), [])
                self.assertEqual(result.stderr.splitlines(), [self.not_enrolled(why)])
                self.assertNotIn(token, result.stderr)

    def test_a_refused_enrollment_keeps_the_helper_and_says_why(self) -> None:
        """The broker refuses the role pod (its owner is no member of its namespace's roster group):
        the line ends with the refusal, enroll's last line, and the helper starts, with no machine
        login filed."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        result, pid = self.session(STUB_ENROLL_REFUSED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 1)
        self.assertEqual(self.lines("logins"), [])
        self.assertEqual(
            result.stderr.splitlines()[0],
            self.not_enrolled(
                f'agent-secrets enroll --pod as {subject} exited 1: agent-secrets enroll --pod: this pod (account {subject}, pod uid 5a1d) could not log in: HTTP 403 PERSON_NOT_ENTITLED: the pod\'s owner is not a member of its namespace\'s roster group now: the roster group engineering@theorem.dev of the namespace "engineering" does not list nobody-x@theorem.dev (the owner of the pod engineering/agent-session-x); asked https://broker.example'
            ),
        )
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")

    def test_no_broker_is_no_pod(self) -> None:
        env = dict(self.env)
        del env["AGENT_SECRETS_URL"]
        proc = subprocess.run(
            [str(SESSION), "agent"], capture_output=True, text=True, env=env, check=False, timeout=60
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines()[-1].split(" KEYDIR=")[1], str(self.key_dir))
        self.assertEqual(self.lines("calls"), [])
        self.assertEqual(self.lines("serves"), [])

    # An agent box of this image: scripts/agentbox's session_env sets AGENTBOX_BOX and
    # AGENT_SECRETS_KEY_DIR, and the image itself sets DOTFILES_AGENT_SECRETS_POD_DIR.
    BOX: str = "agentbox-0123456789ab"
    # What a box's key dir holds (scripts/agentbox, enroll_attempts and enroll_failed): once enrolled,
    # the key and the enrollment id beside it; while the launcher enrolls, its marker alone.
    ENROLLED: dict[str, str] = {"key.pem": "-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----\n", "enrollment": "enr_box\n"}
    ENROLLING: dict[str, str] = {"enrollment.pending": ""}

    def key_dir_holding(self, name: str, files: dict[str, str]) -> Path:
        """A key dir of its own for one case, holding exactly files."""
        directory = self.root / f"keys-{name}"
        directory.mkdir()
        for file, text in files.items():
            _ = (directory / file).write_text(text)
        return directory

    def test_a_box_keeps_its_key_dir(self) -> None:
        """An agent box has no projected token, so the pod does not enroll as its owner. The
        launcher enrolls the box as its omp session, which binds the session's name to the person, and
        the broker refuses a trade of any other identity under that name. So while the key dir holds
        the enrollment, or the launcher's marker that it is on its way (a fresh box's omp starts
        before the launcher enrolls it), the agent keeps the key dir: no helper starts, nothing
        registers, and nothing is said."""
        for case, files in {"enrolled": self.ENROLLED, "enrolling": self.ENROLLING}.items():
            with self.subTest(case=case):
                keys = self.key_dir_holding(case, files)
                result, pid = self.session(AGENTBOX_BOX=self.BOX, AGENT_SECRETS_KEY_DIR=str(keys))
                self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(self.lines("enrolls"), [])
                self.assertEqual(self.lines("calls"), [])
                self.assertEqual(self.lines("serves"), [])

    def test_a_pod_with_an_enrolled_key_dir_keeps_its_helper(self) -> None:
        """With no AGENTBOX_BOX the same key dir is a Legion pod's own enrollment, and the pod
        registers with its helper with the key dir unset, as before."""
        self.helper_answers("issued")
        for case, files in {"enrolled": self.ENROLLED, "enrolling": self.ENROLLING}.items():
            with self.subTest(case=case):
                keys = self.key_dir_holding(case, files)
                result, pid = self.session(AGENT_SECRETS_KEY_DIR=str(keys))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.splitlines(),
                    [f"REGISTER --wait 10 --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
                )
                self.assertEqual(
                    result.stderr.splitlines(),
                    [self.not_enrolled(f"this pod has no readable projected token at {self.token}")],
                )

    def test_a_role_pod_enrolls_itself_over_an_enrolled_key_dir(self) -> None:
        """A role pod's own enrollment comes first, box or not: enroll --pod into the key dir, which
        the agent keeps, and no helper."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        for case, box in {"pod": {}, "box": {"AGENTBOX_BOX": self.BOX}}.items():
            with self.subTest(case=case):
                (self.root / "enrolls").unlink(missing_ok=True)
                keys = self.key_dir_holding(case, self.ENROLLED)
                result, pid = self.session(AGENT_SECRETS_KEY_DIR=str(keys), **box)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    self.lines("enrolls"),
                    [f"ENROLL [--pod] [--pod-token-file] [{self.token}] [--out] [{keys}] KEYDIR=unset"],
                )
                self.assertEqual(self.lines("serves"), [])
                self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"])
                self.assertEqual(result.stderr, "")

    def test_a_box_without_an_enrollment_keeps_the_pod_path(self) -> None:
        """A box with no broker identity (the host's helper held no launcher credential: no key, no
        marker), one whose enrollment failed (the launcher removed key.pem and the marker and left
        enrollment.error), and key dirs with a key but no enrollment id: the helper, with the key dir
        unset, as before."""
        self.helper_answers("issued")
        cases = {
            "empty": {},
            "failed": {"enrollment.error": "agent-secrets enroll failed: broker 503\n"},
            "key alone": {"key.pem": self.ENROLLED["key.pem"]},
            "empty enrollment": {"key.pem": self.ENROLLED["key.pem"], "enrollment": ""},
        }
        for case, files in cases.items():
            with self.subTest(case=case):
                keys = self.key_dir_holding(case.replace(" ", "-"), files)
                result, pid = self.session(AGENTBOX_BOX=self.BOX, AGENT_SECRETS_KEY_DIR=str(keys))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.splitlines(),
                    [f"REGISTER --wait 10 --exec KEYDIR=unset SOCK={self.sock}", f"AGENT pid={pid} KEYDIR=unset"],
                )
                self.assertEqual(
                    result.stderr.splitlines(),
                    [self.not_enrolled(f"this pod has no readable projected token at {self.token}")],
                )


class SourcedBrokerUrl(unittest.TestCase):
    """.bashrc, which every shell sources, and scripts/agentbox, sourced as its own tests source it:
    a child of the sourcing shell gets the URL and its record."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.home = root / "home"
        (self.home / ".config").mkdir(parents=True)
        # A DOTFILES_DIR holding only the real agent-secrets/, so .bashrc runs none of the
        # checkout's tools (bin/mise, dockerfunc).
        self.dotfiles = root / "dotfiles"
        self.dotfiles.mkdir()
        (self.dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def child_sees(self, path: Path, caller: dict[str, str]) -> str:
        script = (
            'source "$1"\n'
            "exec sh -c 'echo \"URL=${AGENT_SECRETS_URL-unset} MARK=${DOTFILES_AGENT_SECRETS_URL-unset}\"'"
        )
        result = subprocess.run(
            ["bash", "--norc", "-c", script, "--", str(path)],
            capture_output=True,
            text=True,
            env={
                "HOME": str(self.home),
                "PATH": "/usr/bin:/bin",
                "DOTFILES_DIR": str(self.dotfiles),
                **caller,
            },
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()[-1]

    def test_url_follows_broker_env_unless_the_caller_chose_one(self) -> None:
        for path in (BASHRC, AGENTBOX):
            for case, (caller, local, (url, mark)) in URL_CASES.items():
                with self.subTest(file=path.name, case=case):
                    write_env_local(self.home, local)
                    self.assertEqual(self.child_sees(path, caller), f"URL={url} MARK={mark}")


class HelperWrapper(unittest.TestCase):
    """agent-secrets/agent-secrets-helper, the unit's ExecStart: `serve` with no arguments, and any
    other subcommand passed through. A wrapper that always ran `serve` turned `agent-secrets-helper
    sessions` into a second helper that took the socket and re-pinned every live session."""

    def run_wrapper(self, *args: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            write_stub(root / "bin", "mise", 'shift 3; echo "HELPER $*"')
            result = subprocess.run(
                [str(HELPER_WRAPPER), *args],
                capture_output=True,
                text=True,
                env={"DOTFILES_DIR": str(root), "HOME": str(root), "PATH": "/usr/bin:/bin"},
                check=True,
                timeout=30,
            )
        return result.stdout.strip()

    def test_no_arguments_serves(self) -> None:
        self.assertEqual(self.run_wrapper(), "HELPER agent-secrets-helper serve")

    def test_a_subcommand_is_passed_through(self) -> None:
        self.assertEqual(self.run_wrapper("sessions"), "HELPER agent-secrets-helper sessions")


if __name__ == "__main__":
    unittest.main()
