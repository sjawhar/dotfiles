#!/usr/bin/env python3
"""scripts/agent-secrets-session in a pod or an agent box of Sami's image
(DOTFILES_AGENT_SECRETS_POD_DIR, with a broker in AGENT_SECRETS_URL).

In a role pod, whose projected token names the account agent-session of the role namespace
engineering or research, it enrolls the pod with `agent-secrets enroll --pod` and keeps the pod's
key dir. In an agent box (AGENTBOX_BOX) whose key dir holds its enrollment or the launcher's fresh
enrollment.pending, it keeps the key dir and registers nothing; any other box keeps the key dir with
no broker and no machine route, so Envoy refuses to connect, and starts no helper. In any other pod,
a pod of the legacy namespace agent-sessions among them, it starts the pod's own helper first, files
no machine login (it prints the command that starts one), and registers with the pod's key dir unset.

Technique: stub `agent-secrets`, `agent-secrets-helper` and the agent first on PATH, as
test_agent_secrets_launchers.py does for a host.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from scripts.tests.test_agent_secrets_launchers import DOTFILES, SESSION, write_stub


# The pod's agent-secrets: login-status answers once the stub helper has started (helper-up), with
# the state in `state`; a login records the Dispatch address it got and the helper socket it dials
# (AGENT_SECRETS_HELPER_SOCK, else the client's default under XDG_RUNTIME_DIR), prints a code and
# leaves the login pending; register prints its flags and the environment the agent's client reads;
# enroll --pod records its arguments, one per bracket, and the key dir it got, then enrolls unless
# STUB_ENROLL_REFUSED is set, when it exits 1 with a progress line and the broker's refusal last, or
# STUB_ENROLL_RATE_LIMITED is, when each of its first that many calls exits 1 with the broker's 429
# (as `HTTP 429:` with no reason where STUB_ENROLL_REDACTED is set, as the client prints it for a
# broker URL that holds user info), or STUB_ENROLL_LINE is, when it exits 1 with that line last.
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
        if [[ -n "${STUB_ENROLL_LINE:-}" ]]; then
            printf '%s\n' "$STUB_ENROLL_LINE" >&2
            exit 1
        fi
        if [[ -n "${STUB_ENROLL_REFUSED:-}" ]]; then
            echo "mise agent-secrets@legion-envoy-v9.9.9 [1/3] download agent-secrets-amd64.tar.gz" >&2
            echo "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) could not log in: HTTP 403 PERSON_NOT_ENTITLED: the pod's owner is not a member of its namespace's roster group now: the roster group engineering@theorem.dev of the namespace \"engineering\" does not list nobody-x@theorem.dev (the owner of the pod engineering/agent-session-x); asked https://broker.example" >&2
            exit 1
        fi
        if [[ -n "${STUB_ENROLL_RATE_LIMITED:-}" ]] && (( $(wc -l <"$STUB_ROOT/enrolls") <= STUB_ENROLL_RATE_LIMITED )); then
            if [[ -n "${STUB_ENROLL_REDACTED:-}" ]]; then
                echo "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) could not log in: HTTP 429: the broker URL holds user info, so its response is not shown" >&2
            else
                echo "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) could not log in: HTTP 429 RATE_LIMITED: too many token logins for this ServiceAccount; try again later; asked the broker AGENT_SECRETS_URL names" >&2
            fi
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
    launcher's fresh marker that it is on its way, the agent keeps the key dir and nothing registers;
    any other box fails closed. Otherwise, with one line on stderr that says why, it starts the pod's
    own helper unless it answers and registers with the pod's key dir unset. It files no machine
    login: while the helper holds none and none is pending, one more line names the command that
    starts one on purpose. A helper that never answers leaves the agent the pod's identity."""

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
            'date +%s%N >"$STUB_ROOT/agent-at"; env >"$STUB_ROOT/agent-env"; echo "AGENT pid=$$ KEYDIR=${AGENT_SECRETS_KEY_DIR:-unset}"',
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

    def session(self, *wrappers: str, **extra: str) -> tuple[subprocess.CompletedProcess[str], int]:
        """Run the wrapper on the agent stub; wrappers are argv words that come between them, such
        as a second wrapper the first one execs."""
        proc = subprocess.Popen(
            [str(SESSION), *wrappers, "agent"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**self.env, **extra},
        )
        out, err = proc.communicate(timeout=60)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), proc.pid

    def agent_env(self) -> dict[str, str]:
        """The environment the agent stub started with (its `env`, one NAME=value a line)."""
        lines = (self.root / "agent-env").read_text().splitlines()
        return {name: value for name, _, value in (line.partition("=") for line in lines)}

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

    # The broker's refusal of a role pod's login while too many pods of its one shared account log
    # in at once (a restart wave of engineering pods, 2026-12-24 15:45Z), as enroll's last line.
    RATE_LIMITED: str = (
        "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) "
        "could not log in: HTTP 429 RATE_LIMITED: too many token logins for this ServiceAccount; try again later; "
        "asked the broker AGENT_SECRETS_URL names"
    )

    def test_a_rate_limited_enroll_keeps_the_enrollment_the_pod_start_wrote(self) -> None:
        """The pod's start enrolls its key dir before omp starts (agent-infra sessions/workload's
        roleBrokerStep) and renews it. When this second enroll gets the broker's 429, the agent keeps
        that enrollment: no retry, no helper, no registration, and one line says so. Before, the
        agent fell to the pod's helper, which holds no machine login, and every broker call of the
        session failed."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        keys = self.key_dir_holding("started", self.ENROLLED)
        result, pid = self.session(
            STUB_ENROLL_RATE_LIMITED="99", AGENT_SECRETS_KEY_DIR=str(keys), DOTFILES_AGENT_SECRETS_ENROLL_RETRY_DELAYS="0 0"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 1)
        self.assertEqual(self.lines("serves"), [])
        self.assertEqual(self.lines("calls"), [])
        self.assertEqual(
            result.stderr.splitlines(),
            [
                f"agent-secrets-session: this pod's enroll did not complete (agent-secrets enroll --pod as {subject} exited 1: {self.RATE_LIMITED}); "
                f"it keeps the enrollment its start wrote in {keys}"
            ],
        )

    def test_a_rate_limited_enroll_with_no_enrollment_is_tried_again(self) -> None:
        """With no enrollment in the key dir to keep, a 429 is tried again after each wait of
        DOTFILES_AGENT_SECRETS_ENROLL_RETRY_DELAYS; the try that enrolls gives the agent the key dir,
        silently. Every try refused leaves the helper, as any other failed enroll does."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        result, pid = self.session(STUB_ENROLL_RATE_LIMITED="2", DOTFILES_AGENT_SECRETS_ENROLL_RETRY_DELAYS="0 0 0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 3)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={self.key_dir}"], result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.lines("serves"), [])
        (self.root / "enrolls").unlink()
        result, pid = self.session(STUB_ENROLL_RATE_LIMITED="99", DOTFILES_AGENT_SECRETS_ENROLL_RETRY_DELAYS="0 0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 3)
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertEqual(
            result.stderr.splitlines()[0],
            self.not_enrolled(f"agent-secrets enroll --pod as {subject} exited 1: {self.RATE_LIMITED}"),
        )
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")

    def test_a_rate_limited_enroll_whose_response_is_withheld_is_tried_again(self) -> None:
        """For a broker URL that holds user info the client prints `HTTP 429:` with no reason
        (cybermonklabs/legion packages/envoy/cmd/cipher/pod.go); that 429 is tried again too."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        result, pid = self.session(
            STUB_ENROLL_RATE_LIMITED="1", STUB_ENROLL_REDACTED="1", DOTFILES_AGENT_SECRETS_ENROLL_RETRY_DELAYS="0 0"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 2)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={self.key_dir}"], result.stderr)
        self.assertEqual(self.lines("serves"), [])

    def test_a_refused_enroll_keeps_nothing_of_the_start_enrollment(self) -> None:
        """A refusal (403 PERSON_NOT_ENTITLED here) over the start's enrollment keeps nothing of it:
        that enrollment may name an owner the pod no longer has. No retry; the agent takes the
        helper with the key dir unset, as before this change."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        keys = self.key_dir_holding("started-refused", self.ENROLLED)
        result, pid = self.session(STUB_ENROLL_REFUSED="1", AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("enrolls")), 1)
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertTrue(result.stderr.startswith("agent-secrets-session: this pod does not enroll as its owner: "), result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")

    def test_a_refused_enroll_with_no_helper_hands_on_no_key_dir(self) -> None:
        """When the helper does not answer either, a refused role pod's agent gets no key dir: the
        line says the session has no secrets-broker identity. A pod with no projected token keeps
        the earlier behavior, the pod's key dir (test_a_helper_that_never_answers_leaves_the_pod_identity)."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        keys = self.key_dir_holding("refused-dead", self.ENROLLED)
        result, pid = self.session(STUB_ENROLL_REFUSED="1", STUB_HELPER_DEAD="1", AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR=unset"], result.stderr)
        self.assertTrue(
            result.stderr.rstrip().endswith(
                f"agent-secrets-session: this pod's agent-secrets helper is not running: it did not answer ({self.pod_dir}/helper.log); this session has no secrets-broker identity"
            ),
            result.stderr,
        )

    def test_a_legacy_namespace_pod_never_keeps_an_enrollment_it_did_not_try(self) -> None:
        """The fallback is a role pod's alone: a pod of the legacy namespace agent-sessions, over a
        key dir holding an enrollment, still takes the helper (test_a_pod_with_an_enrolled_key_dir_keeps_its_helper
        covers no token at all, and the box tests cover AGENTBOX_BOX)."""
        subject = "system:serviceaccount:agent-sessions:agent-session"
        self.write_token(pod_token(subject))
        keys = self.key_dir_holding("legacy", self.ENROLLED)
        result, pid = self.session(AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines("enrolls"), [])
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")

    # enroll's last line for a role pod, as cybermonklabs/legion packages/envoy/cmd/cipher/pod.go's
    # podRefusal writes it, with the given words after "could not log in: ".
    @staticmethod
    def enroll_line(words: str) -> str:
        return (
            "agent-secrets enroll --pod: this pod (account system:serviceaccount:engineering:agent-session, pod uid 5a1d) "
            f"could not log in: {words}; asked the broker AGENT_SECRETS_URL names"
        )

    def test_a_refusal_that_mentions_a_5xx_is_still_a_refusal(self) -> None:
        """The status is the one right after "could not log in:": a 403 whose message names an
        earlier 503 keeps nothing of the start's enrollment, while an outage the client waited out
        (`the broker could not serve the call (HTTP 503 …)`) keeps it."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        keys = self.key_dir_holding("refused-503", self.ENROLLED)
        refused = self.enroll_line("HTTP 403 POD_UNOWNED: owner not found; upstream reported HTTP 503 earlier")
        result, pid = self.session(STUB_ENROLL_LINE=refused, AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("serves")), 1)
        self.assertEqual(result.stdout.splitlines()[-1], f"AGENT pid={pid} KEYDIR=unset")
        (self.root / "serves").unlink()
        outage = self.enroll_line(
            "the broker could not serve the call (HTTP 503 UNAVAILABLE: database); tried for 2m0s, and the wait "
            "of 30s the broker asked for runs past the 2m0s enroll --pod waits out an outage for"
        )
        result, pid = self.session(STUB_ENROLL_LINE=outage, AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
        self.assertEqual(self.lines("serves"), [])

    def test_a_refused_key_dir_that_is_the_clients_default_gets_no_broker(self) -> None:
        """With AGENT_SECRETS_KEY_DIR unset the client reads $XDG_RUNTIME_DIR/agent-secrets, and it
        reads the broker's address from its own settings file where the environment names none. A
        refused pod whose key dir is that directory would still sign with the refused enrollment.
        So the agent's key dir becomes one that holds only enrollment.error, which the client refuses
        outright (cybermonklabs/legion cipher/chain.go, unfinishedEnrollment); AGENT_SECRETS_URL is
        unset and NATS_AUTH=broker; no helper starts; one line says why. The same refusal over another
        directory takes the helper (test_a_refused_enroll_keeps_nothing_of_the_start_enrollment)."""
        subject = "system:serviceaccount:engineering:agent-session"
        self.write_token(pod_token(subject))
        keys = self.run_dir / "agent-secrets"
        keys.mkdir(parents=True)
        for name, text in self.ENROLLED.items():
            (keys / name).write_text(text)
        refused = self.pod_dir / "refused-key-dir"
        result, pid = self.session(STUB_ENROLL_REFUSED="1", AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={refused}"], result.stderr)
        self.assertEqual(sorted(p.name for p in refused.iterdir()), ["enrollment.error"])
        self.assertIn("PERSON_NOT_ENTITLED", (refused / "enrollment.error").read_text())
        self.assertEqual(sorted(p.name for p in keys.iterdir()), sorted(self.ENROLLED), "the start's files stay as they were")
        self.assertEqual(self.lines("serves"), [])
        given = self.agent_env()
        self.assertNotIn("AGENT_SECRETS_URL", given)
        self.assertEqual(given.get("NATS_AUTH"), "broker")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("is the one the agent-secrets client reads by default", result.stderr)

    def refused_in_the_default_dir(self) -> Path:
        """A refused role pod whose key dir is the client's default and holds the start's files."""
        self.write_token(pod_token("system:serviceaccount:engineering:agent-session"))
        keys = self.run_dir / "agent-secrets"
        keys.mkdir(parents=True)
        for name, text in self.ENROLLED.items():
            (keys / name).write_text(text)
        return keys

    def test_a_refused_default_key_dir_falls_back_to_a_private_tmp_dir(self) -> None:
        """Where the pod's own directory cannot be made (a file where it goes), the refusal directory
        is a private one under TMPDIR, again holding only enrollment.error."""
        keys = self.refused_in_the_default_dir()
        (self.root / "work").write_text("a file where the pod's directory goes\n")
        tmp = self.root / "tmp"
        tmp.mkdir()
        result, pid = self.session(STUB_ENROLL_REFUSED="1", AGENT_SECRETS_KEY_DIR=str(keys), TMPDIR=str(tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        (made,) = tmp.iterdir()
        self.assertTrue(made.name.startswith("agent-secrets-refused."), made)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={made}"], result.stderr)
        self.assertEqual(sorted(p.name for p in made.iterdir()), ["enrollment.error"])

    def test_a_refused_default_key_dir_with_nowhere_to_isolate_does_not_start_the_agent(self) -> None:
        """Where neither the pod's directory nor one under TMPDIR can be made, the agent does not
        start: with the variable unset it would sign with the refused enrollment."""
        keys = self.refused_in_the_default_dir()
        (self.root / "work").write_text("a file where the pod's directory goes\n")
        blocked = self.root / "not-a-dir"
        blocked.write_text("a file where TMPDIR goes\n")
        result, _ = self.session(STUB_ENROLL_REFUSED="1", AGENT_SECRETS_KEY_DIR=str(keys), TMPDIR=str(blocked))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "agent-at").exists())
        self.assertIn("the agent does not start, since it would sign with that refused enrollment", result.stderr)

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

    def key_dir_holding(self, name: str, files: dict[str, str], stale: bool = False) -> Path:
        """A key dir of its own for one case, holding exactly files; stale backdates each of them ten
        minutes, past the 160 s the agent-secrets client trusts a marker for."""
        directory = self.root / f"keys-{name}"
        directory.mkdir()
        for file, text in files.items():
            _ = (directory / file).write_text(text)
            if stale:
                then = time.time() - 600
                os.utime(directory / file, (then, then))
        return directory

    def test_a_box_keeps_its_key_dir(self) -> None:
        """An agent box has no projected token, so the pod does not enroll as its owner. The
        launcher enrolls the box as its omp session, which binds the session's name to the person, and
        the broker refuses a trade of any other identity under that name. So while the key dir holds
        the enrollment, or the launcher's fresh marker that it is on its way (a fresh omp session's box
        starts its omp before the launcher enrolls it), the agent keeps the key dir: no helper starts,
        nothing registers, and nothing is said."""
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

    def test_a_box_enrolled_as_its_agent_starts_keeps_its_key_dir(self) -> None:
        """The launcher's enrollment completes as the session reads the marker: the enroll writes
        key.pem and enrollment, then the launcher removes the marker (scripts/agentbox,
        enroll_attempts). A stat first on PATH does both just before the session's stat of the
        marker, so the marker is gone when it is read; the agent still keeps the key dir."""
        write_stub(
            self.root / "bin",
            "stat",
            r"""for arg; do
    case "$arg" in
        */enrollment.pending)
            echo "$arg" >>"$STUB_ROOT/stats"
            printf 'key\n' >"${arg%/*}/key.pem"
            printf 'enr_box\n' >"${arg%/*}/enrollment"
            rm -f "$arg"
            ;;
    esac
done
exec /usr/bin/stat "$@"
""",
        )
        keys = self.key_dir_holding("handoff", self.ENROLLING)
        result, pid = self.session(AGENTBOX_BOX=self.BOX, AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(self.lines("stats"), [str(keys / "enrollment.pending")])
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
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

    # A box's broker route as its launcher passes it (scripts/agentbox, session_env and
    # box_broker_route on a Google host), and NATS_AUTH=none: a box whose Envoy setting is none would
    # connect to the hub with no credential, and a hub request with no credential can act as any
    # session.
    BOX_ROUTE: dict[str, str] = {
        "AGENTBOX_BOX": BOX,
        "AGENT_SECRETS_MACHINE_IDENTITY": "metadata",
        "AGENT_SECRETS_MACHINE_AUDIENCE": "agent-secrets-vm",
        "NATS_AUTH": "none",
    }
    # Every key dir of a box that is not enrolled and not being enrolled: no broker identity (the
    # host's helper held no launcher credential: no key, no marker), an agent started after a failed
    # first enrollment (the launcher removed key.pem and the marker and left enrollment.error), a
    # marker older than the client trusts (a launcher that died while enrolling), a key with no
    # enrollment id, and an enrollment id with no key.
    UNENROLLED: dict[str, tuple[dict[str, str], bool]] = {
        "empty": ({}, False),
        "failed": ({"enrollment.error": "agent-secrets enroll failed: broker 503\n"}, False),
        "stale marker": (ENROLLING, True),
        "missing enrollment": ({"key.pem": ENROLLED["key.pem"]}, False),
        "empty enrollment": ({"key.pem": ENROLLED["key.pem"], "enrollment": ""}, False),
        "missing key": ({"enrollment": ENROLLED["enrollment"]}, False),
    }

    def box_refused(self, keys: Path) -> str:
        """The one line a box that is not enrolled prints."""
        return (
            f"agent-secrets-session: this box's key dir {keys} holds no enrollment (key.pem beside a "
            "non-empty enrollment) and no fresh enrollment.pending; this session has no secrets-broker "
            "identity, and Envoy refuses to connect"
        )

    def assert_refused(self, result: subprocess.CompletedProcess[str], pid: int, keys: Path) -> None:
        """The agent started in the box's key dir with no broker to trade at, no machine route and
        NATS_AUTH=broker, so Envoy refuses to connect (pi-envoy's natsCredential: `NATS_AUTH is
        broker, but AGENT_SECRETS_URL names no secrets broker to trade it at`). No helper started,
        nothing registered or enrolled, and one line says why."""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
        self.assertEqual(result.stderr.splitlines(), [self.box_refused(keys)])
        self.assertEqual(self.lines("calls"), [])
        self.assertEqual(self.lines("serves"), [])
        self.assertEqual(self.lines("enrolls"), [])
        given = self.agent_env()
        self.assertEqual(given.get("NATS_AUTH"), "broker")
        for name in (
            "AGENT_SECRETS_URL", "AGENT_SECRETS_HELPER_SOCK", "AGENT_SECRETS_MACHINE_IDENTITY",
            "AGENT_SECRETS_MACHINE_AUDIENCE", "AGENT_SECRETS_MACHINE_TOKEN_FILE",
        ):
            self.assertNotIn(name, given)

    def test_a_box_without_its_enrollment_refuses_envoy(self) -> None:
        """A box the launcher has not enrolled, with no fresh marker that it is on its way, takes no
        other identity: not the pod's helper (whose login is the pod's operator's), and not the
        machine's own trade. Its agent keeps the key dir and gets no broker and no machine route."""
        self.helper_answers("issued")
        for case, (files, stale) in self.UNENROLLED.items():
            with self.subTest(case=case):
                keys = self.key_dir_holding(case.replace(" ", "-"), files, stale)
                result, pid = self.session(**self.BOX_ROUTE, AGENT_SECRETS_KEY_DIR=str(keys))
                self.assert_refused(result, pid, keys)

    def test_both_wrappers_a_box_runs_refuse_envoy_without_its_enrollment(self) -> None:
        """A box's omp runs through two copies of this wrapper: the host checkout's, which
        scripts/agent-session execs, then the box image's /opt/sami/dotfiles copy, which the image's
        omp-real execs with DOTFILES_DIR=/opt/sami/dotfiles (theorem-labs/sami devpods/omp-real).
        agentbox/Dockerfile installs this tree's file as that copy (test_agentbox_image_wrapper.py),
        so the second wrapper here is this file too. A missing key and a missing enrollment: the
        first copy refuses, the second passes the refusal on, and no helper starts. The enrolled
        control keeps the key dir, the broker and the route through both, and nothing is said."""
        image = self.root / "image-dotfiles"
        second = ["/usr/bin/env", f"DOTFILES_DIR={image}", str(SESSION)]
        self.helper_answers("issued")
        for case in ("missing key", "missing enrollment"):
            with self.subTest(case=case):
                files, stale = self.UNENROLLED[case]
                keys = self.key_dir_holding(f"two-{case.replace(' ', '-')}", files, stale)
                result, pid = self.session(*second, **self.BOX_ROUTE, AGENT_SECRETS_KEY_DIR=str(keys))
                self.assert_refused(result, pid, keys)
        keys = self.key_dir_holding("two-enrolled", self.ENROLLED)
        result, pid = self.session(*second, **self.BOX_ROUTE, AGENT_SECRETS_KEY_DIR=str(keys))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"AGENT pid={pid} KEYDIR={keys}"], result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.lines("serves"), [])
        given = self.agent_env()
        self.assertEqual(given.get("AGENT_SECRETS_URL"), "https://broker.example")
        self.assertEqual(given.get("AGENT_SECRETS_MACHINE_IDENTITY"), "metadata")
        self.assertEqual(given.get("NATS_AUTH"), "none")


if __name__ == "__main__":
    _ = unittest.main()
