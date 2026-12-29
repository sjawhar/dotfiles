#!/usr/bin/env python3
import importlib.util
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "gh-app-token"
SPEC = importlib.util.spec_from_loader("gh_app_token", SourceFileLoader("gh_app_token", str(MODULE_PATH)))
assert SPEC and SPEC.loader
gh_app_token = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gh_app_token)

GIT_CONFIG = {
    "gh-app.agent.app-id": "3202636",
    "gh-app.agent.broker-secret": "GITHUB_APP_SJAWHAR",
    "gh-app.agent.fallback-secret": "SAMI_GH_PUBLIC_REPO_PAT",
}


def release(**installations):
    """A broker release of the github-app secret: owner -> (installation id, token)."""
    return json.dumps(
        {
            "installations": {
                owner: {"installation_id": installation_id, "token": token, "expires_at": "2099-01-01T00:00:00Z"}
                for owner, (installation_id, token) in installations.items()
            }
        }
    )


BROKER_RESPONSE = release(
    **{"sjawhar": (111, "broker-token-sjawhar"), "trajectory-labs-pbc": (222, "broker-token-trajectory")}
)
BROKER_RESPONSE_WITHOUT_TRAJECTORY = release(sjawhar=(111, "broker-token-sjawhar"))
NARROWED_RESPONSE = release(sjawhar=(111, "broker-token-sjawhar-narrowed"))

# A `secrets` stand-in serves only the upstream fallback and records every
# request. The App key must never be requested from this command.
SECRETS_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$SECRETS_STUB_LOG"
printf '%s\\n' "${GH_APP_TOKEN_CLIENT_PID:-}" > "$SECRETS_STUB_LOG.parent"
case "$2" in
  SAMI_GH_PUBLIC_REPO_PAT) printf '%s\\n' ghp_stub_upstream_token ;;
  *) printf '%s\\n' "secrets: secret '$2' not found" >&2; exit 1 ;;
esac
"""

# This is a controlled boundary double for the agent-secrets client. It receives the
# real argv issued by the shim, returns a complete broker release, and records
# every argument separately so argument boundaries and command-line token leaks
# cannot pass unnoticed. It also records the path it was run as, the broker URL
# it was given and the gh-app-token it was run under (refuse_under_own_client).
CLIENT_STUB = """#!/bin/sh
for arg do
  printf '%s\\n' "$arg" >> "$CLIENT_STUB_LOG"
done
printf '%s\\n' "$0" > "$CLIENT_STUB_LOG.path"
printf '%s\\n' "${AGENT_SECRETS_URL:-}" > "$CLIENT_STUB_LOG.url"
printf '%s\\n' "${GH_APP_TOKEN_CLIENT_PID:-}" > "$CLIENT_STUB_LOG.parent"
if [ -n "${CLIENT_STUB_EXIT:-}" ]; then
  [ -z "${CLIENT_STUB_STDERR:-}" ] || printf '%s\\n' "$CLIENT_STUB_STDERR" >&2
  exit "$CLIENT_STUB_EXIT"
fi
if [ "$1" = SAMI_GH_PUBLIC_REPO_PAT ]; then
  printf '%s\\n' ghp_broker_upstream_token
  exit 0
fi
printf '%s' "$CLIENT_STUB_RESPONSE"
"""
# The client as mise in the dotfiles checkout ran it on 2026-12-27: before it answers, mise runs its
# [settings.github] credential_command, this shim, as a process of its own. It counts its entries
# and stops past three, so a nested mint that is not refused fails a case and forks no further.
LOOP_CLIENT_STUB = """#!/bin/sh
printf x >> "$LOOP_LOG.entries"
[ "$(wc -c < "$LOOP_LOG.entries")" -le 3 ] || exit 99
"$LOOP_PYTHON" "$LOOP_SHIM" agent --owner sjawhar > "$LOOP_LOG.stdout" 2> "$LOOP_LOG.stderr"
printf '%s\\n' "$?" > "$LOOP_LOG.status"
printf '%s' "$CLIENT_STUB_RESPONSE"
"""
# mise as `mise which NAME` answers it: the path MISE_STUB_<NAME> names (agent-secrets and secrets),
# else exit 1 as mise does for a bin no tool provides. Each call is recorded with the directory it
# ran in and its MISE_OFFLINE.
MISE_STUB = """#!/bin/sh
printf '%s %s %s\\n' "$(pwd -P)" "${MISE_OFFLINE:-}" "$*" >> "$MISE_STUB_LOG"
[ "$1" = which ] || exit 2
case "$2" in
  agent-secrets) found="${MISE_STUB_AGENT_SECRETS:-}" ;;
  secrets) found="${MISE_STUB_SECRETS:-}" ;;
  *) found="" ;;
esac
[ -n "$found" ] || { printf 'mise ERROR %s is not a mise bin\\n' "$2" >&2; exit 1; }
printf '%s\\n' "$found"
"""
# The repository root: broker-url.sh loads its broker.env through DOTFILES_DIR.
DOTFILES = MODULE_PATH.resolve().parents[1]


def checked_now():
    """A cache entry's checked_at for a check at GitHub just now: inside the shim's interval, so
    a case about something else asks GitHub nothing (live_cached_token)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHubStandIn:
    """GitHub's GET /rate_limit, the one call the shim makes with a cached token: 401 for a token
    in revoked, answers[token] for a token there ("not-http" for a reply that is not HTTP), 200
    for any other. Each request is recorded as (path, token), and during, when set, runs before
    the answer: what another caller does while the check is out."""

    def __init__(self):
        self.revoked = set()
        self.answers = {}
        self.requests = []
        self.during: Callable[[], object] | None = None
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                stand_in.requests.append((self.path, token))
                if stand_in.during:
                    stand_in.during()
                status = 401 if token in stand_in.revoked else stand_in.answers.get(token, 200)
                if status == "not-http":
                    self.wfile.write(b"not an HTTP reply\r\n\r\n")
                    return
                body = b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass  # a line here would land in the stderr a case captures

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # a reply to a shim that stopped waiting fails; its traceback would land there too

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GhAppTokenTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp_dir: tempfile.TemporaryDirectory[str]
        self.git_config: dict[str, str]
        self.refuse_owner_values: dict[str, list[str]]
        self.cache_dir: Path
        self.stub_dir: Path
        self.secrets_log: Path
        self.client_log: Path
        self.github: GitHubStandIn

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.git_config = dict(GIT_CONFIG)
        self.refuse_owner_values = {}
        self.cache_dir = Path(self.temp_dir.name) / "cache"
        self.stub_dir = Path(self.temp_dir.name) / "bin"
        self.stub_dir.mkdir()
        for name, contents in {"secrets": SECRETS_STUB, "agent-secrets": CLIENT_STUB}.items():
            stub = self.stub_dir / name
            stub.write_text(contents)
            stub.chmod(0o700)
        self.secrets_log = Path(self.temp_dir.name) / "secrets.log"
        self.client_log = Path(self.temp_dir.name) / "agent-secrets.log"
        # secretsd's config, which the fallback is read through when it exists: present unless a case removes it.
        self.secretsd_config = Path(self.temp_dir.name) / "secretsd" / "config.toml"
        self.secretsd_config.parent.mkdir()
        self.secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n')
        self.github = GitHubStandIn()
        self.enterContext(patch.object(gh_app_token, "CACHE_DIR", self.cache_dir))
        self.enterContext(patch.object(gh_app_token, "GITHUB_API", self.github.url))
        self.enterContext(patch.object(gh_app_token, "git_config", side_effect=self.config_value))
        self.enterContext(patch.object(gh_app_token, "git_config_optional", side_effect=self.git_config.get))
        self.enterContext(patch.object(gh_app_token, "refused_owners", side_effect=self.refused_owners))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "PATH": f"{self.stub_dir}{os.pathsep}{os.environ['PATH']}",
                    "SECRETS_STUB_LOG": str(self.secrets_log),
                    "SECRETSD_CONFIG": str(self.secretsd_config),
                    "CLIENT_STUB_LOG": str(self.client_log),
                    "CLIENT_STUB_RESPONSE": BROKER_RESPONSE,
                    "DOTFILES_DIR": str(DOTFILES),
                    "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1",
                },
            )
        )

    def tearDown(self):
        self.github.close()
        self.temp_dir.cleanup()

    def config_value(self, key):
        value = self.git_config.get(key)
        if value is None:
            raise gh_app_token.AppTokenError(f"missing git config: {key}")
        return value

    def refused_owners(self, profile):
        """refused_owners as the shim's returns it: the profile's refuse-owner values, casefolded."""
        return frozenset(value.casefold() for value in self.refuse_owner_values.get(profile, ()))

    @staticmethod
    def refusal_detail(profile, owner):
        return (
            f"gh-app-token: owner {owner} is refused for profile {profile} on this machine "
            f"(gh-app.{profile}.refuse-owner): no token"
        )

    def refuse_owner(self, *owners):
        self.refuse_owner_values["agent"] = list(owners)

    def assert_refusal_decision(self, profile, owner, detail):
        decisions = (self.cache_dir / "decisions.log").read_text().splitlines()
        self.assertEqual(len(decisions), 1)
        decision = json.loads(decisions[0])
        self.assertEqual(decision["profile"], profile)
        self.assertEqual(decision["owner"], owner)
        self.assertEqual(decision["decision"], "refused")
        self.assertEqual(decision["detail"], detail)

    def secrets_calls(self):
        return self.secrets_log.read_text().splitlines() if self.secrets_log.exists() else []

    def client_calls(self):
        return self.client_log.read_text().splitlines() if self.client_log.exists() else []

    @staticmethod
    def broker_command(owner, narrowing=(), secret="GITHUB_APP_SJAWHAR"):
        return [
            secret,
            "--reason",
            f"gh-app-token {owner}",
            *narrowing,
            "--",
            "printenv",
            secret,
        ]

    def set_broker_response(self, response):
        os.environ["CLIENT_STUB_RESPONSE"] = response

    def as_agent(self):
        return patch.dict(os.environ, {"OMP_SESSION_ID": "01a18385-f8c8-74a9-b6ff-694fb5fe87a7"})

    def run_main(self, argv, stdin=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(stdin)):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = gh_app_token.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_a_secret_resolves_through_mise_shims_when_the_caller_removed_them_from_path(self):
        # 2026-10-24 (INFRA-219): mise runs [settings.github] credential_command with its
        # shims dir taken off PATH, and outside an interactive shell that dir is the only
        # place `secrets` is found. Every mint there failed, and mise fell back to a dead
        # gh login that GitHub refused with 401.
        mise_data = Path(self.temp_dir.name) / "mise"
        (mise_data / "shims").mkdir(parents=True)
        (mise_data / "shims" / "secrets").write_text(SECRETS_STUB)
        (mise_data / "shims" / "secrets").chmod(0o700)
        with self.mise_layout(PATH="/usr/bin:/bin", MISE_DATA_DIR=str(mise_data)):
            self.assertEqual(
                gh_app_token.resolve_secret("SAMI_GH_PUBLIC_REPO_PAT"), "ghp_stub_upstream_token"
            )

    def test_the_broker_is_asked_through_mise_shims_when_the_caller_removed_them_from_path(self):
        # The same INFRA-219 PATH reaches the agent-secrets client, a mise tool, so it runs with
        # mise's shims dir after the caller's PATH.
        mise_data = Path(self.temp_dir.name) / "mise"
        (mise_data / "shims").mkdir(parents=True)
        (mise_data / "shims" / "agent-secrets").write_text(CLIENT_STUB)
        (mise_data / "shims" / "agent-secrets").chmod(0o700)
        with self.mise_layout(PATH="/usr/bin:/bin", MISE_DATA_DIR=str(mise_data)):
            rc, stdout, _ = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertEqual(
            Path(f"{self.client_log}.path").read_text().strip(),
            str(mise_data / "shims" / "agent-secrets"),
        )

    @contextmanager
    def mise_layout(self, **values: str) -> Iterator[None]:
        """os.environ with values set and, unless values name it, no MISE_SHIMS_DIR: a case that
        sets where mise keeps its data and shims runs the same in a pod whose image sets both."""
        with patch.dict(os.environ, values):
            if "MISE_SHIMS_DIR" not in values:
                os.environ.pop("MISE_SHIMS_DIR", None)
            yield

    def mise_stub(self) -> Path:
        """The directory of a `mise` stub (MISE_STUB), with its log at mise.log."""
        directory = Path(self.temp_dir.name) / "mise-bin"
        directory.mkdir()
        (directory / "mise").write_text(MISE_STUB)
        (directory / "mise").chmod(0o700)
        os.environ["MISE_STUB_LOG"] = str(Path(self.temp_dir.name) / "mise.log")
        return directory

    def mise_calls(self) -> list[str]:
        log = Path(self.temp_dir.name) / "mise.log"
        return log.read_text().splitlines() if log.exists() else []

    def installed(self, name: str, contents: str) -> Path:
        """name as mise installs it, in a tool's bin dir outside every shims dir."""
        path = Path(self.temp_dir.name) / "installs" / name / "bin" / name
        path.parent.mkdir(parents=True)
        path.write_text(contents)
        path.chmod(0o700)
        return path

    def test_the_broker_is_asked_through_mise_which_when_mise_s_data_dir_holds_no_shims(self):
        # A pod of Sami's image from theorem-labs/sami INFRA-9191 on keeps mise's data dir on the work
        # disk and its shims in MISE_SHIMS_DIR (/opt/mise/shims), which mise takes off PATH when it runs
        # [settings.github] credential_command. $MISE_DATA_DIR/shims does not exist there, and every
        # mint from mise failed: "exec: agent-secrets: not found" (2026-12-28).
        client = self.installed("agent-secrets", CLIENT_STUB)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(
            PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_STUB_AGENT_SECRETS=str(client)
        ):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.path").read_text().strip(), str(client))
        # Asked offline, in this checkout, where the client runs: the pin it names is the one run.
        self.assertEqual(self.mise_calls(), [f"{DOTFILES} 1 which agent-secrets"])

    def test_a_secret_resolves_through_mise_which_when_mise_s_data_dir_holds_no_shims(self):
        secrets = self.installed("secrets", SECRETS_STUB)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_STUB_SECRETS=str(secrets)):
            self.assertEqual(gh_app_token.resolve_secret("SAMI_GH_PUBLIC_REPO_PAT"), "ghp_stub_upstream_token")
        self.assertEqual(self.mise_calls(), [f"{DOTFILES} 1 which secrets"])

    def test_the_broker_is_asked_through_mise_s_shims_dir_where_mise_which_names_nothing(self):
        # mise's shims dir is MISE_SHIMS_DIR where it is set, as mise reads it, not its data dir's shims.
        shims = Path(self.temp_dir.name) / "shims"
        shims.mkdir()
        (shims / "agent-secrets").write_text(CLIENT_STUB)
        (shims / "agent-secrets").chmod(0o700)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_SHIMS_DIR=str(shims)):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.path").read_text().strip(), str(shims / "agent-secrets"))

    def test_the_caller_s_path_is_used_before_mise_is_asked(self):
        # The stubs in setUp are on PATH; mise, ahead of them, would name another client.
        mise = self.mise_stub()
        other = self.installed("agent-secrets", CLIENT_STUB)
        with self.mise_layout(PATH=f"{mise}{os.pathsep}{os.environ['PATH']}", MISE_STUB_AGENT_SECRETS=str(other)):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.path").read_text().strip(), str(self.stub_dir / "agent-secrets"))
        self.assertEqual(self.mise_calls(), [])

    def test_the_client_runs_after_this_checkout_s_broker_url_file(self):
        client, _ = gh_app_token.client_command()
        self.assertEqual(client[:3], ["sh", "-c", '. "$0" && exec agent-secrets "$@"'])
        self.assertEqual(Path(client[3]), DOTFILES / "agent-secrets" / "broker-url.sh")

    def refusal_under_client(self, pid):
        return (
            f"refused: this gh-app-token runs under the agent-secrets client or secrets of gh-app-token {pid} "
            "(GH_APP_TOKEN_CLIENT_PID), most likely as mise's [settings.github] credential_command; running "
            "either here would start that mise again, without end (INFRA-9191)"
        )

    def test_the_client_and_secrets_run_with_this_gh_app_token_named(self):
        self.assertEqual(gh_app_token.client_command()[1]["GH_APP_TOKEN_CLIENT_PID"], str(os.getpid()))
        self.assertEqual(gh_app_token.resolve_secret("SAMI_GH_PUBLIC_REPO_PAT"), "ghp_stub_upstream_token")
        self.assertEqual(Path(f"{self.secrets_log}.parent").read_text().strip(), str(os.getpid()))

    def test_a_gh_app_token_under_another_s_client_runs_neither_the_client_nor_secrets(self):
        # Given: the variable names this process, as it would name a gh-app-token above it.
        with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(os.getpid())}):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
            with self.assertRaises(gh_app_token.AppTokenError) as secrets:
                gh_app_token.resolve_secret("SAMI_GH_PUBLIC_REPO_PAT")
        refusal = self.refusal_under_client(os.getpid())
        self.assertEqual((rc, stdout), (1, ""))
        self.assertIn(f"gh-app-token: {refusal}", stderr)
        self.assertEqual(str(secrets.exception), refusal)
        self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))
        self.assert_refusal_decision("agent", "sjawhar", refusal)

    def test_a_gh_app_token_under_another_s_client_still_answers_from_its_cache(self):
        self.cache_entry("sjawhar", "cached-token", 30)
        with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(os.getpid())}):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout, stderr), (0, "cached-token\n", ""))
        self.assertEqual(self.client_calls(), [])

    def test_a_variable_inherited_from_a_gh_app_token_not_above_this_one_does_not_refuse(self):
        # A process the client left running outlives its gh-app-token with the variable inherited:
        # a gh-app-token it starts is no nested mint.
        other = subprocess.Popen(["sleep", "30"])
        try:
            self.assertEqual(
                (gh_app_token.runs_under(os.getpid()), gh_app_token.runs_under(os.getppid()), gh_app_token.runs_under(other.pid)),
                (True, True, False),
            )
            with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(other.pid)}):
                rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        finally:
            other.kill()
            other.wait()
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.parent").read_text().strip(), str(os.getpid()))

    def test_mise_s_credential_command_under_the_client_refuses_and_the_mint_goes_on(self):
        # 2026-12-27 (INFRA-9191): in a session pod, mise run in this checkout for the client asked
        # GitHub for a pin and first ran its credential_command, this shim, which ran the same mise
        # again, without end. This client does what that mise did: before it answers, it runs this
        # shim as a process of its own. Past three entries it stops, so a refusal that fails fails
        # this case rather than forking without end.
        loop_bin = Path(self.temp_dir.name) / "loop-bin"
        loop_bin.mkdir()
        (loop_bin / "agent-secrets").write_text(LOOP_CLIENT_STUB)
        (loop_bin / "agent-secrets").chmod(0o700)
        loop = Path(self.temp_dir.name) / "loop"
        home = Path(self.temp_dir.name) / "home"
        home.mkdir()
        gitconfig = Path(self.temp_dir.name) / "gitconfig"
        gitconfig.write_text('[gh-app "agent"]\n\tapp-id = 3202636\n\tbroker-secret = GITHUB_APP_SJAWHAR\n')
        environment = {
            "PATH": f"{loop_bin}{os.pathsep}{os.environ['PATH']}",
            "LOOP_LOG": str(loop),
            "LOOP_PYTHON": sys.executable,
            "LOOP_SHIM": str(MODULE_PATH),
            "HOME": str(home),
            "USER": "",
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        with patch.dict(os.environ, environment):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{loop}.entries").read_text(), "x")
        self.assertEqual(Path(f"{loop}.status").read_text().strip(), "1")
        refusal = self.refusal_under_client(os.getpid())
        self.assertIn(f"gh-app-token: {refusal}", Path(f"{loop}.stderr").read_text())
        # The nested shim's decisions.log line, written by a detached child after it exits.
        log = home / ".cache" / "gh-app-token" / "decisions.log"
        deadline = time.monotonic() + 10
        while not (log.exists() and log.read_text().endswith("\n")) and time.monotonic() < deadline:
            time.sleep(0.05)
        decision = json.loads(log.read_text().splitlines()[0])
        self.assertEqual((decision["decision"], decision["detail"]), ("refused", refusal))

    def test_the_client_gets_broker_env_s_url_when_the_caller_has_none(self):
        # A unit may lack AGENT_SECRETS_URL, an eval kernel has it only if its omp had it, and the client refuses without one.
        # HOME is a fresh directory, so a machine's own ~/.config/agent-secrets/env.local cannot stand in for broker.env.
        committed = (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].split()[0]
        without = {name: value for name, value in os.environ.items() if not name.startswith(("AGENT_SECRETS_", "DOTFILES_AGENT_SECRETS"))}
        without["HOME"] = self.temp_dir.name
        with patch.dict(os.environ, without, clear=True):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), committed)
        self.client_log.unlink()
        (self.cache_dir / gh_app_token.token_cache_file("agent", "sjawhar").name).unlink()
        with patch.dict(os.environ, {**without, "AGENT_SECRETS_URL": "https://broker.example.test"}, clear=True):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), "https://broker.example.test")

    def test_the_client_gets_broker_env_s_url_with_no_dotfiles_dir_and_no_dotfiles_in_home(self):
        # A pod of Sami's image keeps the dotfiles at /opt/sami/dotfiles and has no ~/.dotfiles, and omp's eval kernel
        # dropped DOTFILES_DIR and every AGENT_SECRETS_ variable before omp/config.yml passed them on:
        # broker-url.sh then read $HOME/.dotfiles/agent-secrets/broker.env, failed, and the client never ran. The
        # broker.env beside this checkout's broker-url.sh is the one read.
        committed = (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].split()[0]
        without = {name: value for name, value in os.environ.items()
                   if not name.startswith(("AGENT_SECRETS_", "DOTFILES_AGENT_SECRETS")) and name != "DOTFILES_DIR"}
        without["HOME"] = self.temp_dir.name
        self.assertFalse((Path(self.temp_dir.name) / ".dotfiles").exists())
        with patch.dict(os.environ, without, clear=True):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), committed)

    def test_owner_precedence_uses_flag_then_env_then_path(self):
        request = {"path": "path-owner/repo.git"}
        with patch.dict(os.environ, {"GH_APP_OWNER": "environment-owner"}):
            self.assertEqual(gh_app_token.select_owner("flag-owner", request), "flag-owner")
            self.assertEqual(gh_app_token.select_owner(None, request), "environment-owner")
        self.assertEqual(gh_app_token.select_owner(None, request), "path-owner")
        self.assertIsNone(gh_app_token.select_owner(None, {}))

    def test_broker_response_returns_requested_token_caches_every_owner_and_never_logs_it(self):
        # This catches a return-to-JWT implementation, parsing just the requested
        # owner, or passing a broker token to another process as an argument.
        rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertNotIn("broker-token", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(gh_app_token.get_cached_token("agent", "trajectory-labs-pbc"), "broker-token-trajectory")
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {"sjawhar": 111, "trajectory-labs-pbc": 222},
        )
        self.assertEqual(self.secrets_calls(), [])
        self.assertNotIn("broker-token-sjawhar", self.client_calls())
        self.assertNotIn("broker-token-trajectory", self.client_calls())
        self.assertNotIn("broker-token", (self.cache_dir / "decisions.log").read_text())

        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "77"}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
            )

        self.assertEqual(rc, 0)
        self.assertIn("password=broker-token-trajectory", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_cached_owner_does_not_call_broker_again(self):
        # This catches refreshing a valid cache entry and unnecessarily asking the broker.
        rc, _, _ = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout, stderr), (0, "broker-token-sjawhar\n", ""))
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_an_agents_push_to_an_uncovered_owner_gets_the_fallback(self):
        # This catches treating a missing installation as an App failure or
        # consulting secretsd for the broker-only App key.
        with self.as_agent():
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )

        self.assertEqual(rc, 0)
        self.assertIn("username=x-access-token", stdout)
        self.assertIn("password=ghp_stub_upstream_token", stdout)
        self.assertNotIn("quit=1", stdout)
        # An uncovered owner gets the personal token, but never silently: the caller must
        # see that the identity about to act is the human's and not the App's.
        self.assertIn("METR", stderr)
        self.assertIn("SAMI_GH_PUBLIC_REPO_PAT", stderr)
        self.assertIn("personal", stderr)
        self.assertEqual(self.secrets_calls(), ["get SAMI_GH_PUBLIC_REPO_PAT --value"])
        self.assertEqual(self.client_calls(), self.broker_command("metr"))
        self.assertEqual(
            gh_app_token.get_cached_token("agent", "trajectory-labs-pbc"),
            "broker-token-trajectory",
        )
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {"sjawhar": 111, "trajectory-labs-pbc": 222},
        )
        # The fallback is static: no token-cache entry is written for it.
        self.assertFalse(gh_app_token.token_cache_file("agent", "metr").exists())

    def test_with_no_secretsd_config_the_fallback_comes_from_the_broker(self):
        # A pod of Sami's image has no secretsd: `secrets get` failed "no secretsd config at
        # /home/legion/.config/secretsd/config.toml", so every gh call on an upstream repository there was
        # refused (INFRA-9191, 2026-12-24). The broker serves the same personal token under the same name.
        self.secretsd_config.unlink()
        with self.as_agent():
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
            )

        self.assertEqual(rc, 0, stderr)
        self.assertIn("password=ghp_broker_upstream_token", stdout)
        self.assertIn("SAMI_GH_PUBLIC_REPO_PAT", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(
            self.client_calls(),
            self.broker_command("can1357") + self.broker_command("can1357", secret="SAMI_GH_PUBLIC_REPO_PAT"),
        )
        self.assertFalse(gh_app_token.token_cache_file("agent", "can1357").exists())

    def test_with_no_secretsd_config_a_broker_refusal_of_the_fallback_quits_naming_it(self):
        self.secretsd_config.unlink()
        self.git_config["gh-app.agent.fallback-secret"] = "GH_MISSING_TOKEN"
        cause = "agent-secrets: no agent secret has this name (UNKNOWN_SECRET)"
        stub = self.stub_dir / "agent-secrets"
        stub.write_text(
            stub.read_text().replace(
                'if [ "$1" = SAMI_GH_PUBLIC_REPO_PAT ]; then',
                f'if [ "$1" = GH_MISSING_TOKEN ]; then\n  printf \'%s\\n\' \'{cause}\' >&2\n  exit 1\nfi\nif false; then',
                1,
            )
        )

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("GH_MISSING_TOKEN", stderr)
        self.assertIn("UNKNOWN_SECRET", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_a_relative_secretsd_config_is_looked_for_where_secrets_runs(self):
        # secrets runs in this shim's own checkout (OWN_CHECKOUT), so a relative SECRETSD_CONFIG names a file
        # there. Looked for from the caller's directory, a config secrets reads was taken for none, and the
        # personal token came from the broker in place of secretsd (Sol's review of ec63ce98).
        own = Path(self.temp_dir.name) / "own"
        (own / "cfg").mkdir(parents=True)
        (own / "cfg" / "config.toml").write_text('[source.dotfiles]\npath = "~/.dotfiles"\n')
        caller = Path(self.temp_dir.name) / "caller-checkout"
        caller.mkdir()
        previous = os.getcwd()
        os.chdir(caller)
        try:
            with patch.object(gh_app_token, "OWN_CHECKOUT", own), patch.dict(os.environ, {"SECRETSD_CONFIG": "cfg/config.toml"}):
                rc, stdout, stderr = self.run_main(
                    ["agent", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
                )
        finally:
            os.chdir(previous)
        self.assertEqual(rc, 0, stderr)
        self.assertIn("password=ghp_stub_upstream_token", stdout)
        self.assertEqual(self.secrets_calls(), ["get SAMI_GH_PUBLIC_REPO_PAT --value"])
        self.assertEqual(self.client_calls(), self.broker_command("can1357"))

    def test_an_agents_write_to_a_covered_owner_is_untouched(self):
        with self.as_agent():
            rc, stdout, _ = self.run_main(["agent", "--owner", "sjawhar"])

        self.assertEqual(rc, 0)
        self.assertIn("broker-token-sjawhar", stdout)

    def test_covered_owner_missing_from_later_broker_release_refuses_without_fallback(self):
        # 2026-09-17: two review verdicts on trajectory-labs-pbc/agent-c posted as the
        # human. A release that omits an owner it listed before is a contradiction, not a
        # routing decision: shrinking the historical coverage map would act as the human.
        rc, _, _ = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        gh_app_token.token_cache_file("agent", "trajectory-labs-pbc").unlink()
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("trajectory-labs-pbc", stderr)
        self.assertIn("refusing", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(
            self.client_calls(),
            self.broker_command("sjawhar") + self.broker_command("trajectory-labs-pbc"),
        )

        rc, stdout, _ = self.run_main(["agent", "--owner", "trajectory-labs-pbc"])
        self.assertEqual((rc, stdout), (1, ""))
        self.assertEqual(self.secrets_calls(), [])

    def test_concurrent_cache_misses_never_drop_historical_coverage(self):
        # Two cache misses that each receive a different release must serialize
        # their coverage read-merge-write. The barriers make an unlocked merge
        # perform both reads before either write.
        first_owner, second_owner = "first-owner", "second-owner"
        releases = {
            first_owner: {
                first_owner: {
                    "installation_id": 333,
                    "token": "broker-token-first",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            },
            second_owner: {
                second_owner: {
                    "installation_id": 444,
                    "token": "broker-token-second",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            },
        }
        coverage_file = gh_app_token.covered_owners_file("3202636")
        original_covered_owners = gh_app_token.covered_owners
        original_write_cache_file = gh_app_token.write_cache_file
        read_started = threading.Barrier(2)
        reads_complete = threading.Barrier(2)
        second_write = threading.Event()

        def raced_covered_owners(app_id):
            try:
                read_started.wait(timeout=60)
            except threading.BrokenBarrierError:
                return original_covered_owners(app_id)
            covered = original_covered_owners(app_id)
            try:
                reads_complete.wait(timeout=60)
            except threading.BrokenBarrierError:
                pass
            return covered

        def raced_write_cache_file(path, data):
            if path == coverage_file and not read_started.broken:
                if first_owner in data:
                    if not second_write.wait(timeout=60):
                        raise RuntimeError("second coverage write did not run")
                else:
                    original_write_cache_file(path, data)
                    second_write.set()
                    return
            original_write_cache_file(path, data)

        results, errors = {}, []

        def cache_miss(owner):
            try:
                results[owner] = gh_app_token.get_token("agent", owner, refused=frozenset())
            except Exception as error:
                errors.append(error)

        with (
            patch.object(
                gh_app_token,
                "request_broker_installations",
                side_effect=lambda secret_name, owner, scope=None: releases[owner],
            ),
            patch.object(gh_app_token, "covered_owners", side_effect=raced_covered_owners),
            patch.object(gh_app_token, "write_cache_file", side_effect=raced_write_cache_file),
            redirect_stderr(io.StringIO()),
        ):
            first = threading.Thread(target=cache_miss, args=(first_owner,))
            second = threading.Thread(target=cache_miss, args=(second_owner,))
            first.start()
            second.start()
            first.join(timeout=300)
            second.join(timeout=300)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(
            results,
            {first_owner: "broker-token-first", second_owner: "broker-token-second"},
        )
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {first_owner: 333, second_owner: 444},
        )

    def test_corrupt_coverage_file_refuses_without_reading_the_fallback_pat(self):
        # A damaged permanent record is unknown coverage, not proof an owner was
        # never covered. Treating it as an empty mapping re-enables human identity.
        rc, _, _ = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        gh_app_token.token_cache_file("agent", "trajectory-labs-pbc").unlink()
        gh_app_token.covered_owners_file("3202636").write_text("{")
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("covered-owner", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_broker_parse_failure_never_reads_or_logs_a_fallback_token(self):
        # This catches treating corrupt broker output as an uncovered owner or
        # including its captured stdout in an error message.
        sentinel = "broker-token-malformed-output"
        self.set_broker_response(f'{{"installations": {{"sjawhar": "{sentinel}"')

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("invalid installations JSON", stderr)
        self.assertNotIn(sentinel, stdout)
        self.assertNotIn(sentinel, stderr)
        self.assertNotIn(sentinel, (self.cache_dir / "decisions.log").read_text())
        self.assertEqual(self.secrets_calls(), [])

    def test_owner_matching_is_case_insensitive_before_the_broker_request(self):
        # This catches handing an uppercase owner to the broker and falling back
        # despite a lowercased installed owner in the release.
        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=SJAWHAR/dotfiles.git\n\n"
        )

        self.assertEqual(rc, 0)
        self.assertIn("password=broker-token-sjawhar", stdout)
        self.assertNotIn("personal", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(self.secrets_calls(), [])

    def assert_refusal_stops_every_token_path(self, credential_mode):
        owner = "trajectory-labs-pbc"
        self.refuse_owner(owner)
        self.git_config["gh-app.agent.key-secret"] = "GITHUB_APP_PRIVATE_KEY"
        old_cache_dir = Path(self.temp_dir.name) / "old-cache"
        old_cache_dir.mkdir()
        old_cache_file = old_cache_dir / gh_app_token.token_cache_file("agent", owner).name
        old_cache_file.write_text(json.dumps({
            "token": "cached-token-that-must-not-be-served",
            "expires_at": "2099-01-01T00:00:00Z",
        }))
        detail = self.refusal_detail("agent", owner)
        argv = ["agent", "get"] if credential_mode else ["agent", "--owner", owner]
        stdin = "host=github.com\npath=trajectory-labs-pbc/repo.git\n\n" if credential_mode else ""

        def forbidden(name):
            def called(*args, **kwargs):
                self.fail(f"{name} was called for a refused owner")

            return called

        with (
            patch.object(gh_app_token, "DEFAULT_CACHE_DIR", self.cache_dir),
            patch.object(gh_app_token, "OLD_CACHE_DIR", old_cache_dir),
            patch.object(gh_app_token, "seed_cache_dir", side_effect=forbidden("seed_cache_dir")),
            patch.object(gh_app_token, "get_cached_token", side_effect=forbidden("get_cached_token")),
            patch.object(gh_app_token, "mint_from_secretsd", side_effect=forbidden("mint_from_secretsd")),
            patch.object(gh_app_token, "fallback_token", side_effect=forbidden("fallback_token")),
        ):
            rc, stdout, stderr = self.run_main(argv, stdin=stdin)

        expected_stdout = "quit=1\n" if credential_mode else ""
        self.assertEqual((rc, stdout, stderr), (1, expected_stdout, detail + "\n"))
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(self.client_calls(), [])
        self.assertEqual(sorted(path.name for path in self.cache_dir.iterdir()), ["decisions.log"])
        self.assertFalse((old_cache_dir / gh_app_token.MOVED_NOTE).exists())
        self.assert_refusal_decision("agent", owner, detail)

    def test_refused_owner_stops_every_token_path_in_direct_mode(self):
        self.assert_refusal_stops_every_token_path(credential_mode=False)

    def test_refused_owner_stops_every_token_path_in_credential_mode(self):
        self.assert_refusal_stops_every_token_path(credential_mode=True)

    def test_same_owner_without_refusal_uses_cached_token_in_direct_and_credential_modes(self):
        owner = "trajectory-labs-pbc"
        gh_app_token.write_cache_file(
            gh_app_token.token_cache_file("agent", owner),
            {"token": "cached-token", "expires_at": "2099-01-01T00:00:00Z"},
        )

        direct = self.run_main(["agent", "--owner", owner])
        credential = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/repo.git\n\n"
        )

        self.assertEqual(direct, (0, "cached-token\n", ""))
        self.assertEqual(credential[0], 0)
        self.assertIn("password=cached-token", credential[1])
        self.assertEqual(credential[2], "")
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(self.client_calls(), [])

    def test_an_owner_wide_release_caches_no_token_for_a_refused_owner(self):
        # A mint for sjawhar gets the owner-wide release, which holds the refused owner's token
        # too; caching every owner of it would leave a token for the refused owner on this machine.
        self.refuse_owner("trajectory-labs-pbc")
        self.set_broker_response(BROKER_RESPONSE)

        rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(
            sorted(path.name for path in self.cache_dir.glob("token-*")),
            [gh_app_token.token_cache_file("agent", "sjawhar").name],
        )
        self.assertFalse(gh_app_token.token_cache_file("agent", "trajectory-labs-pbc").exists())
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {"sjawhar": 111, "trajectory-labs-pbc": 222},
        )

    def test_refuse_owner_matching_is_case_insensitive(self):
        # git hands back the owner as the machine config spells it, here in lowercase; a remote URL or
        # a person may spell it in mixed case. Matching the owner as requested would mint its token.
        self.refuse_owner("trajectory-labs-pbc")
        requested = "Trajectory-Labs-PBC"
        detail = self.refusal_detail("agent", requested)

        direct = self.run_main(["agent", "--owner", requested])
        credential = self.run_main(
            ["agent", "get"], stdin=f"host=github.com\npath={requested}/agent-c.git\n\n"
        )

        self.assertEqual(direct, (1, "", detail + "\n"))
        self.assertEqual(credential, (1, "quit=1\n", detail + "\n"))
        self.assertEqual(self.client_calls(), [])
        self.assertEqual(self.secrets_calls(), [])

    def test_gh_app_owner_refusal_stops_the_direct_owner_override(self):
        owner = "trajectory-labs-pbc"
        self.refuse_owner(owner)

        with patch.dict(os.environ, {"GH_APP_OWNER": owner}):
            rc, stdout, stderr = self.run_main(["agent"])

        self.assertEqual(
            (rc, stdout, stderr),
            (1, "", self.refusal_detail("agent", owner) + "\n"),
        )

    def test_broker_pending_or_denied_names_machine_login_and_the_brokers_cause(self):
        # This catches propagating a broker refusal without the actionable
        # machine-login remedy, swapping identity to the personal token, or dropping what the
        # broker said: a request waiting for a person and a denial read alike without it.
        for exit_code, cause in (
            ("75", "agent-secrets: request 1 is waiting for approval"),
            ("77", "agent-secrets: request 2 was denied: requester-not-listed"),
        ):
            with self.subTest(exit_code=exit_code), patch.dict(
                os.environ, {"CLIENT_STUB_EXIT": exit_code, "CLIENT_STUB_STDERR": cause}
            ):
                rc, stdout, stderr = self.run_main(
                    ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
                )
            self.assertEqual((rc, stdout), (1, "quit=1\n"))
            self.assertIn("agent-secrets-login", stderr)
            self.assertIn(cause, stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_broker_unreachable_quits_naming_the_cause_and_never_reads_secretsd(self):
        # A broker outage must stop git with the reason agent-secrets gave, never fall back
        # to the personal token or to an App key in secretsd.
        cause = "agent-secrets: nothing answered at 127.0.0.1:9: the connection was refused"
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1", "CLIENT_STUB_STDERR": cause}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(cause, stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_the_clients_enrollment_wait_notices_are_never_the_cause(self):
        # The client says it waits for a launcher still enrolling the box before its own
        # refusal; the cause is the refusal, whether the launcher finished in that wait and a
        # later step failed, or the wait ran out.
        notices = (
            "agent-secrets: the launcher is still enrolling this process (/run/user/1/agent-secrets/enrollment.pending is there); waiting up to 20s for its key.pem and enrollment\n"
            "agent-secrets: still waiting for the launcher's enrollment\n"
        )
        for cause in (
            "agent-secrets: nothing answered at 127.0.0.1:9: the connection was refused",
            "agent-secrets: /run/user/1/agent-secrets/key.pem: not a PEM file (waited 20s while /run/user/1/agent-secrets/enrollment.pending was there)",
        ):
            with self.subTest(cause=cause), patch.dict(
                os.environ, {"CLIENT_STUB_EXIT": "1", "CLIENT_STUB_STDERR": notices + cause}
            ):
                rc, stdout, stderr = self.run_main(
                    ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
                )
                self.assertEqual((rc, stdout), (1, "quit=1\n"))
                self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_the_cause_is_the_clients_last_line_after_its_notices(self):
        # The client writes its notices (a request that waits for a person, a sign-in it cannot keep
        # renewed, a TLS handshake timeout record and the status poll that failed on it) and then the
        # line that ends the command, which holds the poll notice's words: the cause is that last
        # line. main's broker_failure_cause, which took the first line that is not a launcher
        # enrollment notice, names the first notice, so it fails here.
        request = "0b5c6f1e-2d3a-4c5b-9e8f-7a6b5c4d3e2f"
        cause = (
            f"agent-secrets: request {request} to the broker AGENT_SECRETS_URL names (GCP Secret Manager) is in "
            f'unexpected state "; still waiting for request {request}"'
        )
        output = (
            f"agent-secrets: request {request} to the broker AGENT_SECRETS_URL names (GCP Secret Manager) is waiting "
            "for approval; waiting up to 30m0s\n"
            "agent-secrets: waiting for alice@example.com to approve it on the secrets broker: "
            f"https://broker.example:8443/requests/{request}\n"
            "agent-secrets: alice@example.com's sign-in enrollment is not kept renewed (record the pending request in "
            "the sign-in's renewal directory in the sign-in store (AGENT_SECRETS_SIGNIN_DIR, or "
            "$XDG_STATE_HOME/agent-secrets/signins where it is unset): open: permission denied), so its grants and "
            "its requests waiting for a person end when its lease lapses\n"
            "agent-secrets: tls handshake timeout recorded: host=broker.example:8443 event=handshake_timeout "
            "go_dns_s=0.001 go_connect_s=0.002 go_tls_start_s=0.003 go_tls_done_s=- go_tls_version=- go_tls_curve=- "
            'go_error="net/http: TLS handshake timeout" curl_namelookup_s=0.001 curl_connect_s=0.002 '
            "curl_appconnect_s=0.005 curl_total_s=0.010 curl_exit=0 proc_user_s=0.010 proc_sys_s=0.005 "
            "cpu_quota_us=max cpu_period_us=100000 cpu_usage_s=1.234 pids=12 bound_s=10.000 at=2026-12-03T20:00:00Z\n"
            "agent-secrets: the broker at broker.example:8443 did not answer in time: GET "
            "https://broker.example:8443/v1/requests/(the request id, not printed) (AGENT_SECRETS_URL names "
            f"https://broker.example:8443): net/http: TLS handshake timeout; still waiting for request {request}\n"
            f"{cause}"
        )
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1", "CLIENT_STUB_STDERR": output}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_the_cause_is_the_clients_last_line_when_it_exits_2(self):
        # A read-only request passes --target, which this end line needs. The client writes the
        # sign-in source it passed over for the helper, and the request that waits for a person, then
        # refuses a release that dropped the target and exits 2: the cause is that last line. main's
        # broker_failure_cause names the first notice, so it fails here.
        cause = (
            "agent-secrets: the broker AGENT_SECRETS_URL names (GCP Secret Manager) released GITHUB_APP_SJAWHAR_READ "
            "without its --target, as a broker from before --target does; nothing was run: the broker is too old "
            "for --target"
        )
        output = (
            "agent-secrets: alice@example.com's sign-in holds no live enrollment, and this machine cannot renew it: no "
            "sign-in client is set (AGENT_SECRETS_SIGNIN_CLIENT_ID and AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE); "
            "using the helper source\n"
            "agent-secrets: request 0b5c6f1e-2d3a-4c5b-9e8f-7a6b5c4d3e2f to the broker AGENT_SECRETS_URL names (GCP "
            "Secret Manager) is waiting for approval; waiting up to 30m0s\n"
            "agent-secrets: waiting for anyone signed in to the secrets broker to approve it\n"
            f"{cause}"
        )
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "2", "CLIENT_STUB_STDERR": output}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get", "--read-only"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("a --repo/--read-only token has no fallback", stderr)
        self.assertIn(f"failed (exit 2): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_a_flag_parse_error_is_the_cause_before_its_usage_text(self):
        # A flag-parse error: the legion-envoy-v35.99.0 client writes its error line, then the usage
        # text, and exits 2 (below, the first 46 of the 50 lines it wrote for --wait nope). No line
        # has the prefix, so the cause is the first line that is not empty. main's
        # broker_failure_cause also names the first line, so it passes here.
        cause = "invalid value for flag -wait"
        output = (
            "invalid value for flag -wait\n"
            "usage: agent-secrets NAME[=VARIABLE]... [--reason TEXT] [--wait DURATION] [--ttl DURATION] [--target ACCOUNT[/REPOSITORY]]... -- <command> [args...]\n"
            "\n"
            "Request secrets, wait up to --wait (default 30m) for a person to decide, and run <command>\n"
            "with each granted secret in its environment; nothing runs unless all are granted. For a\n"
            "secret behind the airlock, its placeholder goes in each variable its kind declares and in\n"
            "the variable of its own name where that name is a shell name; an AWS key pair fills\n"
            "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and, with a session slot, AWS_SESSION_TOKEN from\n"
            "its slots. An AWS key pair takes no =VARIABLE. NAME=VARIABLE moves a value, or the\n"
            "placeholder of a kind that declares at most one variable, into VARIABLE alone. Inherited\n"
            "values of granted names, their kinds' variables, an AWS pair's three and any VARIABLE\n"
            "are dropped. A form this run cannot carry out — a malformed or repeated name, two secrets\n"
            "of one kind, two names claiming or filling one variable, a dotted name of no kind without\n"
            "=VARIABLE, =VARIABLE on a kind of more than one variable or an AWS pair, two GitHub names,\n"
            "or a variable this run sets or keeps — exits 2 before the request (from the arguments and\n"
            "GET /v1/settings) or after the release and before <command> starts. Behind the airlock, git\n"
            "also gets GIT_CONFIG_* pairs after any inherited pairs: the run's proxy for each bound\n"
            "host, and for a GitHub grant a credential helper that answers the run's placeholder. One\n"
            "line on stderr names those secrets and the broker and store they came from, never a value.\n"
            "A name a person must approve needs --reason; with none the whole request is denied. The\n"
            "grant lasts --ttl, or 15 minutes when any secret is human tier and 12 hours otherwise\n"
            "(until this session ends when every secret is tagged default-grant=session). The release\n"
            "names <command>'s first 32 arguments, each cut to 256 bytes, and this call's --reason to the\n"
            "broker, which logs them with the reason of the request the grant came of, each value of 8 bytes\n"
            "or more the release hands out and each credential of a known shape replaced by [redacted]. Any\n"
            "other secret on the command line, a shorter value among them, is logged as typed: pass secrets\n"
            "in the environment, never as arguments.\n"
            "--target narrows the one NAME's GitHub profile to ACCOUNT, or to ACCOUNT/REPOSITORY,\n"
            "given once for each repository of one account, at most 100 times. It never widens the\n"
            "profile; a run of two NAMEs with a target, or targets of two accounts, exits 2 and sends\n"
            "nothing. A GitHub profile's NAME holds the JSON object of installations the release\n"
            "makes, or one token where the profile says \"value\": \"token\". GitHub answers 401 to the\n"
            "object sent as a token, so <command> reads one account's token out of it, keyed by the\n"
            "login as GitHub writes it. For a login the object does not hold, jq -r alone prints\n"
            "null and exits 0, and GitHub answers 401 to that too, so the command stops on jq -e:\n"
            "  sh -c 'token=$(printf %s \"$NAME\" | jq -er \".installations[\\\"ACCOUNT\\\"].token\") ||\n"
            "    { echo \"no token for ACCOUNT\" >&2; exit 1; }; GH_TOKEN=$token gh ...'\n"
            "Never echo $NAME to see its shape: that writes a live token into the caller's logs or\n"
            "transcript. One line on stderr names for each account of a GitHub profile the permissions\n"
            "its token leaves out, since the installation does not hold them.\n"
            "\n"
            "flags:\n"
            "  -reason string\n"
            "    \twhy these secrets are needed; necessary where a person approves\n"
            "  -target value\n"
            "    \tnarrow the one NAME's GitHub profile to ACCOUNT, or to ACCOUNT/REPOSITORY (repeatable, all of one account)"
        )
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "2", "CLIENT_STUB_STDERR": output}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 2): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_the_release_line_is_the_cause_when_the_command_fails(self):
        # The command ran after the release and failed: the client wrote what a GitHub profile's
        # token leaves out, a relative trust setting and the line that names the released secrets,
        # and then the command wrote its own line, which has no prefix. The cause is the release
        # line, the last with the prefix. main's broker_failure_cause names the first notice, so it
        # fails here.
        cause = "agent-secrets: GITHUB_APP_SJAWHAR from the broker AGENT_SECRETS_URL names (GCP Secret Manager)"
        output = (
            "agent-secrets: the profile GITHUB_APP_SJAWHAR left out checks:write for acme-org, since the installation "
            "there does not hold them\n"
            "agent-secrets: SSL_CERT_FILE is a relative path, resolved for the trust bundle from the directory the "
            "command starts in\n"
            f"{cause}\n"
            "printenv: write error: No space left on device"
        )
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1", "CLIENT_STUB_STDERR": output}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_an_empty_stderr_is_no_message(self):
        # When the client writes nothing on stderr, or only blank lines, the cause is "no message".
        # main's broker_failure_cause gives the same, so it passes there too.
        for stderr in ("", "\n  \n"):
            with self.subTest(stderr=stderr):
                self.assertEqual(gh_app_token.broker_failure_cause(stderr), "no message")

    def test_uninstalled_owner_without_fallback_secret_quits(self):
        del self.git_config["gh-app.agent.fallback-secret"]

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
        )

        self.assertEqual(rc, 1)
        self.assertEqual(stdout, "quit=1\n")
        self.assertIn(
            "no App installation for owner METR and no fallback-secret on profile agent", stderr
        )
        self.assertEqual(self.secrets_calls(), [])

    def test_the_client_and_secrets_run_in_the_shims_own_checkout(self):
        # The agent-secrets client and secrets can be mise's shims, and mise trusts the project config of the
        # directory it runs in under CI=true; so each runs in this shim's own dotfiles tree, never in the caller's
        # checkout. Until 2026-11-23 each ran in the caller's, and a checkout's `.mise.toml` ran while the token was
        # minted.
        log = Path(self.temp_dir.name) / "cwd.log"
        for name in ("secrets", "agent-secrets"):
            stub = self.stub_dir / name
            recorder = f"#!/bin/sh\nprintf '{name} %s\\n' \"$PWD\" >> '{log}'\n"
            stub.write_text(stub.read_text().replace("#!/bin/sh\n", recorder, 1))
        caller = Path(self.temp_dir.name) / "caller-checkout"
        caller.mkdir()
        previous = os.getcwd()
        os.chdir(caller)
        try:
            rc, _, stderr = self.run_main(["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
        finally:
            os.chdir(previous)
        self.assertEqual(rc, 0, stderr)
        own = MODULE_PATH.resolve().parents[1]
        ran = sorted(set(log.read_text().splitlines()))
        self.assertEqual(ran, [f"agent-secrets {own}", f"secrets {own}"], stderr)

    def test_uninstalled_owner_with_unreadable_fallback_secret_quits(self):
        self.git_config["gh-app.agent.fallback-secret"] = "GH_MISSING_TOKEN"

        rc, stdout, stderr = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
        )

        self.assertEqual(rc, 1)
        self.assertEqual(stdout, "quit=1\n")
        self.assertIn("failed to fetch secret GH_MISSING_TOKEN", stderr)
        self.assertIn("secret 'GH_MISSING_TOKEN' not found", stderr)

    def test_uninstalled_owner_prints_fallback_secret_in_cli_mode(self):
        rc, stdout, _ = self.run_main(["agent", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"))

        del self.git_config["gh-app.agent.fallback-secret"]
        rc, stdout, stderr = self.run_main(["agent", "--owner", "METR"])
        self.assertEqual((rc, stdout), (1, ""))
        self.assertIn("no App installation for owner METR", stderr)

    def test_missing_owner_falls_through_in_credential_mode_only(self):
        rc, stdout, _ = self.run_main(["agent", "get"], stdin="host=github.com\n\n")
        self.assertEqual((rc, stdout), (0, ""))
        rc, _, stderr = self.run_main(["agent"])
        self.assertEqual(rc, 1)
        self.assertIn("target owner required", stderr)

    def test_real_error_emits_quit_to_stop_gits_helper_chain(self):
        with patch.object(
            gh_app_token, "get_token", side_effect=gh_app_token.AppTokenError("secret missing")
        ):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
            )
        self.assertEqual(rc, 1)
        self.assertIn("quit=1", stdout)
        self.assertNotIn("password=", stdout)
        self.assertIn("secret missing", stderr)

    def test_credential_mode_emits_git_credential_response(self):
        rc, stdout, _ = self.run_main(
            ["agent", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
        )

        self.assertEqual(rc, 0)
        self.assertIn("username=x-access-token", stdout)
        self.assertIn("password=broker-token-sjawhar", stdout)

    def test_token_cache_is_partitioned_by_profile_and_owner(self):
        token_data = {
            "token": "cached-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("agent", "sjawhar"), token_data)
        self.assertEqual(gh_app_token.get_cached_token("agent", "sjawhar"), "cached-token")
        self.assertIsNone(gh_app_token.get_cached_token("agent", "trajectory-labs-pbc"))
        self.assertIsNone(gh_app_token.get_cached_token("other-profile", "sjawhar"))

    def test_a_profile_whose_app_id_changes_never_gets_the_old_apps_token(self):
        # Given: a token cached for the profile while it named one App. On 2026-10-26 the
        # review profile was first declared with the wrong App id, then corrected; the cache
        # kept answering with the first App's token for any later id, nonsense ones included.
        token_data = {
            "token": "old-app-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("agent", "sjawhar"), token_data)
        # When: the profile's app-id changes, and a caller asks for a token.
        self.git_config["gh-app.agent.app-id"] = "9999999"
        rc, stdout, _ = self.run_main(["agent", "--owner", "sjawhar"])
        # Then: the old App's token is not reused; the broker is asked for a fresh release.
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_cached_token_is_reused_only_with_the_life_the_caller_asks_for(self):
        # Given: a cached token with twelve minutes left, the way a long `gh run watch`
        # was handed one and failed with 401 twelve minutes in (2026-10-22).
        token_data = {
            "token": "cached-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=12)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("agent", "sjawhar"), token_data)
        request = "host=github.com\npath=sjawhar/repo.git\n\n"

        # When: a caller asks with no lifetime, then for half an hour.
        _, default_answer, _ = self.run_main(["agent", "get"], stdin=request)
        with patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "1800"}):
            _, long_answer, _ = self.run_main(["agent", "get"], stdin=request)

        # Then: the default keeps the five-minute margin and reuses the cache; the
        # half-hour caller gets a fresh release, which replaces the cached token.
        self.assertIn("password=cached-token", default_answer)
        self.assertIn("password=broker-token-sjawhar", long_answer)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(gh_app_token.get_cached_token("agent", "sjawhar"), "broker-token-sjawhar")

    def test_a_fresh_broker_release_is_returned_when_the_request_exceeds_an_hour(self):
        # A caller asking for more than GitHub's hour gets the fresh token, not a loop.
        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                gh_app_token.get_token("agent", "sjawhar", 10**9, refused=frozenset()),
                "broker-token-sjawhar",
            )
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_malformed_min_lifetime_refuses(self):
        with patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "an hour"}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
            )
        self.assertEqual(rc, 1)
        self.assertIn("quit=1", stdout)
        self.assertIn("GH_APP_TOKEN_MIN_LIFETIME must be a whole number", stderr)

    def test_cache_directory_created_with_mode_0700(self):
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("agent", "sjawhar"), {})
        self.assertEqual(gh_app_token.CACHE_DIR.stat().st_mode & 0o777, 0o700)

    def test_a_narrowed_token_asks_for_its_profile_with_a_target(self):
        # 2026-10-25 (INFRA-322): the Lean VMs get a token that can only read one repository. The
        # broker serves named profiles: --read-only asks for the profile's read secret
        # (broker-secret with _READ appended), else broker-secret itself, and the narrowing is
        # one --target, the owner alone or owner/repo for each --repo.
        cases = {
            "a repository, read-only": (
                ["--owner", "sjawhar", "--repo", "sjawhar/proofs-internal", "--read-only"],
                ("--target", "sjawhar/proofs-internal"),
                "GITHUB_APP_SJAWHAR_READ",
            ),
            "the owner, read-only": (
                ["--owner", "Sjawhar", "--read-only"],
                ("--target", "sjawhar"),
                "GITHUB_APP_SJAWHAR_READ",
            ),
            "two repositories, the App's own permissions": (
                ["--owner", "sjawhar", "--repo", "proofs", "--repo", "sjawhar/lean"],
                ("--target", "sjawhar/lean", "--target", "sjawhar/proofs"),
                "GITHUB_APP_SJAWHAR",
            ),
        }
        self.set_broker_response(NARROWED_RESPONSE)
        for name, (flags, narrowing, secret) in cases.items():
            with self.subTest(case=name):
                self.client_log.unlink(missing_ok=True)
                for cached in self.cache_dir.glob("token-*"):
                    cached.unlink()
                rc, stdout, stderr = self.run_main(["agent", *flags])
                self.assertEqual((rc, stdout), (0, "broker-token-sjawhar-narrowed\n"), stderr)
                self.assertEqual(self.client_calls(), self.broker_command("sjawhar", narrowing, secret))
        self.assertEqual(self.secrets_calls(), [])

    def test_help_says_read_only_asks_for_the_read_profile(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit):
            gh_app_token.parse_args(["--help"])
        help_text = " ".join(stdout.getvalue().split())
        self.assertIn(
            "--read-only ask for the profile's read secret, its broker-secret with _READ appended "
            "(contents:read and metadata:read), narrowed with --target to the owner or to each --repo; "
            "never falls back to the personal token",
            help_text,
        )

    def test_a_narrowed_token_and_the_owner_wide_token_never_share_a_cache_entry(self):
        owner_wide = {
            "token": "owner-wide-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("agent", "sjawhar"), owner_wide)
        self.set_broker_response(NARROWED_RESPONSE)
        narrowed = ["agent", "--owner", "sjawhar", "--repo", "proofs-internal", "--read-only"]

        scoped = self.run_main(narrowed)
        wide = self.run_main(["agent", "--owner", "sjawhar"])
        again = self.run_main(narrowed)

        # The narrowed request asked the broker once and cached its token apart; the
        # owner-wide cache was neither used for it nor replaced by it.
        self.assertEqual(scoped[:2], (0, "broker-token-sjawhar-narrowed\n"))
        self.assertEqual(wide[:2], (0, "owner-wide-token\n"))
        self.assertEqual(again[:2], (0, "broker-token-sjawhar-narrowed\n"))
        self.assertEqual(len([arg for arg in self.client_calls() if arg == "--reason"]), 1)
        self.assertEqual(gh_app_token.get_cached_token("agent", "sjawhar"), "owner-wide-token")

    def test_a_narrowed_request_never_falls_back_to_the_personal_token(self):
        # The personal token cannot be narrowed: an owner the broker will not narrow a
        # token for (it refuses one github-owners does not list) and a release that
        # names no installation for the owner both refuse, never reading the PAT.
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1"}):
            rc, stdout, stderr = self.run_main(
                ["agent", "get", "--read-only"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("a --repo/--read-only token has no fallback", stderr)

        self.set_broker_response(release())
        rc, stdout, stderr = self.run_main(["agent", "--owner", "METR", "--repo", "hawk"])
        self.assertEqual((rc, stdout), (1, ""))
        self.assertIn("a --repo/--read-only token has no fallback", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def cache_entry(self, owner, token, checked_seconds_ago, scope=None, left=timedelta(minutes=50)):
        """Cache token for owner (and scope) with left before it lapses, its last check at GitHub
        checked_seconds_ago seconds back: negative is in the future, and None is an entry with no
        check, which a shim from before the check wrote."""
        now = datetime.now(timezone.utc)
        entry = {"token": token, "expires_at": (now + left).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if checked_seconds_ago is not None:
            entry["checked_at"] = (now - timedelta(seconds=checked_seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cache_file = gh_app_token.token_cache_file("agent", owner, gh_app_token.scope_key(scope))
        gh_app_token.write_cache_file(cache_file, entry)
        return cache_file

    def assert_checked_between(self, cache_file, before, after):
        """cache_file's checked_at is a time between before and after (it is kept to the second)."""
        checked = datetime.fromisoformat(json.loads(cache_file.read_text())["checked_at"].replace("Z", "+00:00"))
        self.assertLessEqual(before.replace(microsecond=0), checked)
        self.assertLessEqual(checked, after)

    def broker_mints(self):
        return len([arg for arg in self.client_calls() if arg == "--reason"])

    def test_a_cached_token_github_revoked_is_dropped_and_minted_once_afresh(self):
        # Given: a cached token GitHub has revoked since (2026-11-22: a leaked token's revoke left
        # every call for its repository with the dead token and a 401 until it lapsed), its last
        # check 61 s back, past the 60 s interval; never checked; or checked "in the future".
        cases = (
            ("narrowed", ["agent", "--owner", "sjawhar", "--repo", "oh-my-pi"], {"repositories": ["oh-my-pi"]},
             NARROWED_RESPONSE, "broker-token-sjawhar-narrowed"),
            ("owner-wide", ["agent", "--owner", "sjawhar"], None, BROKER_RESPONSE, "broker-token-sjawhar"),
        )
        for name, argv, scope, response, fresh in cases:
            for checked in (61, None, -120):
                with self.subTest(token=name, checked_seconds_ago=checked):
                    self.client_log.unlink(missing_ok=True)
                    self.github.requests.clear()
                    cache_file = self.cache_entry("sjawhar", "revoked-token", checked, scope)
                    self.github.revoked.add("revoked-token")
                    self.set_broker_response(response)

                    rc, stdout, stderr = self.run_main(argv)

                    # Then: GitHub is asked once, the dead token is not served, and one fresh
                    # token is minted and cached in its place.
                    self.assertEqual((rc, stdout), (0, fresh + "\n"), stderr)
                    self.assertEqual(self.github.requests, [("/rate_limit", "revoked-token")])
                    self.assertIn("GitHub answered 401 for the cached token", stderr)
                    self.assertNotIn("revoked-token", stderr)
                    self.assertEqual(self.broker_mints(), 1)
                    self.assertEqual(json.loads(cache_file.read_text())["token"], fresh)
                    # And the next call is served the fresh token from the cache: it was checked
                    # when minted, so neither GitHub nor the broker is asked again.
                    self.assertEqual(self.run_main(argv), (0, fresh + "\n", ""))
                    self.assertEqual(len(self.github.requests), 1)
                    self.assertEqual(self.broker_mints(), 1)

    def test_a_cached_token_checked_inside_the_interval_is_served_without_asking_github(self):
        # Given: a cached token last checked 30 s back, inside the 60 s interval, that GitHub
        # would answer 401 for if asked.
        self.cache_entry("sjawhar", "revoked-token", 30)
        self.github.revoked.add("revoked-token")

        rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        # Then: it is served as cached, and neither GitHub nor the broker is asked: a revoke is
        # seen at the next check, at most a minute late, and a call in between costs nothing.
        self.assertEqual((rc, stdout, stderr), (0, "revoked-token\n", ""))
        self.assertEqual(self.github.requests, [])
        self.assertEqual(self.client_calls(), [])

    def test_a_live_cached_token_is_checked_once_an_interval_and_the_check_recorded(self):
        cache_file = self.cache_entry("sjawhar", "live-token", 61)

        before = datetime.now(timezone.utc)
        first = self.run_main(["agent", "--owner", "sjawhar"])
        second = self.run_main(["agent", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n")
        after = datetime.now(timezone.utc)

        self.assertEqual(first, (0, "live-token\n", ""))
        self.assertEqual(second[0], 0)
        self.assertIn("password=live-token", second[1])
        self.assertEqual(self.github.requests, [("/rate_limit", "live-token")])
        self.assertEqual(self.client_calls(), [])
        self.assert_checked_between(cache_file, before, after)

    def test_any_answer_but_401_or_none_serves_the_cached_token_and_records_the_check(self):
        # GitHub refusing for another reason (a rate limit, an outage), a reply that is not HTTP,
        # or no answer at all says nothing about the token: it is served as before, and the check
        # is not repeated inside the interval, so an outage costs one wait a minute, not one a call.
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            nothing_listens = f"http://127.0.0.1:{closed.getsockname()[1]}"
        for answer in (403, 429, 500, 503, "not-http", None):
            with self.subTest(answer=answer):
                self.github.requests.clear()
                cache_file = self.cache_entry("sjawhar", "cached-token", 61)
                api = self.github.url
                if answer is None:
                    api = nothing_listens
                else:
                    self.github.answers["cached-token"] = answer
                before = datetime.now(timezone.utc)
                with patch.object(gh_app_token, "GITHUB_API", api):
                    first = self.run_main(["agent", "--owner", "sjawhar"])
                    second = self.run_main(["agent", "--owner", "sjawhar"])
                after = datetime.now(timezone.utc)
                self.assertEqual(first, (0, "cached-token\n", ""))
                self.assertEqual(second, (0, "cached-token\n", ""))
                self.assertEqual(len(self.github.requests), 0 if answer is None else 1)
                self.assertEqual(self.client_calls(), [])
                self.assert_checked_between(cache_file, before, after)

    def test_a_github_that_does_not_answer_holds_the_call_only_for_the_timeout(self):
        # GitHub accepts the connection and says nothing for 3 s; the shim waits LIVENESS_TIMEOUT
        # (here 0.5 s) for it, then serves the cached token and records the check.
        cache_file = self.cache_entry("sjawhar", "cached-token", 61)
        self.github.during = lambda: time.sleep(3)

        before = datetime.now(timezone.utc)
        with patch.object(gh_app_token, "LIVENESS_TIMEOUT", 0.5):
            answer = self.run_main(["agent", "--owner", "sjawhar"])
        after = datetime.now(timezone.utc)

        self.assertEqual(answer, (0, "cached-token\n", ""))
        self.assertLess((after - before).total_seconds(), 2.5)
        self.assertEqual(self.client_calls(), [])
        self.assert_checked_between(cache_file, before, after)

    def test_a_check_never_replaces_an_entry_another_call_wrote_while_it_was_out(self):
        # Given: a stale entry whose check is out when another call caches a fresh token there
        # (its mint after a 401, or a GH_APP_TOKEN_MIN_LIFETIME caller's).
        cache_file = self.cache_entry("sjawhar", "cached-token", 61)
        fresh = {"token": "fresh-token", "expires_at": "2099-01-01T00:00:00Z", "checked_at": checked_now()}
        self.github.during = lambda: gh_app_token.write_cache_file(cache_file, fresh)

        answer = self.run_main(["agent", "--owner", "sjawhar"])

        # Then: the checked token is served, and the record of its check does not put the older
        # token back over the fresh one.
        self.assertEqual(answer, (0, "cached-token\n", ""))
        self.assertEqual(json.loads(cache_file.read_text()), fresh)

    def test_a_drop_waits_for_the_token_cache_lock_and_keeps_what_was_written_under_it(self):
        # A drop's compare and remove run under the lock every cache write of a mint takes, so a
        # fresh token written between the compare and the remove is never removed.
        cache_file = self.cache_entry("sjawhar", "revoked-token", 61)
        fresh = {"token": "fresh-token", "expires_at": "2099-01-01T00:00:00Z", "checked_at": checked_now()}
        drop = threading.Thread(target=gh_app_token.settle_checked_entry, args=(cache_file, "revoked-token", None))
        with gh_app_token.token_cache_locked():
            drop.start()
            drop.join(0.5)
            self.assertTrue(drop.is_alive(), "the drop did not wait for the token-cache lock")
            gh_app_token.write_cache_file(cache_file, fresh)
        drop.join(10)
        self.assertFalse(drop.is_alive())
        self.assertEqual(json.loads(cache_file.read_text()), fresh)

    def test_a_cached_token_whose_check_outlasts_the_life_asked_for_is_not_served(self):
        # Given: a cached token with about 1810 s left, a caller that needs 1800 s, and a check
        # during which the shim's clock moves on 20 s.
        class Clock(datetime):
            offset = timedelta(0)

            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + cls.offset

        self.cache_entry("sjawhar", "cached-token", 61, left=timedelta(seconds=1811))
        self.github.during = lambda: setattr(Clock, "offset", timedelta(seconds=20))

        with patch.object(gh_app_token, "datetime", Clock), \
                patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "1800"}):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])

        # Then: the token was checked, and, now short of the life asked for, is not served; a
        # fresh one is.
        self.assertEqual(self.github.requests, [("/rate_limit", "cached-token")])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.broker_mints(), 1)

class BoxEnrollmentWait(unittest.TestCase):
    """A new agent box has no broker identity for its first ~100 s, so its first GitHub call
    waits for the enrollment instead of failing it (dispatch://INFRA-702). The wait is keyed on
    the enrollment.pending marker scripts/agentbox writes and keeps fresh, and on nothing else:
    a host session has no key dir of that shape, so it never waits at all.
    """

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp_dir: tempfile.TemporaryDirectory[str]
        self.key_dir: Path
        self.marker: Path

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.key_dir = Path(self.temp_dir.name) / "agent-secrets"
        self.key_dir.mkdir()
        self.marker = self.key_dir / gh_app_token.ENROLLMENT_MARKER

    def wait(self, sleep, environment=None):
        """wait_for_box_enrollment with `sleep` standing in for time.sleep, in environment (by
        default one naming this test's key dir); returns its stderr."""
        if environment is None:
            environment = {"AGENT_SECRETS_KEY_DIR": str(self.key_dir)}
        err = io.StringIO()
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(gh_app_token.time, "sleep", sleep),
            redirect_stderr(err),
        ):
            gh_app_token.wait_for_box_enrollment()
        return err.getvalue()

    def never_sleeps(self, seconds):
        self.fail(f"waited {seconds}s where nothing says an enrollment is under way")

    def test_a_host_session_never_waits(self):
        """A host session's key dir is its runtime dir's agent-secrets, which holds the helper's
        socket and no marker; a marker in another dir holds nothing."""
        self.marker.touch()
        host = Path(self.temp_dir.name) / "host-runtime"
        (host / "agent-secrets").mkdir(parents=True)
        (host / "agent-secrets" / "helper.sock").touch()
        self.assertEqual(self.wait(self.never_sleeps, environment={"XDG_RUNTIME_DIR": str(host)}), "")

    def test_a_box_whose_enrollment_has_ended_never_waits(self):
        self.assertEqual(self.wait(self.never_sleeps), "")

    def test_a_marker_no_launcher_is_renewing_never_waits(self):
        """The launcher renews the marker while it works; one older than the client's own trust
        window means the launcher is gone, and waiting for it would hang the call."""
        self.marker.touch()
        stale = gh_app_token.time.time() - gh_app_token.ENROLLMENT_MARKER_FRESH_SECONDS - 10
        os.utime(self.marker, (stale, stale))
        self.assertEqual(self.wait(self.never_sleeps), "")

    def test_it_waits_until_the_enrollment_ends(self):
        self.marker.touch()
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if len(slept) == 3:
                self.marker.unlink()  # The launcher enrolled the box, or gave up.

        stderr = self.wait(sleep)
        self.assertEqual(len(slept), 3)
        # Said once, not once per second.
        self.assertEqual(stderr.count("still being enrolled"), 1)

    def test_the_wait_is_bounded_even_while_the_marker_stays_fresh(self):
        self.marker.touch()
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            os.utime(self.marker, None)  # A launcher that never finishes keeps it fresh.

        with patch.object(gh_app_token.time, "monotonic", lambda: clock[0]):
            self.wait(sleep)
        self.assertEqual(clock[0], gh_app_token.ENROLLMENT_WAIT_SECONDS)
        # Long enough for the 116 s a box took to enroll on 2026-11-01.
        self.assertGreaterEqual(gh_app_token.ENROLLMENT_WAIT_SECONDS, 160)

    def test_an_environment_without_the_key_dir_variable_waits_on_the_clients_default(self):
        """An environment without AGENT_SECRETS_* (omp's eval kernel, before omp/config.yml passed them on) still
        reaches the box's key dir: the agent-secrets client falls back to $XDG_RUNTIME_DIR/agent-secrets, so
        the wait does too, or the client would meet the marker with only its own 20 s."""
        self.marker.touch()
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            self.marker.unlink()

        stderr = self.wait(sleep, environment={"XDG_RUNTIME_DIR": self.temp_dir.name})
        self.assertEqual(len(slept), 1)
        self.assertEqual(stderr.count("still being enrolled"), 1)

    def test_a_named_key_dir_is_the_only_one_read(self):
        """The client reads the default only when AGENT_SECRETS_KEY_DIR is unset, so a marker in
        the default dir does not hold a call whose named key dir has none."""
        self.marker.touch()
        named = Path(self.temp_dir.name) / "named"
        named.mkdir()
        environment = {"AGENT_SECRETS_KEY_DIR": str(named), "XDG_RUNTIME_DIR": self.temp_dir.name}
        self.assertEqual(self.wait(self.never_sleeps, environment=environment), "")

    def test_with_neither_variable_the_key_dir_is_the_clients_last_default(self):
        """The client's last default is helper.DefaultSocket's directory under /run/user/<uid>."""
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gh_app_token.box_key_dir(), Path(f"/run/user/{os.getuid()}") / "agent-secrets")



class CacheOffTheRootDisk(unittest.TestCase):
    """The cache and decisions.log live on /mnt/nvme/<user> where that disk is, seeded once from the old
    ~/.cache/gh-app-token; and a credential answer never waits for the decision log. On 2026-11-03 at
    09:50Z 428 helper processes sat writing decisions.log on the stalled root disk and every push hung."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp_dir: tempfile.TemporaryDirectory[str]
        self.root: Path

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_the_old_cache_is_copied_once_with_its_modes_and_a_note_is_left(self):
        old, new = self.root / "old", self.root / "nvme" / "gh-app-token"
        old.mkdir()
        for name in ("token-agent--app-1--acme.json", "covered-1.json"):
            (old / name).write_text("{}")
            (old / name).chmod(0o600)
        (old / "decisions.log").write_text("history\n")
        (old / "covered-1.lock").write_text("")
        gh_app_token.seed_cache_dir(new, old)
        self.assertEqual(sorted(p.name for p in new.iterdir()), ["covered-1.json", "token-agent--app-1--acme.json"])
        self.assertEqual((new / "covered-1.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(new.stat().st_mode & 0o777, 0o700)
        self.assertIn(str(new), (old / gh_app_token.MOVED_NOTE).read_text())
        self.assertEqual((old / "decisions.log").read_text(), "history\n")
        (old / "covered-1.json").write_text('{"changed": 1}')
        gh_app_token.seed_cache_dir(new, old)
        self.assertEqual((new / "covered-1.json").read_text(), "{}", "a published cache was replaced")

    def test_the_cache_is_on_nvme_only_when_that_directory_is_writable(self):
        # Inside an agent box that does not bind /mnt/nvme/<user>, the path exists as an empty
        # root-owned directory; choosing it failed every push from the box (LINUX-1274, 2026-11-04).
        from unittest import mock
        home_cache = Path.home() / ".cache" / "gh-app-token"
        with mock.patch.dict(os.environ, {"USER": "someone"}), \
                mock.patch.object(Path, "is_dir", return_value=True):
            with mock.patch.object(gh_app_token.os, "access", return_value=True):
                self.assertEqual(gh_app_token.default_cache_dir(), Path("/mnt/nvme/someone/gh-app-token"))
            with mock.patch.object(gh_app_token.os, "access", return_value=False):
                self.assertEqual(gh_app_token.default_cache_dir(), home_cache)
        with mock.patch.dict(os.environ, {"USER": "someone"}), \
                mock.patch.object(Path, "is_dir", return_value=False):
            self.assertEqual(gh_app_token.default_cache_dir(), home_cache)

    def test_the_answer_comes_while_the_decision_log_cannot_be_written(self):
        home = self.root / "home"
        cache = home / ".cache" / "gh-app-token"
        cache.mkdir(parents=True, mode=0o700)
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        (cache / "token-agent--app-123--acme.json").write_text(
            json.dumps({"token": "ghs_cached", "expires_at": expires, "checked_at": checked_now()})
        )
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text('[gh-app "agent"]\n\tapp-id = 123\n')
        log = cache / "decisions.log"
        os.mkfifo(log)  # opening it to append blocks until a reader comes: a log write that cannot finish
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "USER": "no-such-user-gh-app-token-test",
               "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1"}
        try:
            result = subprocess.run([sys.executable, str(MODULE_PATH), "agent", "--owner", "acme"], env=env,
                                    capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual((result.returncode, result.stdout), (0, "ghs_cached\n"), result.stderr)
            request = "protocol=https\nhost=github.com\npath=acme/repo.git\n\n"
            result = subprocess.run([sys.executable, str(MODULE_PATH), "agent", "get"], env=env, input=request,
                                    capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("password=ghs_cached", result.stdout)
        finally:
            # Unblock the detached log writers: each opens the FIFO, writes its line and exits.
            reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
            deadline = time.monotonic() + 30
            lines = b""
            while time.monotonic() < deadline and lines.count(b"\n") < 2:
                try:
                    lines += os.read(reader, 65536)
                except BlockingIOError:
                    pass
                time.sleep(0.05)
            os.close(reader)
        self.assertEqual(lines.count(b"\n"), 2, "the decision lines were not written once the log could be")

    def test_the_decision_log_writer_does_not_keep_a_lock_its_caller_passed_down(self):
        # A mise that holds .dotfiles-install.lock on an inherited descriptor runs this command as
        # its GitHub credential command; the detached log writer must not keep that lock while its
        # write waits (dispatch://INFRA-4798). The pipe behind decisions.log is full and nobody
        # reads it, so the writer waits in its write with the log open: the lock is probed then,
        # and only after that is the pipe read, so the writer still writes its line.
        import fcntl
        home = self.root / "home"
        cache = home / ".cache" / "gh-app-token"
        cache.mkdir(parents=True, mode=0o700)
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        (cache / "token-agent--app-123--acme.json").write_text(
            json.dumps({"token": "ghs_cached", "expires_at": expires, "checked_at": checked_now()})
        )
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text('[gh-app "agent"]\n\tapp-id = 123\n')
        log = cache / "decisions.log"
        os.mkfifo(log)
        # The test's own end, read-write so its open does not wait; filled, so a write waits.
        pipe = os.open(log, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, pipe)
        try:
            while True:
                os.write(pipe, b"x" * 4096)
        except BlockingIOError:
            pass
        fifo = os.stat(log)
        lock = self.root / "install.lock"
        held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "USER": "no-such-user-gh-app-token-test",
               "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1"}

        def writer():
            """The pid, other than this one, that has decisions.log open. Only processes of this
            test are looked at: each has the test's HOME in its environment."""
            marker = f"HOME={home}".encode()
            for pid in filter(str.isdigit, os.listdir("/proc")):
                if int(pid) == os.getpid():
                    continue
                try:
                    if marker not in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                        continue
                    fds = os.listdir(f"/proc/{pid}/fd")
                except OSError:
                    continue
                for fd in fds:
                    try:
                        target = os.stat(f"/proc/{pid}/fd/{fd}")
                    except OSError:
                        continue
                    if (target.st_dev, target.st_ino) == (fifo.st_dev, fifo.st_ino):
                        return int(pid)
            return None

        lines = b""
        try:
            try:
                result = subprocess.run([sys.executable, str(MODULE_PATH), "agent", "--owner", "acme"], env=env,
                                        pass_fds=(held,), capture_output=True, text=True, timeout=60, check=False)
            finally:
                os.close(held)
            self.assertEqual((result.returncode, result.stdout), (0, "ghs_cached\n"), result.stderr)
            deadline = time.monotonic() + 60
            while (pid := writer()) is None:
                self.assertLess(time.monotonic(), deadline, "waited 60 s for the decision-log writer to open decisions.log")
                time.sleep(0.05)
            probe = os.open(lock, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free = True
            except BlockingIOError:
                free = False
            finally:
                os.close(probe)
            self.assertTrue(free, f"the decision-log writer (pid {pid}), waiting on decisions.log, still holds the lock its caller passed down")
        finally:
            # Drain the pipe: the writer's write ends, it writes its line and exits.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and lines.count(b"\n") < 1:
                try:
                    lines += os.read(pipe, 65536)
                except BlockingIOError:
                    time.sleep(0.05)
        self.assertEqual(lines.count(b"\n"), 1, "the decision line was not written once the log could be")


class RefuseOwnerReadsOnlyTheMachinesOwnConfig(unittest.TestCase):
    """refuse-owner counts in ~/.config/git/config alone, read by the real git in a real process.
    Legion panes set XDG_CONFIG_HOME to a directory with no git config, and a plain `git config`
    then reads that directory's file in place of ~/.config/git/config: every refusal was skipped
    there (HOME-216)."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp_dir: tempfile.TemporaryDirectory[str]
        self.root: Path
        self.home: Path
        self.cache: Path
        self.machine_config: Path
        self.legion_xdg_config_home: Path
        self.secrets_log: Path
        self.client_log: Path
        self.env: dict[str, str]

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        self.cache = self.home / ".cache" / "gh-app-token"
        self.cache.mkdir(parents=True, mode=0o700)
        self.machine_config = self.home / ".config" / "git" / "config"
        self.machine_config.parent.mkdir(parents=True)
        # The profile where the dotfiles put it, in ~/.gitconfig. A plain `git config` reads that
        # file whatever XDG_CONFIG_HOME is, and does not read ~/.config/git/config while it is set.
        (self.home / ".gitconfig").write_text(
            '[gh-app "agent"]\n'
            "\tapp-id = 123\n"
            "\tbroker-secret = GITHUB_APP_SJAWHAR\n"
            "\tfallback-secret = SAMI_GH_PUBLIC_REPO_PAT\n"
        )
        # A Legion pane's XDG_CONFIG_HOME: a directory with no git/config in it.
        self.legion_xdg_config_home = self.root / "legion-xdg-config"
        self.legion_xdg_config_home.mkdir()
        stubs = self.root / "bin"
        stubs.mkdir()
        for name, contents in {"secrets": SECRETS_STUB, "agent-secrets": CLIENT_STUB}.items():
            (stubs / name).write_text(contents)
            (stubs / name).chmod(0o700)
        self.secrets_log = self.root / "secrets.log"
        self.client_log = self.root / "agent-secrets.log"
        self.env = {
            "PATH": f"{stubs}{os.pathsep}/usr/bin:/bin",
            "HOME": str(self.home),
            "USER": "no-such-user-gh-app-token-test",
            "GIT_CONFIG_NOSYSTEM": "1",
            "AGENT_SECRETS_KEY_DIR": str(self.root / "agent-secrets"),
            "SECRETS_STUB_LOG": str(self.secrets_log),
            "CLIENT_STUB_LOG": str(self.client_log),
            "CLIENT_STUB_RESPONSE": BROKER_RESPONSE,
            "DOTFILES_DIR": str(DOTFILES),
        }

    def cache_token(self, owner, token):
        (self.cache / f"token-agent--app-123--{owner}.json").write_text(
            json.dumps({"token": token, "expires_at": "2099-01-01T00:00:00Z", "checked_at": checked_now()})
        )

    def run_shim(self, env, *argv, stdin="", cwd=None):
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "agent", *argv],
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            cwd=self.root if cwd is None else cwd,
        )
        return result.returncode, result.stdout, result.stderr

    @staticmethod
    def calls(log):
        return log.read_text().splitlines() if log.exists() else []

    def test_the_machines_own_config_refuses_whether_or_not_xdg_config_home_is_set(self):
        self.machine_config.write_text(
            '[gh-app "agent"]\n'
            "\tapp-id = 123\n"
            "\trefuse-owner = trajectory-labs-pbc\n"
            "\trefuse-owner = Another-Refused-Owner\n"
        )
        for owner, token in {
            "trajectory-labs-pbc": "ghs_cached_refused",
            "another-refused-owner": "ghs_cached_second_refused",
            "allowed-owner": "ghs_cached_allowed",
        }.items():
            self.cache_token(owner, token)

        for name, env in {
            "XDG_CONFIG_HOME set, as in a Legion pane": {
                **self.env, "XDG_CONFIG_HOME": str(self.legion_xdg_config_home)
            },
            "XDG_CONFIG_HOME unset": self.env,
        }.items():
            with self.subTest(name):
                for owner in ("trajectory-labs-pbc", "another-refused-owner"):
                    self.assertEqual(
                        self.run_shim(env, "--owner", owner),
                        (1, "", GhAppTokenTests.refusal_detail("agent", owner) + "\n"),
                    )
                self.assertEqual(self.run_shim(env, "--owner", "allowed-owner"), (0, "ghs_cached_allowed\n", ""))
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(self.calls(self.client_log), [])

    def test_a_refuse_owner_only_the_global_config_holds_does_not_refuse(self):
        # GIT_CONFIG_GLOBAL stands in for ~/.gitconfig, which every machine with the dotfiles reads;
        # this machine has no ~/.config/git/config, so nothing refuses the owner.
        global_config = self.root / "global-gitconfig"
        global_config.write_text(
            '[gh-app "agent"]\n'
            "\tapp-id = 123\n"
            "\trefuse-owner = trajectory-labs-pbc\n"
        )
        self.cache_token("trajectory-labs-pbc", "ghs_cached_trajectory")

        self.assertEqual(
            self.run_shim({**self.env, "GIT_CONFIG_GLOBAL": str(global_config)}, "--owner", "trajectory-labs-pbc"),
            (0, "ghs_cached_trajectory\n", ""),
        )

    def test_a_machine_config_git_cannot_read_refuses_every_owner(self):
        # The section header never closes, so git exits 128 on the file. XDG_CONFIG_HOME is set, as
        # in a Legion pane, so the profile's other keys still come from ~/.gitconfig: reading the
        # broken file as "nothing refused" would go on to the broker for sjawhar.
        self.machine_config.write_text('[gh-app "agent"\n\trefuse-owner = trajectory-labs-pbc\n')
        env = {**self.env, "XDG_CONFIG_HOME": str(self.legion_xdg_config_home)}
        failure = (
            f"gh-app-token: failed to read gh-app.agent.refuse-owner from {self.machine_config}, "
            "so every owner is refused\n"
        )

        direct = self.run_shim(env, "--owner", "sjawhar")
        credential = self.run_shim(
            env, "get", stdin="protocol=https\nhost=github.com\npath=sjawhar/dotfiles.git\n\n"
        )

        self.assertEqual(direct, (1, "", failure))
        self.assertEqual(credential, (1, "quit=1\n", failure))
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(self.calls(self.client_log), [])
        self.assertEqual([path.name for path in self.cache.iterdir() if path.name != "decisions.log"], [])

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_a_machine_config_the_agent_cannot_read_refuses_every_owner(self):
        # A well-formed file that names the refused owner, but that this user may not read. git
        # warns "unable to access … Permission denied" and exits 1 with no output, the same status
        # as a missing file or key, so reading that status as "nothing refused" served the refused
        # owner's cached token. The docstring promises that a ~/.config/git/config git cannot read
        # refuses every owner (HOME-216 test round 2).
        self.machine_config.write_text('[gh-app "agent"]\n\trefuse-owner = trajectory-labs-pbc\n')
        self.machine_config.chmod(0)
        self.addCleanup(self.machine_config.chmod, 0o600)
        self.cache_token("trajectory-labs-pbc", "ghs_cached_refused")
        env = {**self.env, "XDG_CONFIG_HOME": str(self.legion_xdg_config_home)}
        failure = (
            f"gh-app-token: failed to read gh-app.agent.refuse-owner from {self.machine_config}, "
            "so every owner is refused\n"
        )

        direct = self.run_shim(env, "--owner", "trajectory-labs-pbc")
        credential = self.run_shim(
            env, "get", stdin="protocol=https\nhost=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
        )

        self.assertEqual(direct, (1, "", failure))
        self.assertEqual(credential, (1, "quit=1\n", failure))
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(self.calls(self.client_log), [])

    def test_a_machine_config_this_process_cannot_see_refuses_every_owner(self):
        # git exits 1 with nothing on stdout for a dangling link at the path, and for a file or a
        # directory it may not open (with only a warning on stderr): the same status as no file at
        # all. So each is decided before git runs. A file git cannot parse is its exit 128. In each
        # case the config names the refused owner and that owner's token is cached, so reading the
        # case as "nothing refused" serves it.
        refusing = '[gh-app "agent"]\n\trefuse-owner = trajectory-labs-pbc\n'
        git_dir = self.machine_config.parent

        def unreadable_file():
            self.machine_config.write_text(refusing)
            self.machine_config.chmod(0)

        def unsearchable_directory():
            self.machine_config.write_text(refusing)
            git_dir.chmod(0)

        def dangling_link():
            # The file the link named, which held the refusal, is gone.
            self.machine_config.symlink_to(self.root / "removed-config")

        def parse_error():
            self.machine_config.write_text('[gh-app "agent"\n\trefuse-owner = trajectory-labs-pbc\n')

        self.cache_token("trajectory-labs-pbc", "ghs_cached_refused")
        self.cache_token("allowed-owner", "ghs_cached_allowed")
        env = {**self.env, "XDG_CONFIG_HOME": str(self.legion_xdg_config_home)}
        failure = (
            f"gh-app-token: failed to read gh-app.agent.refuse-owner from {self.machine_config}, "
            "so every owner is refused\n"
        )

        for name, (arrange, needs_file_modes) in {
            "a file this user may not read (mode 000)": (unreadable_file, True),
            "an unsearchable ~/.config/git (mode 000)": (unsearchable_directory, True),
            "a dangling link at ~/.config/git/config": (dangling_link, False),
            "a file git cannot parse": (parse_error, False),
        }.items():
            with self.subTest(name):
                if needs_file_modes and os.geteuid() == 0:
                    self.skipTest("root reads a file whatever its mode")
                try:
                    arrange()
                    answers = {
                        "refused owner": self.run_shim(env, "--owner", "trajectory-labs-pbc"),
                        "allowed owner": self.run_shim(env, "--owner", "allowed-owner"),
                        "credential mode": self.run_shim(
                            env,
                            "get",
                            stdin="protocol=https\nhost=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n",
                        ),
                    }
                finally:
                    git_dir.chmod(0o700)
                    self.machine_config.unlink(missing_ok=True)
                self.assertEqual(
                    answers,
                    {
                        "refused owner": (1, "", failure),
                        "allowed owner": (1, "", failure),
                        "credential mode": (1, "quit=1\n", failure),
                    },
                )
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(self.calls(self.client_log), [])

    def test_without_a_refuse_owner_for_the_profile_no_owner_is_refused(self):
        # Two machine configs refuse no owner: none at all, which is decided before git runs, and one
        # that refuses an owner for another profile only, for which git exits 1 with nothing on stdout.
        # What git writes on stderr then says nothing about the file: GIT_TRACE traces every call
        # there, and a git wrapper on PATH may write there too. A repository the caller stands in is
        # not the machine, so a refuse-owner in its config refuses nothing.
        key = "gh-app.agent.refuse-owner"
        self.cache_token("trajectory-labs-pbc", "ghs_cached_trajectory")
        self.cache_token("allowed-owner", "ghs_cached_allowed")
        real_git = shutil.which("git", path=self.env["PATH"])
        assert real_git is not None
        noisy_bin = self.root / "noisy-git-bin"
        noisy_bin.mkdir()
        (noisy_bin / "git").write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' 'noisy-git: a wrapper line on stderr' >&2\n"
            f'exec "{real_git}" "$@"\n'
        )
        (noisy_bin / "git").chmod(0o700)
        repository = self.root / "repository"
        subprocess.run([real_git, "init", "--quiet", str(repository)], env=self.env, capture_output=True, check=True)
        subprocess.run(
            [real_git, "config", "--file", str(repository / ".git" / "config"), "--add", key, "trajectory-labs-pbc"],
            env=self.env,
            capture_output=True,
            check=True,
        )
        # A plain `git config` in the repository reads the refusal: the repository is valid.
        in_repository = subprocess.run(
            [real_git, "config", "--get-all", key], env=self.env, cwd=repository, capture_output=True, text=True
        )
        self.assertEqual((in_repository.returncode, in_repository.stdout), (0, "trajectory-labs-pbc\n"))

        cases = {
            "plain environment": (self.env, self.root, False),
            "GIT_TRACE=1": ({**self.env, "GIT_TRACE": "1"}, self.root, True),
            "a git on PATH that writes on stderr": (
                {**self.env, "PATH": f"{noisy_bin}{os.pathsep}{self.env['PATH']}"}, self.root, True
            ),
            "run in a repository whose config refuses the owner": (self.env, repository, False),
        }
        for config, contents in {
            "no ~/.config/git/config": None,
            "a ~/.config/git/config that refuses the owner for another profile only": (
                '[gh-app "review"]\n\trefuse-owner = trajectory-labs-pbc\n'
            ),
        }.items():
            if contents is None:
                self.assertFalse(os.path.lexists(self.machine_config))
            else:
                self.machine_config.write_text(contents)
            for name, (env, cwd, git_writes_stderr) in cases.items():
                with self.subTest(config=config, case=name):
                    # The lookup the shim makes, by the git the shim finds: it writes on stderr or not.
                    lookup = subprocess.run(
                        ["git", "config", "--file", str(self.machine_config), "--get-all", key],
                        env=env,
                        cwd=cwd,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(
                        (lookup.returncode, lookup.stdout, bool(lookup.stderr)),
                        (1, "", git_writes_stderr),
                        lookup.stderr,
                    )
                    self.assertEqual(
                        self.run_shim(env, "--owner", "trajectory-labs-pbc", cwd=cwd),
                        (0, "ghs_cached_trajectory\n", ""),
                    )
                    self.assertEqual(
                        self.run_shim(env, "--owner", "allowed-owner", cwd=cwd), (0, "ghs_cached_allowed\n", "")
                    )
        self.assertEqual(self.calls(self.secrets_log), [])
        self.assertEqual(self.calls(self.client_log), [])


def machine_mise():
    """The mise this machine runs, as a test finds it: on PATH, else bin/mise of this checkout,
    where installers/mise.sh puts it. A case that needs it is skipped where there is none."""
    found = shutil.which("mise")
    if not found:
        own = Path(__file__).resolve().parents[2] / "bin" / "mise"
        found = str(own) if os.access(own, os.X_OK) else None
    if not found:
        raise unittest.SkipTest("no mise on PATH or at bin/mise, so what mise reads here cannot be measured")
    return found


class ConfigAboveThisCheckout(unittest.TestCase):
    """mise reads the config file of every directory from the one it runs in up to the filesystem
    root, and the client and secrets run in this checkout (OWN_CHECKOUT): the directories above it
    belong to the image or the machine, and this shim chose them no more than it chose the caller's
    checkout. A pod of Sami's image before theorem-labs/sami 267ca9f2 keeps the dotfiles at
    /opt/sami/dotfiles and the image's own mise config at /opt/mise/config.toml, which mise there
    read as the project config mise/config.toml of /opt and refused as untrusted: the agent-secrets
    shim exited 1 and every mint by a caller with no MISE_GLOBAL_CONFIG_FILE (an eval cell, a unit)
    failed with "error parsing config file: /opt/mise/config.toml". A merge train's App merges
    stopped on it on 2026-12-29 at 12:34Z (dispatch://INFRA-9191), and the token cache hid it until
    a mint was due.

    Each case builds that layout around a copy of this shim and asks the machine's own mise what it
    reads there, with the environment client_command() returns. The control is the same run with
    MISE_CEILING_PATHS taken out of that environment, which is this shim before the ceiling.
    """

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp_dir: tempfile.TemporaryDirectory[str]
        self.root: Path
        self.checkout: Path
        self.above: Path
        self.home: Path
        self.system: Path

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        # Resolved: mise reports the directory it runs in with every link resolved, and a TMPDIR
        # that is a link would make every path below read as another one.
        self.root = Path(self.temp_dir.name).resolve()
        self.checkout = self.root / "opt" / "sami" / "dotfiles"
        (self.checkout / "shims").mkdir(parents=True)
        shutil.copy2(MODULE_PATH, self.checkout / "shims" / "gh-app-token")
        (self.checkout / "mise.toml").write_text('[tools]\nbat = "0.26.1"  # this checkout\'s own pin\n')
        self.above = self.root / "opt" / "mise" / "config.toml"
        self.above.parent.mkdir(parents=True)
        # The image's own mise config, as a pod of Sami's image keeps it: settings, which mise reads
        # from a trusted config alone, in the directory mise finds as `mise/config.toml` of /opt.
        self.above.write_text('[settings]\nparanoid = true\ntrusted_config_paths = ["/nowhere"]\n')
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        # An empty system config dir in place of /etc/mise, so what this machine trusts by path, and
        # whether it is paranoid, decide nothing here: with the machine's own, a system
        # trusted_config_paths entry covering the fixture turns the first case's control from the
        # refusal it tests for into a pass.
        self.system = self.root / "system"
        self.system.mkdir()

    @contextmanager
    def caller(self, **extra: str) -> Iterator[ModuleType]:
        """The copy of this shim in the fixture checkout, loaded under a caller's environment: HOME
        and mise's directories in the fixture, PATH as the test has it, and nothing else but EXTRA,
        so no mise variable of the machine running the test reaches the environment under test."""
        environment = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "MISE_DATA_DIR": str(self.root / "mise-data"),
            "MISE_CACHE_DIR": str(self.root / "mise-cache"),
            "MISE_STATE_DIR": str(self.root / "mise-state"),
            "MISE_SYSTEM_CONFIG_DIR": str(self.system),
            **extra,
        }
        with patch.dict(os.environ, environment, clear=True):
            spec = importlib.util.spec_from_loader(
                "gh_app_token_copy", SourceFileLoader("gh_app_token_copy", str(self.checkout / "shims" / "gh-app-token"))
            )
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            yield module

    def mise_run(self, environment: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
        """The machine's mise, run in the fixture checkout with ENVIRONMENT, as the client is."""
        return subprocess.run(
            [machine_mise(), *arguments], capture_output=True, text=True, cwd=self.checkout, env=environment
        )

    @staticmethod
    def without_the_ceiling(environment: dict[str, str]) -> dict[str, str]:
        return {name: value for name, value in environment.items() if name != "MISE_CEILING_PATHS"}

    def test_a_config_above_this_checkout_refuses_no_mint(self):
        # The pod's own failure. The caller has no MISE_GLOBAL_CONFIG_FILE, so this checkout's
        # mise.toml is the global config (mise_environment), and the config above the checkout is a
        # project config that nothing trusts. Under paranoid, which a pod's image sets, mise refuses
        # it, and the agent-secrets shim run for the mint exits 1 without asking the broker.
        machine_mise()
        with self.caller(MISE_PARANOID="1") as module:
            _, environment = module.client_command()
        self.assertEqual(environment.get("MISE_GLOBAL_CONFIG_FILE"), str(self.checkout / "mise.toml"))
        result = self.mise_run(environment, "config", "ls")
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        self.assertNotIn(str(self.above), f"{result.stdout}{result.stderr}")
        control = self.mise_run(self.without_the_ceiling(environment), "config", "ls")
        self.assertEqual(control.returncode, 1, control.stdout)
        self.assertIn(f"Config files in {self.above} are not trusted", control.stderr)

    def test_the_config_of_this_checkout_is_read_and_nothing_above_it_is(self):
        # A caller that names its own global config, and CI=true, as omp's bash tool sets it: outside
        # paranoid mise then trusts every config file it reads, so `mise config ls` lists them all,
        # and what the ceiling takes out of the list is what it took out of the mint. This checkout's
        # own mise.toml stays, and the config of the directory above it goes, which is the ceiling
        # itself: a ceiling one directory higher would keep that one, and one on the checkout would
        # drop the checkout's own.
        machine_mise()
        global_config = self.root / "global" / "config.toml"
        global_config.parent.mkdir()
        global_config.write_text("[settings]\nparanoid = false\n")
        beside = self.checkout.parent / "mise.toml"
        beside.write_text('[tools]\nbat = "0.26.2"  # the directory above the checkout\n')
        with self.caller(CI="true", MISE_GLOBAL_CONFIG_FILE=str(global_config)) as module:
            _, environment = module.client_command()
        result = self.mise_run(environment, "config", "ls")
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        self.assertIn(str(self.checkout / "mise.toml"), result.stdout)
        self.assertNotIn(str(beside), f"{result.stdout}{result.stderr}")
        self.assertNotIn(str(self.above), f"{result.stdout}{result.stderr}")
        control = self.mise_run(self.without_the_ceiling(environment), "config", "ls")
        self.assertEqual(control.returncode, 0, f"{control.stdout}{control.stderr}")
        self.assertIn(str(beside), control.stdout)
        self.assertIn(str(self.above), control.stdout)


class RepositoryFallbackSecretIsStored(unittest.TestCase):
    def test_the_agent_profiles_fallback_secret_is_a_key_of_secrets_env(self):
        repo = Path(__file__).resolve().parents[2]
        name = subprocess.run(
            ["git", "config", "--file", str(repo / ".gitconfig"), "gh-app.agent.fallback-secret"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        keys = {
            line.split("=", 1)[0]
            for line in (repo / "secrets.env").read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.startswith("#")
        }
        self.assertIn(name, keys)


if __name__ == "__main__":
    unittest.main()
