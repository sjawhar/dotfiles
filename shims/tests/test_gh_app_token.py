#!/usr/bin/env python3
import fcntl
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
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "gh-app-token"
SPEC = importlib.util.spec_from_loader("gh_app_token", SourceFileLoader("gh_app_token", str(MODULE_PATH)))
assert SPEC and SPEC.loader
gh_app_token = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gh_app_token)

GIT_CONFIG = {
    "gh-app.machine.app-id": "3202636",
    "gh-app.machine.broker-secret": "GITHUB_APP_SJAWHAR",
    "gh-app.machine.fallback-secret": "FALLBACK_PAT_STUB",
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
PUBLIC_READ_RESPONSE = release(sjawhar=(111, "broker-token-sjawhar-public-read"))
PUBLIC_READ_REPO = "sjawhar/dotfiles"

SECRETS_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$SECRETS_STUB_LOG"
printf '%s\\n' "${GH_APP_TOKEN_CLIENT_PID:-}" > "$SECRETS_STUB_LOG.parent"
case "$2" in
  FALLBACK_PAT_STUB) printf '%s\\n' ghp_stub_upstream_token ;;
  *) printf '%s\\n' "secrets: secret '$2' not found" >&2; exit 1 ;;
esac
"""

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
if [ "$1" = FALLBACK_PAT_STUB ]; then
  printf '%s\\n' ghp_broker_upstream_token
  exit 0
fi
case "$1" in
  *_READ) [ -z "${CLIENT_STUB_READ_RESPONSE:-}" ] || { printf '%s' "$CLIENT_STUB_READ_RESPONSE"; exit 0; } ;;
esac
printf '%s' "$CLIENT_STUB_RESPONSE"
"""
LOOP_CLIENT_STUB = """#!/bin/sh
printf x >> "$LOOP_LOG.entries"
[ "$(wc -c < "$LOOP_LOG.entries")" -le 3 ] || exit 99
"$LOOP_PYTHON" "$LOOP_SHIM" agent --owner sjawhar > "$LOOP_LOG.stdout" 2> "$LOOP_LOG.stderr"
printf '%s\\n' "$?" > "$LOOP_LOG.status"
printf '%s' "$CLIENT_STUB_RESPONSE"
"""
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
DOTFILES = MODULE_PATH.resolve().parents[1]
BROKER_URL = "https://broker.example.com"


def overlay_checkout(root: Path, env_sh: str | None = f"AGENT_SECRETS_URL={BROKER_URL}\n") -> Path:
    """A DOTFILES_DIR for agent-secrets/broker-url.sh, which reads the broker URL from the private
    overlay through that checkout's scripts/overlay-env.sh: a link to this checkout's, and, unless
    env_sh is None, the overlay's env.sh."""
    checkout = root / "dotfiles"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    reader = checkout / "scripts" / "overlay-env.sh"
    if not reader.is_symlink():
        reader.symlink_to(DOTFILES / "scripts" / "overlay-env.sh")
    if env_sh is not None:
        env = checkout / ".secrets" / "dotfiles" / "env.sh"
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text(env_sh)
    return checkout


SHIPPED_GITCONFIG = DOTFILES / ".gitconfig"


def shipped_gh_app_config() -> dict[str, str]:
    """Every gh-app.* key the repository's own .gitconfig sets, the file each machine's ~/.gitconfig includes."""
    result = subprocess.run(
        ["git", "config", "--file", str(SHIPPED_GITCONFIG), "--get-regexp", r"^gh-app\."],
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split(" ", 1) for line in result.stdout.splitlines())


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
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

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
        self.shipped_config: dict[str, str]
        self.read_the_real_shipped_file: Callable[[], None]
        self.refuse_owner_values: dict[str, list[str]]
        self.cache_dir: Path
        self.stub_dir: Path
        self.secrets_log: Path
        self.client_log: Path
        self.secretsd_config: Path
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
        self.secretsd_config = Path(self.temp_dir.name) / "secretsd" / "config.toml"
        self.secretsd_config.parent.mkdir()
        self.secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n')
        self.github = GitHubStandIn()
        self.enterContext(patch.object(gh_app_token, "CACHE_DIR", self.cache_dir))
        self.enterContext(patch.object(gh_app_token, "GITHUB_API", self.github.url))
        self.enterContext(patch.object(gh_app_token, "git_config", side_effect=self.config_value))
        self.enterContext(patch.object(gh_app_token, "git_config_optional", side_effect=self.git_config.get))
        # A profile of the repository's own .gitconfig, and the agent profile whatever that file says, never answers with
        # a personal token (shipped_profile). GIT_CONFIG's profile is machine, a profile of a machine's own config, which
        # the shipped file does not define: it keeps the generic fallback. Here shipped_config_optional reads
        # shipped_config, empty unless a case calls use_the_shipped_config; a case about the real file calls
        # read_the_real_shipped_file, which ends this patch.
        self.shipped_config = {}
        shipped_config_patch = patch.object(
            gh_app_token, "shipped_config_optional", side_effect=self.shipped_config.get, create=True
        )
        _ = shipped_config_patch.start()
        self.addCleanup(shipped_config_patch.stop)
        self.read_the_real_shipped_file = shipped_config_patch.stop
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
                    "DOTFILES_DIR": str(overlay_checkout(Path(self.temp_dir.name))),
                    "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1",
                },
            )
        )
        # A get answers with an exported GH_TOKEN or GITHUB_TOKEN, GH_APP_OWNER names the owner of a request with no
        # path, and GH_APP_TOKEN_PUBLIC_READ asks for the public-read token, so a runner that exports one would change
        # the credential-mode cases here; a runner's own broker URL would stand in for the overlay's. patch.dict above
        # puts them back after the test.
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_APP_OWNER", gh_app_token.PUBLIC_READ_ENV, "AGENT_SECRETS_URL",
                     "DOTFILES_AGENT_SECRETS_URL"):
            os.environ.pop(name, None)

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
        self.refuse_owner_values["machine"] = list(owners)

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
        mise_data = Path(self.temp_dir.name) / "mise"
        (mise_data / "shims").mkdir(parents=True)
        (mise_data / "shims" / "secrets").write_text(SECRETS_STUB)
        (mise_data / "shims" / "secrets").chmod(0o700)
        with self.mise_layout(PATH="/usr/bin:/bin", MISE_DATA_DIR=str(mise_data)):
            self.assertEqual(
                gh_app_token.resolve_secret("FALLBACK_PAT_STUB"), "ghp_stub_upstream_token"
            )

    def test_the_broker_is_asked_through_mise_shims_when_the_caller_removed_them_from_path(self):
        mise_data = Path(self.temp_dir.name) / "mise"
        (mise_data / "shims").mkdir(parents=True)
        (mise_data / "shims" / "agent-secrets").write_text(CLIENT_STUB)
        (mise_data / "shims" / "agent-secrets").chmod(0o700)
        with self.mise_layout(PATH="/usr/bin:/bin", MISE_DATA_DIR=str(mise_data)):
            rc, stdout, _ = self.run_main(["machine", "--owner", "sjawhar"])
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
        client = self.installed("agent-secrets", CLIENT_STUB)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(
            PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_STUB_AGENT_SECRETS=str(client)
        ):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.path").read_text().strip(), str(client))
        self.assertEqual(self.mise_calls(), [f"{DOTFILES} 1 which agent-secrets"])

    def test_a_secret_resolves_through_mise_which_when_mise_s_data_dir_holds_no_shims(self):
        secrets = self.installed("secrets", SECRETS_STUB)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_STUB_SECRETS=str(secrets)):
            self.assertEqual(gh_app_token.resolve_secret("FALLBACK_PAT_STUB"), "ghp_stub_upstream_token")
        self.assertEqual(self.mise_calls(), [f"{DOTFILES} 1 which secrets"])

    def test_the_broker_is_asked_through_mise_s_shims_dir_where_mise_which_names_nothing(self):
        shims = Path(self.temp_dir.name) / "shims"
        shims.mkdir()
        (shims / "agent-secrets").write_text(CLIENT_STUB)
        (shims / "agent-secrets").chmod(0o700)
        mise = self.mise_stub()
        data = Path(self.temp_dir.name) / "mise-data"
        with self.mise_layout(PATH=f"{mise}{os.pathsep}/usr/bin:/bin", MISE_DATA_DIR=str(data), MISE_SHIMS_DIR=str(shims)):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.path").read_text().strip(), str(shims / "agent-secrets"))

    def test_the_caller_s_path_is_used_before_mise_is_asked(self):
        mise = self.mise_stub()
        other = self.installed("agent-secrets", CLIENT_STUB)
        with self.mise_layout(PATH=f"{mise}{os.pathsep}{os.environ['PATH']}", MISE_STUB_AGENT_SECRETS=str(other)):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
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
            "either here would start that mise again, without end"
        )

    def test_the_client_and_secrets_run_with_this_gh_app_token_named(self):
        self.assertEqual(gh_app_token.client_command()[1]["GH_APP_TOKEN_CLIENT_PID"], str(os.getpid()))
        self.assertEqual(gh_app_token.resolve_secret("FALLBACK_PAT_STUB"), "ghp_stub_upstream_token")
        self.assertEqual(Path(f"{self.secrets_log}.parent").read_text().strip(), str(os.getpid()))

    def test_a_gh_app_token_under_another_s_client_runs_neither_the_client_nor_secrets(self):
        with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(os.getpid())}):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
            with self.assertRaises(gh_app_token.AppTokenError) as secrets:
                gh_app_token.resolve_secret("FALLBACK_PAT_STUB")
        refusal = self.refusal_under_client(os.getpid())
        self.assertEqual((rc, stdout), (1, ""))
        self.assertIn(f"gh-app-token: {refusal}", stderr)
        self.assertEqual(str(secrets.exception), refusal)
        self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))
        self.assert_refusal_decision("machine", "sjawhar", refusal)

    def test_a_gh_app_token_under_another_s_client_still_answers_from_its_cache(self):
        self.cache_entry("sjawhar", "cached-token", 30)
        with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(os.getpid())}):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout, stderr), (0, "cached-token\n", ""))
        self.assertEqual(self.client_calls(), [])

    def test_a_variable_inherited_from_a_gh_app_token_not_above_this_one_does_not_refuse(self):
        other = subprocess.Popen(["sleep", "30"])
        try:
            self.assertEqual(
                (gh_app_token.runs_under(os.getpid()), gh_app_token.runs_under(os.getppid()), gh_app_token.runs_under(other.pid)),
                (True, True, False),
            )
            with patch.dict(os.environ, {"GH_APP_TOKEN_CLIENT_PID": str(other.pid)}):
                rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        finally:
            other.kill()
            other.wait()
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.parent").read_text().strip(), str(os.getpid()))

    def test_mise_s_credential_command_under_the_client_refuses_and_the_mint_goes_on(self):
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
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{loop}.entries").read_text(), "x")
        self.assertEqual(Path(f"{loop}.status").read_text().strip(), "1")
        refusal = self.refusal_under_client(os.getpid())
        self.assertIn(f"gh-app-token: {refusal}", Path(f"{loop}.stderr").read_text())
        log = home / ".cache" / "gh-app-token" / "decisions.log"
        deadline = time.monotonic() + 10
        while not (log.exists() and log.read_text().endswith("\n")) and time.monotonic() < deadline:
            time.sleep(0.05)
        decision = json.loads(log.read_text().splitlines()[0])
        self.assertEqual((decision["decision"], decision["detail"]), ("refused", refusal))

    def test_the_client_gets_the_overlays_url_when_the_caller_has_none(self):
        without = {name: value for name, value in os.environ.items() if not name.startswith(("AGENT_SECRETS_", "DOTFILES_AGENT_SECRETS"))}
        without["HOME"] = self.temp_dir.name
        with patch.dict(os.environ, without, clear=True):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), BROKER_URL)
        self.client_log.unlink()
        (self.cache_dir / gh_app_token.token_cache_file("machine", "sjawhar").name).unlink()
        with patch.dict(os.environ, {**without, "AGENT_SECRETS_URL": "https://broker.example.test"}, clear=True):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), "https://broker.example.test")

    def test_the_client_gets_its_own_checkouts_overlay_url_with_no_dotfiles_dir_and_no_dotfiles_in_home(self):
        """With no DOTFILES_DIR, broker-url.sh is given this file's own checkout (OWN_CHECKOUT), so
        it reads that checkout's overlay, not one under HOME."""
        own = overlay_checkout(Path(self.temp_dir.name) / "own")
        without = {name: value for name, value in os.environ.items()
                   if not name.startswith(("AGENT_SECRETS_", "DOTFILES_AGENT_SECRETS")) and name != "DOTFILES_DIR"}
        without["HOME"] = self.temp_dir.name
        self.assertFalse((Path(self.temp_dir.name) / ".dotfiles").exists())
        with patch.dict(os.environ, without, clear=True), patch.object(gh_app_token, "OWN_CHECKOUT", own):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(Path(f"{self.client_log}.url").read_text().strip(), BROKER_URL)

    def test_without_the_overlay_the_client_does_not_run_and_the_failure_says_why(self):
        """No URL from the caller, env.local or the overlay: broker-url.sh stops before the client
        runs, and the cause gh-app-token reports is its sentence naming the overlay."""
        bare = overlay_checkout(Path(self.temp_dir.name) / "bare", env_sh=None)
        without = {name: value for name, value in os.environ.items() if not name.startswith(("AGENT_SECRETS_", "DOTFILES_AGENT_SECRETS"))}
        without.update(HOME=self.temp_dir.name, DOTFILES_DIR=str(bare))
        with patch.dict(os.environ, without, clear=True):
            rc, stdout, stderr = self.run_main(["agent", "--owner", "sjawhar"])
        self.assertFalse(self.client_log.exists(), "the client ran with no broker URL")
        self.assertNotEqual(stdout, "broker-token-sjawhar\n")
        self.assertIn("AGENT_SECRETS_URL", stderr)
        self.assertIn(f"comes from the private overlay at {bare}/.secrets/dotfiles", stderr)

    def test_owner_precedence_uses_flag_then_path_then_env(self):
        request = {"path": "path-owner/repo.git"}
        with patch.dict(os.environ, {"GH_APP_OWNER": "environment-owner"}):
            self.assertEqual(gh_app_token.select_owner("flag-owner", request), "flag-owner")
            self.assertEqual(gh_app_token.select_owner(None, request), "path-owner")
            self.assertEqual(gh_app_token.select_owner(None, {}), "environment-owner")
            self.assertEqual(gh_app_token.select_owner(None, {"path": ""}), "environment-owner")
            # Without the environment, as main asks for git's request to a profile of the shipped .gitconfig.
            self.assertEqual(gh_app_token.select_owner("flag-owner", {}, environment=False), "flag-owner")
            self.assertEqual(gh_app_token.select_owner(None, request, environment=False), "path-owner")
            self.assertIsNone(gh_app_token.select_owner(None, {}, environment=False))
            self.assertIsNone(gh_app_token.select_owner(None, {"path": ""}, environment=False))
        self.assertEqual(gh_app_token.select_owner(None, request), "path-owner")
        self.assertIsNone(gh_app_token.select_owner(None, {}))

    def test_an_inherited_gh_app_owner_never_answers_a_request_for_another_owner(self):
        """git starts the helper itself, so a GH_APP_OWNER an agent's environment inherits reaches git's request too.
        On 2026-12-31 a review got the owner-wide token of sjawhar for a request for an owner the App does not cover,
        through git and through gh, with GH_APP_OWNER=sjawhar inherited. The request's path names the owner. A second
        review then turned credential.useHttpPath off with `git config --local`, so git's request named no path: with
        GH_APP_OWNER=sjawhar it got sjawhar's owner-wide token, and with none the helper declined and git took the next
        helper's password. git's request to the agent profile takes its owner from --owner or the path alone: with
        neither it gets quit=1 naming the cause, and nothing is minted or read."""
        self.use_the_shipped_config()
        with self.as_agent(), patch.dict(os.environ, {"GH_APP_OWNER": "sjawhar"}):
            rc, stdout, stderr = self.run_main(["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("no App installation for owner METR", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("metr"))
        self.assertEqual(self.secrets_calls(), [])
        for inherited in ({"GH_APP_OWNER": "sjawhar"}, {}):
            with self.subTest(inherited=inherited), self.as_agent(), patch.dict(os.environ, inherited):
                self.client_log.unlink(missing_ok=True)
                rc, stdout, stderr = self.run_main(["agent", "get"], stdin="protocol=https\nhost=github.com\n\n")
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                self.assertIn("git's request names no path, so no owner: credential.useHttpPath is off", stderr)
                self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))
        # The controls: --owner names the owner of such a request; a caller's own token answers it, before any owner
        # is chosen; and GH_APP_OWNER still names the owner in direct usage and in git's request to another profile.
        answer = "protocol=https\nhost=github.com\nusername=x-access-token\npassword={}\n"
        self.git_config.update(GIT_CONFIG)
        with self.as_agent(), patch.dict(os.environ, {"GH_APP_OWNER": "sjawhar"}):
            flagged = self.run_main(["agent", "get", "--owner", "sjawhar"], stdin="protocol=https\nhost=github.com\n\n")
            direct = self.run_main(["agent"])
            with patch.dict(os.environ, {"GH_TOKEN": "ghs_exported_by_the_caller"}):
                exported = self.run_main(["agent", "get"], stdin="protocol=https\nhost=github.com\n\n")
            other = self.run_main(["machine", "get"], stdin="protocol=https\nhost=github.com\n\n")
        self.assertEqual(flagged[:2], (0, answer.format("broker-token-sjawhar")), flagged[2])
        self.assertEqual(direct[:2], (0, "broker-token-sjawhar\n"), direct[2])
        self.assertEqual(exported[:2], (0, answer.format("ghs_exported_by_the_caller")), exported[2])
        self.assertEqual(other[:2], (0, answer.format("broker-token-sjawhar")), other[2])

    def test_every_form_of_github_com_is_answered_and_no_other_host(self):
        """git and gh may write github.com in any case, with a trailing dot, an empty port or port 443 with leading
        zeros, and git's own credential.https://github.com/ matches all of them. On 2026-12-31 a review got another
        helper's password after this one for host github.com:443 and github.com., which this one declined, and a
        second review for github.com:0443, github.com: and github.com.:00443. Any other host is declined: the next
        helper, if any, answers it."""
        del self.git_config["gh-app.machine.fallback-secret"]
        for host in ("github.com", "github.com:443", "github.com.", "GITHUB.COM.", "GitHub.com.:443", "github.com:0443",
                     "github.com:", "github.com.:00443", "GitHub.COM.:"):
            with self.subTest(host=host):
                rc, stdout, stderr = self.run_main(["machine", "get"], stdin=f"host={host}\npath=sjawhar/dotfiles.git\n\n")
                self.assertEqual(rc, 0, stderr)
                self.assertIn("password=broker-token-sjawhar", stdout.splitlines())
                rc, stdout, stderr = self.run_main(["machine", "get"], stdin=f"host={host}\npath=METR/hawk.git\n\n")
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.client_log.unlink()
        for host in ("github.com:8443", "gist.github.com", "github.com..", "github.com.example.net", "api.github.com",
                     "github.com:443x", "", "github.com:0", "github.com:000", "github.com:4430", "github.com:+443",
                     "github.com:-443", "github.com::443"):
            with self.subTest(host=host):
                rc, stdout, stderr = self.run_main(["machine", "get"], stdin=f"host={host}\npath=METR/hawk.git\n\n")
                self.assertEqual((rc, stdout, stderr), (0, "", ""))
        self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))

    def test_a_unicode_lookalike_of_github_com_gets_no_answer(self):
        """Python's Unicode case folding matches gıthub.com (dotless i, U+0131) and gİthub.com (dotted capital I,
        U+0130) to github.com. On 2026-12-31 a review got the caller's token from this helper for both, and with the
        helper configured for every host, real git got the App's token for the first. Only ASCII letters match in any
        case: no form of either gets an answer, with a token exported or not, and nothing is minted or read. A second
        review sent github.com followed by U+00A0 or U+3000, which git passes on unchanged: the request's str.strip()
        took that suffix off before the ASCII check, and git got the caller's token or the App's. The helper now takes
        only the line ending off, so such a host gets no answer either."""
        for host in ("g\u0131thub.com", "g\u0130thub.com", "G\u0130THUB.COM.", "g\u0131thub.com:443", "g\u0130thub.com.:",
                     "github.com\u00a0", "github.com\u3000", "GITHUB.COM.\u2003", "\u00a0github.com"):
            for exported in ({}, {"GH_TOKEN": "ghs_exported_by_the_caller"}):
                with self.subTest(host=host, exported=exported), patch.dict(os.environ, exported):
                    rc, stdout, stderr = self.run_main(
                        ["machine", "get"], stdin=f"protocol=https\nhost={host}\npath=sjawhar/dotfiles.git\n\n"
                    )
                    self.assertEqual((rc, stdout, stderr), (0, "", ""))
        self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))

    def test_broker_response_returns_requested_token_caches_every_owner_and_never_logs_it(self):
        rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertNotIn("broker-token", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(gh_app_token.get_cached_token("machine", "trajectory-labs-pbc"), "broker-token-trajectory")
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
                ["machine", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
            )

        self.assertEqual(rc, 0)
        self.assertIn("password=broker-token-trajectory", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_cached_owner_does_not_call_broker_again(self):
        rc, _, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout, stderr), (0, "broker-token-sjawhar\n", ""))
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_an_agents_push_to_an_uncovered_owner_gets_the_fallback(self):
        with self.as_agent():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )

        self.assertEqual(rc, 0)
        self.assertIn("username=x-access-token", stdout)
        self.assertIn("password=ghp_stub_upstream_token", stdout)
        self.assertNotIn("quit=1", stdout)
        self.assertIn("METR", stderr)
        self.assertIn("FALLBACK_PAT_STUB", stderr)
        self.assertIn("personal", stderr)
        self.assertEqual(self.secrets_calls(), ["get FALLBACK_PAT_STUB --value"])
        self.assertEqual(self.client_calls(), self.broker_command("metr"))
        self.assertEqual(
            gh_app_token.get_cached_token("machine", "trajectory-labs-pbc"),
            "broker-token-trajectory",
        )
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {"sjawhar": 111, "trajectory-labs-pbc": 222},
        )
        self.assertFalse(gh_app_token.token_cache_file("machine", "metr").exists())

    def test_with_no_secretsd_config_the_fallback_comes_from_the_broker(self):
        self.secretsd_config.unlink()
        with self.as_agent():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
            )

        self.assertEqual(rc, 0, stderr)
        self.assertIn("password=ghp_broker_upstream_token", stdout)
        self.assertIn("FALLBACK_PAT_STUB", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(
            self.client_calls(),
            self.broker_command("can1357") + self.broker_command("can1357", secret="FALLBACK_PAT_STUB"),
        )
        self.assertFalse(gh_app_token.token_cache_file("machine", "can1357").exists())

    def test_with_no_secretsd_config_a_broker_refusal_of_the_fallback_quits_naming_it(self):
        self.secretsd_config.unlink()
        self.git_config["gh-app.machine.fallback-secret"] = "GH_MISSING_TOKEN"
        cause = "agent-secrets: no agent secret has this name (UNKNOWN_SECRET)"
        stub = self.stub_dir / "agent-secrets"
        stub.write_text(
            stub.read_text().replace(
                'if [ "$1" = FALLBACK_PAT_STUB ]; then',
                f'if [ "$1" = GH_MISSING_TOKEN ]; then\n  printf \'%s\\n\' \'{cause}\' >&2\n  exit 1\nfi\nif false; then',
                1,
            )
        )

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("GH_MISSING_TOKEN", stderr)
        self.assertIn("UNKNOWN_SECRET", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_a_relative_secretsd_config_is_looked_for_where_secrets_runs(self):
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
                    ["machine", "get"], stdin="host=github.com\npath=can1357/oh-my-pi.git\n\n"
                )
        finally:
            os.chdir(previous)
        self.assertEqual(rc, 0, stderr)
        self.assertIn("password=ghp_stub_upstream_token", stdout)
        self.assertEqual(self.secrets_calls(), ["get FALLBACK_PAT_STUB --value"])
        self.assertEqual(self.client_calls(), self.broker_command("can1357"))

    def test_an_agents_write_to_a_covered_owner_is_untouched(self):
        with self.as_agent():
            rc, stdout, _ = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual(rc, 0)
        self.assertIn("broker-token-sjawhar", stdout)

    def test_covered_owner_missing_from_later_broker_release_refuses_without_fallback(self):
        rc, _, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        gh_app_token.token_cache_file("machine", "trajectory-labs-pbc").unlink()
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("trajectory-labs-pbc", stderr)
        self.assertIn("refusing", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(
            self.client_calls(),
            self.broker_command("sjawhar") + self.broker_command("trajectory-labs-pbc"),
        )

        rc, stdout, _ = self.run_main(["machine", "--owner", "trajectory-labs-pbc"])
        self.assertEqual((rc, stdout), (1, ""))
        self.assertEqual(self.secrets_calls(), [])

    def test_concurrent_cache_misses_never_drop_historical_coverage(self):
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

        def raced_write_cache_file(path, data, **options):
            if path == coverage_file and not read_started.broken:
                if first_owner in data:
                    if not second_write.wait(timeout=60):
                        raise RuntimeError("second coverage write did not run")
                else:
                    original_write_cache_file(path, data, **options)
                    second_write.set()
                    return
            original_write_cache_file(path, data, **options)

        results, errors = {}, []

        def cache_miss(owner):
            try:
                results[owner] = gh_app_token.get_token("machine", owner, refused=frozenset())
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
        rc, _, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        gh_app_token.token_cache_file("machine", "trajectory-labs-pbc").unlink()
        gh_app_token.covered_owners_file("3202636").write_text("{")
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("covered-owner", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_broker_parse_failure_never_reads_or_logs_a_fallback_token(self):
        sentinel = "broker-token-malformed-output"
        self.set_broker_response(f'{{"installations": {{"sjawhar": "{sentinel}"')

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
        )

        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("invalid installations JSON", stderr)
        self.assertNotIn(sentinel, stdout)
        self.assertNotIn(sentinel, stderr)
        self.assertNotIn(sentinel, (self.cache_dir / "decisions.log").read_text())
        self.assertEqual(self.secrets_calls(), [])

    def test_owner_matching_is_case_insensitive_before_the_broker_request(self):
        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=SJAWHAR/dotfiles.git\n\n"
        )

        self.assertEqual(rc, 0)
        self.assertIn("password=broker-token-sjawhar", stdout)
        self.assertNotIn("personal", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(self.secrets_calls(), [])

    def assert_refusal_stops_every_token_path(self, credential_mode):
        owner = "trajectory-labs-pbc"
        self.refuse_owner(owner)
        self.git_config["gh-app.machine.key-secret"] = "GITHUB_APP_PRIVATE_KEY"
        old_cache_dir = Path(self.temp_dir.name) / "old-cache"
        old_cache_dir.mkdir()
        old_cache_file = old_cache_dir / gh_app_token.token_cache_file("machine", owner).name
        old_cache_file.write_text(json.dumps({
            "token": "cached-token-that-must-not-be-served",
            "expires_at": "2099-01-01T00:00:00Z",
        }))
        detail = self.refusal_detail("machine", owner)
        argv = ["machine", "get"] if credential_mode else ["machine", "--owner", owner]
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
        self.assert_refusal_decision("machine", owner, detail)

    def test_refused_owner_stops_every_token_path_in_direct_mode(self):
        self.assert_refusal_stops_every_token_path(credential_mode=False)

    def test_refused_owner_stops_every_token_path_in_credential_mode(self):
        self.assert_refusal_stops_every_token_path(credential_mode=True)

    def test_same_owner_without_refusal_uses_cached_token_in_direct_and_credential_modes(self):
        owner = "trajectory-labs-pbc"
        gh_app_token.write_cache_file(
            gh_app_token.token_cache_file("machine", owner),
            {"token": "cached-token", "expires_at": "2099-01-01T00:00:00Z"},
        )

        direct = self.run_main(["machine", "--owner", owner])
        credential = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/repo.git\n\n"
        )

        self.assertEqual(direct, (0, "cached-token\n", ""))
        self.assertEqual(credential[0], 0)
        self.assertIn("password=cached-token", credential[1])
        self.assertEqual(credential[2], "")
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(self.client_calls(), [])

    def test_an_owner_wide_release_caches_no_token_for_a_refused_owner(self):
        self.refuse_owner("trajectory-labs-pbc")
        self.set_broker_response(BROKER_RESPONSE)

        rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(
            sorted(path.name for path in self.cache_dir.glob("token-*")),
            [gh_app_token.token_cache_file("machine", "sjawhar").name],
        )
        self.assertFalse(gh_app_token.token_cache_file("machine", "trajectory-labs-pbc").exists())
        self.assertEqual(
            gh_app_token.covered_owners("3202636"),
            {"sjawhar": 111, "trajectory-labs-pbc": 222},
        )

    def test_refuse_owner_matching_is_case_insensitive(self):
        self.refuse_owner("trajectory-labs-pbc")
        requested = "Trajectory-Labs-PBC"
        detail = self.refusal_detail("machine", requested)

        direct = self.run_main(["machine", "--owner", requested])
        credential = self.run_main(
            ["machine", "get"], stdin=f"host=github.com\npath={requested}/agent-c.git\n\n"
        )

        self.assertEqual(direct, (1, "", detail + "\n"))
        self.assertEqual(credential, (1, "quit=1\n", detail + "\n"))
        self.assertEqual(self.client_calls(), [])
        self.assertEqual(self.secrets_calls(), [])

    def test_gh_app_owner_refusal_stops_the_direct_owner_override(self):
        owner = "trajectory-labs-pbc"
        self.refuse_owner(owner)

        with patch.dict(os.environ, {"GH_APP_OWNER": owner}):
            rc, stdout, stderr = self.run_main(["machine"])

        self.assertEqual(
            (rc, stdout, stderr),
            (1, "", self.refusal_detail("machine", owner) + "\n"),
        )

    def test_broker_pending_or_denied_names_machine_login_and_the_brokers_cause(self):
        for exit_code, cause in (
            ("75", "agent-secrets: request 1 is waiting for approval"),
            ("77", "agent-secrets: request 2 was denied: requester-not-listed"),
        ):
            with self.subTest(exit_code=exit_code), patch.dict(
                os.environ, {"CLIENT_STUB_EXIT": exit_code, "CLIENT_STUB_STDERR": cause}
            ):
                rc, stdout, stderr = self.run_main(
                    ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
                )
            self.assertEqual((rc, stdout), (1, "quit=1\n"))
            self.assertIn("agent-secrets-login", stderr)
            self.assertIn(cause, stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_broker_unreachable_quits_naming_the_cause_and_never_reads_secretsd(self):
        cause = "agent-secrets: nothing answered at 127.0.0.1:9: the connection was refused"
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1", "CLIENT_STUB_STDERR": cause}):
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(cause, stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_the_clients_enrollment_wait_notices_are_never_the_cause(self):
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
                    ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
                )
                self.assertEqual((rc, stdout), (1, "quit=1\n"))
                self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_the_cause_is_the_clients_last_line_after_its_notices(self):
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
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_the_cause_is_the_clients_last_line_when_it_exits_2(self):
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
                ["machine", "get", "--read-only"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("a --repo/--read-only token has no fallback", stderr)
        self.assertIn(f"failed (exit 2): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_a_flag_parse_error_is_the_cause_before_its_usage_text(self):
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
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 2): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_the_release_line_is_the_cause_when_the_command_fails(self):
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
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/dotfiles.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn(f"failed (exit 1): {cause}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(gh_app_token.broker_failure_cause(output), cause)

    def test_an_empty_stderr_is_no_message(self):
        for stderr in ("", "\n  \n"):
            with self.subTest(stderr=stderr):
                self.assertEqual(gh_app_token.broker_failure_cause(stderr), "no message")

    def test_uninstalled_owner_without_fallback_secret_quits(self):
        del self.git_config["gh-app.machine.fallback-secret"]

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
        )

        self.assertEqual(rc, 1)
        self.assertEqual(stdout, "quit=1\n")
        self.assertIn(
            "no App installation for owner METR and no fallback-secret on profile machine", stderr
        )
        self.assertEqual(self.secrets_calls(), [])

    def use_the_shipped_config(self):
        """Answer every gh-app.* key from the repository's own .gitconfig instead of GIT_CONFIG, in git config and in
        the shipped file the helper reads apart from it (shipped_config_optional)."""
        shipped = shipped_gh_app_config()
        self.assertIn("gh-app.agent.app-id", shipped, "the shipped .gitconfig was not read")
        self.git_config.clear()
        self.git_config.update(shipped)
        self.shipped_config.update(shipped)

    def test_no_shipped_profile_names_a_fallback_secret(self):
        """Sami decided on 2026-12-30 that the personal-token fallback goes (dispatch://INFRA-6812, comment
        5c5e0f6e under ask 6fe4941d): a fallback-secret in the .gitconfig every machine includes makes an agent's
        request for an owner the App does not cover act as that token's person."""
        shipped = shipped_gh_app_config()
        self.assertIn("gh-app.agent.broker-secret", shipped, "the shipped .gitconfig was not read")
        self.assertEqual([key for key in shipped if key.endswith(".fallback-secret")], [])

    def test_the_shipped_agent_profile_refuses_a_push_to_an_uncovered_owner(self):
        """git's request for an owner the App does not cover, with no caller's token exported and no public read asked
        for, gets the refusal: no personal token is read from secretsd or asked of the broker, and no password is
        answered. The two exceptions, a caller's token and an inherited GH_APP_TOKEN_PUBLIC_READ=1, have their own
        cases."""
        self.use_the_shipped_config()
        with self.as_agent():
            rc, stdout, stderr = self.run_main(["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
            direct = self.run_main(["agent", "--owner", "METR"])

        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("no App installation for owner METR", stderr)
        self.assertEqual((direct[0], direct[1]), (1, ""), direct[2])
        self.assertIn("no App installation for owner METR", direct[2])
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(self.client_calls(), self.broker_command("metr") * 2)

    def test_the_shipped_agent_profile_answers_with_no_personal_token_whatever_git_config_says(self):
        """A profile of the repository's own .gitconfig reads no fallback-secret from any git config. On 2026-12-31 a
        review added gh-app.agent.fallback-secret with `git config --local`, and git's request for an owner the App
        does not cover got the personal token."""
        self.use_the_shipped_config()
        self.git_config["gh-app.agent.fallback-secret"] = "FALLBACK_PAT_STUB"
        with self.as_agent():
            rc, stdout, stderr = self.run_main(["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
            direct = self.run_main(["agent", "--owner", "METR"])
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("no App installation for owner METR, and profile agent answers with no personal token", stderr)
        self.assertEqual((direct[0], direct[1]), (1, ""), direct[2])
        self.assertIn("profile agent answers with no personal token", direct[2])
        self.assertEqual(self.secrets_calls(), [])
        self.assertNotIn("FALLBACK_PAT_STUB", "\n".join(self.client_calls()))
        # The control: the same fallback-secret answers with the personal token for a profile the file does not define.
        self.git_config.update(GIT_CONFIG)
        rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"), stderr)

    def test_the_shipped_agent_profile_takes_its_public_read_repo_from_the_shipped_file_alone(self):
        """On 2026-12-31 a review set gh-app.agent.public-read-repo empty in another git config, and a public read for
        an owner the App does not cover got the personal token; set to another repository, it moved the read token
        there. The shipped file's public-read-repo answers, whatever git config says."""
        self.use_the_shipped_config()
        repo = self.shipped_config["gh-app.agent.public-read-repo"]
        self.git_config["gh-app.agent.fallback-secret"] = "FALLBACK_PAT_STUB"
        os.environ["CLIENT_STUB_READ_RESPONSE"] = release(**{repo.split("/")[0]: (111, "broker-token-public-read")})
        for value in (None, "sjawhar/other-repo"):
            with self.subTest(value=value):
                shutil.rmtree(self.cache_dir, ignore_errors=True)
                self.client_log.unlink(missing_ok=True)
                if value is None:
                    self.git_config.pop("gh-app.agent.public-read-repo", None)
                else:
                    self.git_config["gh-app.agent.public-read-repo"] = value
                with self.as_agent(), self.asking_for_a_public_read():
                    rc, stdout, stderr = self.run_main(
                        ["agent", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
                    )
                self.assertEqual(rc, 0, stderr)
                self.assertIn("password=broker-token-public-read", stdout.splitlines())
                self.assertEqual(self.client_calls(), self.broker_command("colbymchenry") + self.public_read_mint(repo))
        # A shipped file that names no public-read-repo refuses the read, whatever repository git config names.
        del self.shipped_config["gh-app.agent.public-read-repo"]
        self.git_config["gh-app.agent.public-read-repo"] = "sjawhar/other-repo"
        shutil.rmtree(self.cache_dir, ignore_errors=True)
        self.client_log.unlink(missing_ok=True)
        with self.as_agent(), self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn(
            f"profile agent answers with no personal token, and {SHIPPED_GITCONFIG} names no "
            + "gh-app.agent.public-read-repo",
            stderr,
        )
        self.assertEqual(self.client_calls(), self.broker_command("colbymchenry"))
        self.assertEqual(self.secrets_calls(), [])

    def test_a_shipped_gitconfig_that_cannot_be_read_refuses_an_uncovered_owner(self):
        """Whether a profile other than agent may answer with a personal token is read from the repository's own
        .gitconfig, so a file that cannot be read refuses: none at the path, a directory, or one git cannot parse. git
        exits 1 for a path that is missing or a directory, as for a key that is not set, so the helper reads the file
        itself. The machine profile names a fallback secret here. An owner the App covers needs no such answer and
        still gets its token."""
        self.read_the_real_shipped_file()
        broken = Path(self.temp_dir.name) / "broken"
        broken.mkdir()
        (broken / "unparsable").write_text('[gh-app "machine\n\tapp-id = 1\n')
        for name, path in (("missing", broken / "missing"), ("a directory", broken), ("unparsable", broken / "unparsable")):
            with self.subTest(name), patch.object(gh_app_token, "SHIPPED_GITCONFIG", path, create=True):
                self.secrets_log.unlink(missing_ok=True)
                rc, stdout, stderr = self.run_main(["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                self.assertIn(f"failed to read gh-app.machine.app-id from {path}", stderr)
                self.assertEqual(self.secrets_calls(), [])
                rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
                self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        # The controls, on the real reader: a readable file that does not define the profile leaves it its fallback,
        # and the repository's own file defines the agent profile, which gets no fallback from the same git config.
        other = broken / "other"
        other.write_text('[gh-app "other"]\n\tapp-id = 1\n')
        with patch.object(gh_app_token, "SHIPPED_GITCONFIG", other, create=True):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"), stderr)
        self.git_config.update(shipped_gh_app_config())
        self.git_config["gh-app.agent.fallback-secret"] = "FALLBACK_PAT_STUB"
        rc, stdout, stderr = self.run_main(["agent", "--owner", "METR"])
        self.assertEqual((rc, stdout), (1, ""), stderr)
        self.assertIn("profile agent answers with no personal token", stderr)

    def test_the_agent_profile_answers_with_no_personal_token_whatever_the_shipped_file_holds(self):
        """The agent profile counts as a profile of the repository's own .gitconfig whatever that file says. On
        2026-12-31 a review put an empty .gitconfig beside a copy of the helper, then one that set the agent profile's
        app-id empty, and each time a fallback-secret of the machine's own git config answered git's request for an
        owner the App does not cover with the personal token. Each file refuses, with a public read asked for or not:
        no personal token is read from secretsd or asked of the broker, and the public-read-repo of another git config
        gets no token."""
        self.read_the_real_shipped_file()
        self.git_config.update({
            "gh-app.agent.app-id": "3202636",
            "gh-app.agent.broker-secret": "GITHUB_APP_SJAWHAR",
            "gh-app.agent.fallback-secret": "FALLBACK_PAT_STUB",
            "gh-app.agent.public-read-repo": "sjawhar/other-repo",
        })
        os.environ["CLIENT_STUB_READ_RESPONSE"] = PUBLIC_READ_RESPONSE
        files = Path(self.temp_dir.name) / "shipped"
        files.mkdir()
        for name, contents in (
            ("empty", ""),
            ("an empty agent app-id", '[gh-app "agent"]\n\tapp-id =\n\tbroker-secret = GITHUB_APP_SJAWHAR\n'),
        ):
            shipped = files / name.replace(" ", "-")
            shipped.write_text(contents)
            with patch.object(gh_app_token, "SHIPPED_GITCONFIG", shipped, create=True):
                self.assertIsNone(gh_app_token.shipped_config_optional("gh-app.agent.app-id"),
                                  f"the control: the {name} file sets an agent app-id")
                for asked in ({}, {gh_app_token.PUBLIC_READ_ENV: "1"}):
                    with self.subTest(name, asked=asked), self.as_agent(), patch.dict(os.environ, asked):
                        shutil.rmtree(self.cache_dir, ignore_errors=True)
                        self.client_log.unlink(missing_ok=True)
                        self.secrets_log.unlink(missing_ok=True)
                        rc, stdout, stderr = self.run_main(["agent", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
                        direct = self.run_main(["agent", "--owner", "METR"])
                        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                        self.assertIn("profile agent answers with no personal token", stderr)
                        self.assertEqual(direct[:2], (1, ""), direct[2])
                        self.assertIn("profile agent answers with no personal token", direct[2])
                        self.assertEqual(self.secrets_calls(), [])
                        self.assertEqual(self.client_calls(), self.broker_command("metr") * 2)
                # The control: the same fallback-secret answers a profile the file does not define.
                self.git_config.update(GIT_CONFIG)
                rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
                self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"), stderr)

    def test_no_other_git_config_reaches_the_shipped_file_s_answer(self):
        """git reads the shipped file's bytes alone: a GIT_CONFIG_* variable or a `git -c` value is never part of
        the answer, though a plain `git config` in the same environment returns it."""
        self.read_the_real_shipped_file()
        repo = shipped_gh_app_config()["gh-app.agent.public-read-repo"]
        injected = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "gh-app.agent.public-read-repo",
            "GIT_CONFIG_VALUE_0": "sjawhar/other-repo",
            "GIT_CONFIG_KEY_1": "gh-app.agent.fallback-secret",
            "GIT_CONFIG_VALUE_1": "FALLBACK_PAT_STUB",
            "GIT_CONFIG_PARAMETERS": "'gh-app.other.app-id'='1'",
        }
        with patch.dict(os.environ, injected):
            for key, injected_value in (
                ("gh-app.agent.public-read-repo", "sjawhar/other-repo"),
                ("gh-app.agent.fallback-secret", "FALLBACK_PAT_STUB"),
                ("gh-app.other.app-id", "1"),
            ):
                seen = subprocess.run(["git", "config", "--get", key], capture_output=True, text=True, cwd="/")
                self.assertEqual(seen.stdout.strip(), injected_value, f"the control: git did not see {key}")
            self.assertEqual(gh_app_token.shipped_config_optional("gh-app.agent.public-read-repo"), repo)
            self.assertIsNone(gh_app_token.shipped_config_optional("gh-app.agent.fallback-secret"))
            self.assertIsNone(gh_app_token.shipped_config_optional("gh-app.other.app-id"))

    def test_a_public_read_repo_owner_is_a_login_of_at_most_39_characters_hyphens_included(self):
        """GitHub's login: at most 39 characters, letters, digits and single hyphens between them. On 2026-12-31 a
        review got a 77-character owner (`a-` 38 times, then `a`) past a check that counted letter groups, not
        characters, and a 41-character one reached the broker."""
        cases = {
            "a-" * 19 + "a": True,
            "a" * 39: True,
            "a-" * 19 + "ab": False,
            "a-" * 20 + "a": False,
            "a-" * 38 + "a": False,
            "a" * 40: False,
        }
        for owner, valid in cases.items():
            with self.subTest(length=len(owner), owner=owner):
                self.git_config["gh-app.machine.public-read-repo"] = f"{owner}/c"
                if valid:
                    self.assertEqual(gh_app_token.public_read_repo("machine"), (owner, "c"))
                else:
                    with self.assertRaisesRegex(gh_app_token.AppTokenError, "not OWNER/REPO"):
                        gh_app_token.public_read_repo("machine")
        self.assertEqual(sorted(len(owner) for owner in cases), [39, 39, 40, 40, 41, 77])

    def use_public_read(self) -> None:
        """The machine profile set up as the shipped .gitconfig sets up the agent profile: a public-read-repo and no
        fallback secret, with the read profile's release (PUBLIC_READ_RESPONSE) in the broker stub."""
        del self.git_config["gh-app.machine.fallback-secret"]
        self.git_config["gh-app.machine.public-read-repo"] = PUBLIC_READ_REPO
        os.environ["CLIENT_STUB_READ_RESPONSE"] = PUBLIC_READ_RESPONSE

    def asking_for_a_public_read(self):
        """The caller's request for the public-read token, as shims/gh makes it for an agent's gh call."""
        return patch.dict(os.environ, {gh_app_token.PUBLIC_READ_ENV: "1"})

    def public_read_mint(self, repo: str = PUBLIC_READ_REPO) -> list[str]:
        """The broker call for the read profile's token narrowed to repo, a repository of the owner it names."""
        return self.broker_command(repo.split("/")[0], ("--target", repo), secret="GITHUB_APP_SJAWHAR_READ")

    def last_decision(self) -> dict[str, str]:
        decision: dict[str, str] = json.loads((self.cache_dir / "decisions.log").read_text().splitlines()[-1])
        return decision

    def test_a_public_read_call_for_an_uncovered_owner_gets_the_read_token_of_the_public_read_repo(self):
        """GitHub answers a read of a public repository with any valid token, so a call that reads public data of an
        owner the App does not cover stays authenticated (a call with no token gets 60 an hour per address) on a token
        that can do little else: the read profile's (contents:read, metadata:read), narrowed to public-read-repo, a
        public repository of an owner the App covers. On 2026-12-30 such a token read pull request 4020 of
        colbymchenry/codegraph, by REST and by GraphQL, on the 12500-an-hour limit of sjawhar's installation, and got
        404 for a private repository of sjawhar outside its one repository. No personal token is read."""
        self.use_public_read()
        with self.as_agent(), self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
            )

        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            stdout.splitlines(),
            ["protocol=https", "host=github.com", "username=x-access-token", "password=broker-token-sjawhar-public-read"],
        )
        self.assertIn("no App installation for owner colbymchenry", stderr)
        self.assertIn(f"read-only token of {PUBLIC_READ_REPO}", stderr)
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(self.client_calls(), self.broker_command("colbymchenry") + self.public_read_mint())
        self.assertEqual(
            {key: self.last_decision()[key] for key in ("owner", "decision", "detail")},
            {"owner": "colbymchenry", "decision": "public-read", "detail": f"repo={PUBLIC_READ_REPO} token=brok…"},
        )
        self.assertFalse(gh_app_token.token_cache_file("machine", "colbymchenry").exists())

    def test_a_failed_public_read_mint_says_so_and_never_says_it_answered(self):
        """The notice that a read-only token answers comes after the token is minted: a read profile's release that
        does not parse gets the refusal naming public-read-repo, and no line claiming an answer."""
        self.use_public_read()
        os.environ["CLIENT_STUB_READ_RESPONSE"] = "not a release"
        with self.as_agent(), self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
            )

        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn(f"the read-only token of {PUBLIC_READ_REPO} (gh-app.machine.public-read-repo):", stderr)
        self.assertNotIn("answered with the read-only token", stderr)
        self.assertEqual(self.last_decision()["decision"], "refused")

    def test_the_public_read_token_is_cached_and_serves_every_uncovered_owner(self):
        """The read token is a narrowed token like any other, cached under its own scope: a second uncovered owner
        asks the broker for the owner-wide release alone, which says the owner is not covered, and gets the same
        token. Direct usage prints it."""
        self.use_public_read()
        with self.asking_for_a_public_read():
            first = self.run_main(["machine", "--owner", "colbymchenry"])
            self.client_log.unlink()
            second = self.run_main(["machine", "--owner", "can1357"])

        self.assertEqual(first[:2], (0, "broker-token-sjawhar-public-read\n"), first[2])
        self.assertEqual(second[:2], (0, "broker-token-sjawhar-public-read\n"), second[2])
        self.assertEqual(self.client_calls(), self.broker_command("can1357"))

    def test_a_call_that_does_not_ask_for_a_public_read_is_refused(self):
        """git sets no GH_APP_TOKEN_PUBLIC_READ of its own, so a git that does not inherit the variable, or a caller's
        token, is refused for an owner the App does not cover, and the refusal says how a call that only reads gets a
        token. Only the value 1 asks for one. A git that inherits GH_APP_TOKEN_PUBLIC_READ=1 gets the read-only token
        (test_a_public_read_call_for_an_uncovered_owner_gets_the_read_token_of_the_public_read_repo), and one that
        inherits a caller's token gets that token
        (test_an_exported_token_answers_get_and_the_log_names_its_variable_not_its_value)."""
        self.use_public_read()
        for value in (None, "", "0", "yes"):
            with self.subTest(value=value):
                self.client_log.unlink(missing_ok=True)
                with patch.dict(os.environ, {} if value is None else {"GH_APP_TOKEN_PUBLIC_READ": value}):
                    rc, stdout, stderr = self.run_main(
                        ["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
                    )
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                self.assertIn("no App installation for owner METR and no fallback-secret on profile machine", stderr)
                self.assertIn("GH_APP_TOKEN_PUBLIC_READ=1", stderr)
                self.assertEqual(self.client_calls(), self.broker_command("metr"))
                self.assertEqual(self.last_decision()["decision"], "refused")
        self.assertEqual(self.secrets_calls(), [])

    def test_a_public_read_call_needs_a_public_read_repo_of_the_owner_repo_form(self):
        del self.git_config["gh-app.machine.fallback-secret"]
        long_owner = "a" * 40
        for repo, cause in (
            (None, "no fallback-secret or public-read-repo on profile machine"),
            ("sjawhar", "gh-app.machine.public-read-repo is 'sjawhar', not OWNER/REPO"),
            ("sjawhar/dotfiles/extra", "gh-app.machine.public-read-repo is 'sjawhar/dotfiles/extra', not OWNER/REPO"),
            ("sjawhar/..", "gh-app.machine.public-read-repo is 'sjawhar/..', not OWNER/REPO"),
            ("sjawhar/.", "gh-app.machine.public-read-repo is 'sjawhar/.', not OWNER/REPO"),
            ("a-/b", "gh-app.machine.public-read-repo is 'a-/b', not OWNER/REPO"),
            ("a--b/c", "gh-app.machine.public-read-repo is 'a--b/c', not OWNER/REPO"),
            (f"{long_owner}/c", f"gh-app.machine.public-read-repo is '{long_owner}/c', not OWNER/REPO"),
        ):
            with self.subTest(repo=repo):
                self.client_log.unlink(missing_ok=True)
                if repo is None:
                    self.git_config.pop("gh-app.machine.public-read-repo", None)
                else:
                    self.git_config["gh-app.machine.public-read-repo"] = repo
                with self.asking_for_a_public_read():
                    rc, stdout, stderr = self.run_main(
                        ["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
                    )
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                self.assertIn(cause, stderr)
                self.assertEqual(self.client_calls(), self.broker_command("metr"))
        self.assertEqual(self.secrets_calls(), [])

    def test_a_public_read_call_for_a_covered_owner_gets_that_owner_s_own_token(self):
        self.use_public_read()
        with self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_public_read_call_takes_no_token_of_an_owner_this_machine_refuses(self):
        """refuse-owner says this machine mints nothing for that owner, and the public-read token is one of its
        tokens."""
        self.use_public_read()
        self.refuse_owner("SJAWHAR")
        with self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("gh-app.machine.refuse-owner", stderr)
        self.assertIn(PUBLIC_READ_REPO, stderr)
        self.assertEqual(self.client_calls(), self.broker_command("colbymchenry"))
        self.assertEqual(self.secrets_calls(), [])

    def test_a_public_read_call_for_an_owner_dropped_from_the_release_is_refused(self):
        """An owner the App covered before and a release no longer holds is a contradiction, not an uncovered owner,
        whatever the caller accepts."""
        self.use_public_read()
        rc, _, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual(rc, 0)
        gh_app_token.token_cache_file("machine", "trajectory-labs-pbc").unlink()
        self.set_broker_response(BROKER_RESPONSE_WITHOUT_TRAJECTORY)
        self.client_log.unlink()
        with self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=trajectory-labs-pbc/agent-c.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("is now missing from the App's installations", stderr)
        self.assertEqual(self.client_calls(), self.broker_command("trajectory-labs-pbc"))

    def test_a_public_read_call_gets_the_read_token_before_a_profile_s_fallback_secret(self):
        """A machine's profile may still name a fallback secret; a call that accepts a public read gets the narrower
        token."""
        self.use_public_read()
        self.git_config["gh-app.machine.fallback-secret"] = "FALLBACK_PAT_STUB"
        with self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar-public-read\n"), stderr)
        self.assertEqual(self.secrets_calls(), [])

    def test_a_narrowed_request_for_an_uncovered_owner_gets_no_public_read_token(self):
        self.use_public_read()
        for narrowing in (["--read-only"], ["--repo", "hawk"]):
            with self.subTest(narrowing=narrowing), self.asking_for_a_public_read():
                rc, stdout, stderr = self.run_main(["machine", "--owner", "METR", *narrowing])
                self.assertEqual((rc, stdout), (1, ""), stderr)
                self.assertIn("a --repo/--read-only token has no fallback", stderr)

    def test_a_public_read_call_on_a_profile_with_no_public_read_repo_gets_its_fallback_secret(self):
        """public-read-repo is what answers a public read. A profile that names none answers such a call as it
        answers any other: with its fallback secret, where it names one."""
        with self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"), stderr)
        self.assertEqual(self.secrets_calls(), ["get FALLBACK_PAT_STUB --value"])
        self.assertEqual(self.last_decision()["decision"], "fallback-personal-token")

    def test_a_refused_public_read_never_reads_the_profile_s_fallback_secret(self):
        """A profile may name both. A public read that its public-read-repo cannot answer is refused: the fallback
        secret is never read for it."""
        def bad_repo() -> None:
            self.git_config["gh-app.machine.public-read-repo"] = "sjawhar/.."

        def refused_repo_owner() -> None:
            self.refuse_owner("sjawhar")

        def release_that_does_not_parse() -> None:
            os.environ["CLIENT_STUB_READ_RESPONSE"] = "not a release"

        for name, arrange, argv, cause in (
            ("public-read-repo not OWNER/REPO", bad_repo, [], "not OWNER/REPO"),
            ("its owner refused here", refused_repo_owner, [], "gh-app.machine.refuse-owner"),
            ("read release does not parse", release_that_does_not_parse, [], "the read-only token of sjawhar/dotfiles"),
            ("narrowed request", lambda: None, ["--read-only"], "a --repo/--read-only token has no fallback"),
        ):
            with self.subTest(name), patch.dict(os.environ, {}):
                self.secrets_log.unlink(missing_ok=True)
                self.client_log.unlink(missing_ok=True)
                self.refuse_owner_values.clear()
                self.git_config["gh-app.machine.fallback-secret"] = "FALLBACK_PAT_STUB"
                self.use_public_read()
                self.git_config["gh-app.machine.fallback-secret"] = "FALLBACK_PAT_STUB"
                arrange()
                with self.asking_for_a_public_read():
                    rc, stdout, stderr = self.run_main(["machine", "--owner", "METR", *argv])
                self.assertEqual((rc, stdout), (1, ""), stderr)
                self.assertIn(cause, stderr)
                self.assertEqual(self.secrets_calls(), [])
                self.assertNotIn("FALLBACK_PAT_STUB", "\n".join(self.client_calls()))

    def test_a_refusal_hints_at_the_public_read_only_for_a_valid_public_read_repo(self):
        """A caller that did not ask for a public read hears how to, where the profile's public-read-repo is
        OWNER/REPO; one that is not gets the refusal with no hint, never a traceback."""
        del self.git_config["gh-app.machine.fallback-secret"]
        self.git_config["gh-app.machine.public-read-repo"] = "bad"
        rc, stdout, stderr = self.run_main(["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
        self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
        self.assertIn("no App installation for owner METR and no fallback-secret on profile machine\n", stderr)
        self.assertNotIn(gh_app_token.PUBLIC_READ_ENV, stderr)

    def test_tokens_of_different_scopes_never_share_a_cache_entry(self):
        """Two scopes never share a cache name: repository shared_tools and the pair shared,tools read alike in a
        readable form of a scope that writes `,` as `_`, and the cache must still keep them apart."""
        single = gh_app_token.scope_key(gh_app_token.scope_of(["shared_tools"], True))
        pair = gh_app_token.scope_key(gh_app_token.scope_of(["shared", "tools"], True))
        self.assertNotEqual(
            gh_app_token.token_cache_file("machine", "sjawhar", single),
            gh_app_token.token_cache_file("machine", "sjawhar", pair),
        )

    def test_the_shipped_agent_profile_answers_a_public_read_call_with_its_public_read_repo_s_token(self):
        self.use_the_shipped_config()
        repo = self.git_config.get("gh-app.agent.public-read-repo")
        self.assertIsNotNone(repo, "the shipped agent profile names no public-read-repo")
        assert repo is not None
        os.environ["CLIENT_STUB_READ_RESPONSE"] = release(**{repo.split("/")[0]: (111, "broker-token-public-read")})
        with self.as_agent(), self.asking_for_a_public_read():
            rc, stdout, stderr = self.run_main(
                ["agent", "get"], stdin="host=github.com\npath=colbymchenry/codegraph.git\n\n"
            )
        self.assertEqual(rc, 0, stderr)
        self.assertIn("password=broker-token-public-read", stdout.splitlines())
        self.assertEqual(self.client_calls(), self.broker_command("colbymchenry") + self.public_read_mint(repo))
        self.assertEqual(self.secrets_calls(), [])

    def test_the_client_and_secrets_run_in_the_shims_own_checkout(self):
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
            rc, _, stderr = self.run_main(["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n")
        finally:
            os.chdir(previous)
        self.assertEqual(rc, 0, stderr)
        own = MODULE_PATH.resolve().parents[1]
        ran = sorted(set(log.read_text().splitlines()))
        self.assertEqual(ran, [f"agent-secrets {own}", f"secrets {own}"], stderr)

    def test_uninstalled_owner_with_unreadable_fallback_secret_quits(self):
        self.git_config["gh-app.machine.fallback-secret"] = "GH_MISSING_TOKEN"

        rc, stdout, stderr = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=METR/hawk.git\n\n"
        )

        self.assertEqual(rc, 1)
        self.assertEqual(stdout, "quit=1\n")
        self.assertIn("failed to fetch secret GH_MISSING_TOKEN", stderr)
        self.assertIn("secret 'GH_MISSING_TOKEN' not found", stderr)

    def test_uninstalled_owner_prints_fallback_secret_in_cli_mode(self):
        rc, stdout, _ = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (0, "ghp_stub_upstream_token\n"))

        del self.git_config["gh-app.machine.fallback-secret"]
        rc, stdout, stderr = self.run_main(["machine", "--owner", "METR"])
        self.assertEqual((rc, stdout), (1, ""))
        self.assertIn("no App installation for owner METR", stderr)

    def test_missing_owner_falls_through_in_credential_mode_only(self):
        rc, stdout, _ = self.run_main(["machine", "get"], stdin="host=github.com\n\n")
        self.assertEqual((rc, stdout), (0, ""))
        rc, _, stderr = self.run_main(["machine"])
        self.assertEqual(rc, 1)
        self.assertIn("target owner required", stderr)

    def test_real_error_emits_quit_to_stop_gits_helper_chain(self):
        with patch.object(
            gh_app_token, "get_token", side_effect=gh_app_token.AppTokenError("secret missing")
        ):
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
            )
        self.assertEqual(rc, 1)
        self.assertIn("quit=1", stdout)
        self.assertNotIn("password=", stdout)
        self.assertIn("secret missing", stderr)

    def test_credential_mode_emits_git_credential_response(self):
        rc, stdout, _ = self.run_main(
            ["machine", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
        )

        self.assertEqual(rc, 0)
        self.assertIn("username=x-access-token", stdout)
        self.assertIn("password=broker-token-sjawhar", stdout)

    def test_an_exported_token_answers_get_and_the_log_names_its_variable_not_its_value(self):
        """The caller's GH_TOKEN, else GITHUB_TOKEN (an empty one counts as unset), answers git with no broker or
        secretsd call, whatever the host's case and whatever the token holds; one line on stderr and the decision in
        decisions.log name the variable, and the log keeps four characters of the token, as for every decision."""
        request = "protocol=https\nhost=GitHub.COM\npath=sjawhar/repo.git\n\n"
        token = "ghs_exported=by_the_caller"
        cases = (
            ("GH_TOKEN", {"GH_TOKEN": token, "GITHUB_TOKEN": "ghs_other"}),
            ("GITHUB_TOKEN", {"GITHUB_TOKEN": token}),
            ("GITHUB_TOKEN", {"GH_TOKEN": "", "GITHUB_TOKEN": token}),
        )
        for name, exported in cases:
            with self.subTest(exported=exported), patch.dict(os.environ, exported):
                (self.cache_dir / "decisions.log").unlink(missing_ok=True)
                rc, stdout, stderr = self.run_main(["machine", "get"], stdin=request)
                self.assertEqual(rc, 0)
                self.assertEqual(
                    stdout.splitlines(),
                    ["protocol=https", "host=GitHub.COM", "username=x-access-token", f"password={token}"],
                )
                self.assertEqual(
                    stderr,
                    f"gh-app-token: github.com credential answered with the caller's {name}, not an App token of this "
                    "session\n",
                )
                log = (self.cache_dir / "decisions.log").read_text()
                self.assertNotIn("exported=by_the_caller", log)
                decision = json.loads(log)
                self.assertEqual(
                    (decision["owner"], decision["path"], decision["decision"], decision["detail"]),
                    ("sjawhar", "sjawhar/repo.git", f"caller-{name}", "token=ghs_…"),
                )
        self.assertEqual((self.client_calls(), self.secrets_calls()), ([], []))

    def test_direct_mode_mints_whatever_the_caller_exported(self):
        """Run directly, gh-app-token was asked for the App's token (shims/gh, knives and mise's credential_command put
        it in GH_TOKEN), so an exported token changes nothing there."""
        with patch.dict(os.environ, {"GH_TOKEN": "ghs_exported_by_the_caller", "GITHUB_TOKEN": "ghs_other"}):
            rc, stdout, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_narrowed_get_never_answers_with_the_callers_token(self):
        """--repo and --read-only ask for a narrowed App token, which a caller's token cannot be: the request goes to
        the broker as before, and with no installation it refuses rather than fall back to any other token."""
        with patch.dict(os.environ, {"GH_TOKEN": "ghs_exported_by_the_caller", "CLIENT_STUB_EXIT": "1"}):
            for narrowing in (["--read-only"], ["--repo", "hawk"]):
                with self.subTest(narrowing=narrowing):
                    self.client_log.unlink(missing_ok=True)
                    rc, stdout, stderr = self.run_main(
                        ["machine", "get", *narrowing], stdin="protocol=https\nhost=github.com\npath=METR/hawk.git\n\n"
                    )
                    self.assertEqual((rc, stdout), (1, "quit=1\n"))
                    self.assertIn("a --repo/--read-only token has no fallback", stderr)
                    self.assertNotIn("exported_by_the_caller", stdout + stderr)
                    calls = self.client_calls()
                    self.assertTrue(calls and calls[0].startswith("GITHUB_APP_SJAWHAR"), calls)
                    self.assertIn("--target", calls, "the broker was not asked for a narrowed token")

    def test_a_request_with_no_path_or_an_empty_protocol_is_answered_as_the_gh_shim_answers_it(self):
        """No owner is needed to answer with the caller's token, and an empty protocol is answered as https, which is
        what shims/gh prints for the same request (sjawhar/dotfiles#1015)."""
        with patch.dict(os.environ, {"GH_TOKEN": "ghs_exported_by_the_caller"}):
            for request in ("protocol=https\nhost=github.com\n\n", "protocol=\nhost=github.com\n\n"):
                with self.subTest(request=request):
                    rc, stdout, _ = self.run_main(["machine", "get"], stdin=request)
                    self.assertEqual(
                        (rc, stdout.splitlines()),
                        (0, ["protocol=https", "host=github.com", "username=x-access-token",
                             "password=ghs_exported_by_the_caller"]),
                    )
        self.assertEqual(json.loads((self.cache_dir / "decisions.log").read_text().splitlines()[-1])["owner"], "")

    def test_the_cache_move_runs_in_the_detached_writer_before_its_line(self):
        """A mint moves the old cache before it answers. An answer with the caller's token needs no cache, so the move
        is left to the decision's detached writer: git waits for this process and never for the copy. The writer
        moves the cache before it writes its own line, so the line's mkdir does not come first."""
        # The writer forks for real here, and a fork beside a live thread can deadlock the child: stop the GitHub
        # stand-in's server thread first (this case asks GitHub nothing; tearDown's close is then a no-op).
        self.github.close()
        deadline = time.monotonic() + 10
        while threading.active_count() > 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        old = Path(self.temp_dir.name) / "old"
        old.mkdir()
        (old / "covered-3202636.json").write_text('{"sjawhar": 111}')
        seeded_by = Path(self.temp_dir.name) / "seeded-by"
        real_seed = gh_app_token.seed_cache_dir

        def seed(new, previous):
            seeded_by.write_text(f"{os.getpid()} {int(new.exists())}")
            real_seed(new, previous)

        with patch.object(gh_app_token, "DETACH_DECISION_LOG", True), \
                patch.object(gh_app_token, "DEFAULT_CACHE_DIR", self.cache_dir), \
                patch.object(gh_app_token, "OLD_CACHE_DIR", old), \
                patch.object(gh_app_token, "seed_cache_dir", side_effect=seed), \
                patch.dict(os.environ, {"GH_TOKEN": "ghs_exported_by_the_caller"}):
            rc, stdout, _ = self.run_main(["machine", "get"], stdin="protocol=https\nhost=github.com\npath=a/b.git\n\n")
        self.assertEqual(rc, 0)
        self.assertIn("password=ghs_exported_by_the_caller", stdout)
        log = self.cache_dir / "decisions.log"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (log.exists() and log.read_text().endswith("\n")):
            time.sleep(0.05)
        writer, existed = seeded_by.read_text().split()
        self.assertNotEqual(int(writer), os.getpid(), "the cache moved in the process git waits for")
        self.assertEqual(existed, "0", "the cache dir was made before the move")
        self.assertEqual((self.cache_dir / "covered-3202636.json").read_text(), '{"sjawhar": 111}')
        self.assertTrue((old / gh_app_token.MOVED_NOTE).exists())
        self.assertEqual(json.loads(log.read_text())["decision"], "caller-GH_TOKEN")

    def test_a_cache_dir_made_before_the_move_still_gets_the_old_files(self):
        """Anything that writes the cache creates its directory: a refusal's decision line, or the writer of an answer
        that needed no cache. A move that stopped at an existing directory left the covered-owner files behind for
        good, and an owner the App covers read as uncovered. So the note, not the directory, says the move is done; a
        failed copy writes no note, so the next run tries again; and a file already in the new directory is newer
        than the old one and stays."""
        old = Path(self.temp_dir.name) / "old"
        new = Path(self.temp_dir.name) / "new"
        old.mkdir()
        (old / "covered-1.json").write_text('{"acme": 1}')
        (old / "token-agent--app-1--acme.json").write_text('{"token": "old"}')
        new.mkdir(mode=0o700)
        (new / "decisions.log").write_text("a refusal\n")
        (new / "token-agent--app-1--acme.json").write_text('{"token": "newer"}')
        with patch.object(gh_app_token.shutil, "copy2", side_effect=OSError("No space left on device")):
            gh_app_token.seed_cache_dir(new, old)
        self.assertFalse((old / gh_app_token.MOVED_NOTE).exists(), "a failed move wrote the note")
        self.assertEqual(sorted(p.name for p in new.iterdir()), ["decisions.log", "token-agent--app-1--acme.json"])
        gh_app_token.seed_cache_dir(new, old)
        self.assertEqual((new / "covered-1.json").read_text(), '{"acme": 1}')
        self.assertEqual((new / "token-agent--app-1--acme.json").read_text(), '{"token": "newer"}')
        self.assertEqual(
            sorted(p.name for p in new.iterdir()), ["covered-1.json", "decisions.log", "token-agent--app-1--acme.json"]
        )
        self.assertIn(str(new), (old / gh_app_token.MOVED_NOTE).read_text())

    def test_token_cache_is_partitioned_by_profile_and_owner(self):
        token_data = {
            "token": "cached-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("machine", "sjawhar"), token_data)
        self.assertEqual(gh_app_token.get_cached_token("machine", "sjawhar"), "cached-token")
        self.assertIsNone(gh_app_token.get_cached_token("machine", "trajectory-labs-pbc"))
        self.assertIsNone(gh_app_token.get_cached_token("other-profile", "sjawhar"))

    def test_a_profile_whose_app_id_changes_never_gets_the_old_apps_token(self):
        token_data = {
            "token": "old-app-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("machine", "sjawhar"), token_data)
        self.git_config["gh-app.machine.app-id"] = "9999999"
        rc, stdout, _ = self.run_main(["machine", "--owner", "sjawhar"])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"))
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_cached_token_is_reused_only_with_the_life_the_caller_asks_for(self):
        token_data = {
            "token": "cached-token",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=12)).isoformat(),
        }
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("machine", "sjawhar"), token_data)
        request = "host=github.com\npath=sjawhar/repo.git\n\n"

        _, default_answer, _ = self.run_main(["machine", "get"], stdin=request)
        with patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "1800"}):
            _, long_answer, _ = self.run_main(["machine", "get"], stdin=request)

        self.assertIn("password=cached-token", default_answer)
        self.assertIn("password=broker-token-sjawhar", long_answer)
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))
        self.assertEqual(gh_app_token.get_cached_token("machine", "sjawhar"), "broker-token-sjawhar")

    def test_a_fresh_broker_release_is_returned_when_the_request_exceeds_an_hour(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                gh_app_token.get_token("machine", "sjawhar", 10**9, refused=frozenset()),
                "broker-token-sjawhar",
            )
        self.assertEqual(self.client_calls(), self.broker_command("sjawhar"))

    def test_a_malformed_min_lifetime_refuses(self):
        with patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "an hour"}):
            rc, stdout, stderr = self.run_main(
                ["machine", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n"
            )
        self.assertEqual(rc, 1)
        self.assertIn("quit=1", stdout)
        self.assertIn("GH_APP_TOKEN_MIN_LIFETIME must be a whole number", stderr)

    def test_cache_directory_created_with_mode_0700(self):
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("machine", "sjawhar"), {})
        self.assertEqual(gh_app_token.CACHE_DIR.stat().st_mode & 0o777, 0o700)

    def test_a_narrowed_token_asks_for_its_profile_with_a_target(self):
        cases = {
            "a repository, read-only": (
                ["--owner", "sjawhar", "--repo", "sjawhar/some-repo", "--read-only"],
                ("--target", "sjawhar/some-repo"),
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
                rc, stdout, stderr = self.run_main(["machine", *flags])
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
        gh_app_token.write_cache_file(gh_app_token.token_cache_file("machine", "sjawhar"), owner_wide)
        self.set_broker_response(NARROWED_RESPONSE)
        narrowed = ["machine", "--owner", "sjawhar", "--repo", "some-repo", "--read-only"]

        scoped = self.run_main(narrowed)
        wide = self.run_main(["machine", "--owner", "sjawhar"])
        again = self.run_main(narrowed)

        self.assertEqual(scoped[:2], (0, "broker-token-sjawhar-narrowed\n"))
        self.assertEqual(wide[:2], (0, "owner-wide-token\n"))
        self.assertEqual(again[:2], (0, "broker-token-sjawhar-narrowed\n"))
        self.assertEqual(len([arg for arg in self.client_calls() if arg == "--reason"]), 1)
        self.assertEqual(gh_app_token.get_cached_token("machine", "sjawhar"), "owner-wide-token")

    def test_a_token_narrowed_to_long_repository_names_is_minted_and_cached(self):
        """A scope's cache name is a digest alone, so its length does not grow with the scope. On 2026-12-31 a review
        got `failed to write credential cache` (errno 36) for two repositories of 75 characters: the temporary file
        named for a readable form of the scope passed the 255 bytes a file name may have."""
        self.set_broker_response(NARROWED_RESPONSE)
        repos = ["a" * 100, "b" * 100]
        narrowed = ["machine", "--owner", "sjawhar", "--read-only", "--repo", repos[0], "--repo", repos[1]]
        first = self.run_main(narrowed)
        again = self.run_main(narrowed)
        self.assertEqual(first[:2], (0, "broker-token-sjawhar-narrowed\n"), first[2])
        self.assertEqual(again[:2], (0, "broker-token-sjawhar-narrowed\n"), again[2])
        self.assertEqual(len([arg for arg in self.client_calls() if arg == "--reason"]), 1)
        scope = gh_app_token.scope_key(gh_app_token.scope_of(repos, True))
        self.assertTrue(gh_app_token.token_cache_file("machine", "sjawhar", scope).exists())

    def test_a_narrowed_request_never_falls_back_to_the_personal_token(self):
        with patch.dict(os.environ, {"CLIENT_STUB_EXIT": "1"}):
            rc, stdout, stderr = self.run_main(
                ["machine", "get", "--read-only"], stdin="host=github.com\npath=METR/hawk.git\n\n"
            )
        self.assertEqual((rc, stdout), (1, "quit=1\n"))
        self.assertIn("a --repo/--read-only token has no fallback", stderr)

        self.set_broker_response(release())
        rc, stdout, stderr = self.run_main(["machine", "--owner", "METR", "--repo", "hawk"])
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
        cache_file = gh_app_token.token_cache_file("machine", owner, gh_app_token.scope_key(scope))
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
        cases = (
            ("narrowed", ["machine", "--owner", "sjawhar", "--repo", "oh-my-pi"], {"repositories": ["oh-my-pi"]},
             NARROWED_RESPONSE, "broker-token-sjawhar-narrowed"),
            ("owner-wide", ["machine", "--owner", "sjawhar"], None, BROKER_RESPONSE, "broker-token-sjawhar"),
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

                    self.assertEqual((rc, stdout), (0, fresh + "\n"), stderr)
                    self.assertEqual(self.github.requests, [("/rate_limit", "revoked-token")])
                    self.assertIn("GitHub answered 401 for the cached token", stderr)
                    self.assertNotIn("revoked-token", stderr)
                    self.assertEqual(self.broker_mints(), 1)
                    self.assertEqual(json.loads(cache_file.read_text())["token"], fresh)
                    self.assertEqual(self.run_main(argv), (0, fresh + "\n", ""))
                    self.assertEqual(len(self.github.requests), 1)
                    self.assertEqual(self.broker_mints(), 1)

    def test_a_cached_token_checked_inside_the_interval_is_served_without_asking_github(self):
        self.cache_entry("sjawhar", "revoked-token", 30)
        self.github.revoked.add("revoked-token")

        rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout, stderr), (0, "revoked-token\n", ""))
        self.assertEqual(self.github.requests, [])
        self.assertEqual(self.client_calls(), [])

    def test_a_live_cached_token_is_checked_once_an_interval_and_the_check_recorded(self):
        cache_file = self.cache_entry("sjawhar", "live-token", 61)

        before = datetime.now(timezone.utc)
        first = self.run_main(["machine", "--owner", "sjawhar"])
        second = self.run_main(["machine", "get"], stdin="host=github.com\npath=sjawhar/repo.git\n\n")
        after = datetime.now(timezone.utc)

        self.assertEqual(first, (0, "live-token\n", ""))
        self.assertEqual(second[0], 0)
        self.assertIn("password=live-token", second[1])
        self.assertEqual(self.github.requests, [("/rate_limit", "live-token")])
        self.assertEqual(self.client_calls(), [])
        self.assert_checked_between(cache_file, before, after)

    def test_any_answer_but_401_or_none_serves_the_cached_token_and_records_the_check(self):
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
                    first = self.run_main(["machine", "--owner", "sjawhar"])
                    second = self.run_main(["machine", "--owner", "sjawhar"])
                after = datetime.now(timezone.utc)
                self.assertEqual(first, (0, "cached-token\n", ""))
                self.assertEqual(second, (0, "cached-token\n", ""))
                self.assertEqual(len(self.github.requests), 0 if answer is None else 1)
                self.assertEqual(self.client_calls(), [])
                self.assert_checked_between(cache_file, before, after)

    def test_a_github_that_does_not_answer_holds_the_call_only_for_the_timeout(self):
        cache_file = self.cache_entry("sjawhar", "cached-token", 61)
        self.github.during = lambda: time.sleep(3)

        before = datetime.now(timezone.utc)
        with patch.object(gh_app_token, "LIVENESS_TIMEOUT", 0.5):
            answer = self.run_main(["machine", "--owner", "sjawhar"])
        after = datetime.now(timezone.utc)

        self.assertEqual(answer, (0, "cached-token\n", ""))
        self.assertLess((after - before).total_seconds(), 2.5)
        self.assertEqual(self.client_calls(), [])
        self.assert_checked_between(cache_file, before, after)

    def test_a_check_never_replaces_an_entry_another_call_wrote_while_it_was_out(self):
        cache_file = self.cache_entry("sjawhar", "cached-token", 61)
        fresh = {"token": "fresh-token", "expires_at": "2099-01-01T00:00:00Z", "checked_at": checked_now()}
        self.github.during = lambda: gh_app_token.write_cache_file(cache_file, fresh)

        answer = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual(answer, (0, "cached-token\n", ""))
        self.assertEqual(json.loads(cache_file.read_text()), fresh)

    def test_a_drop_waits_for_the_token_cache_lock_and_keeps_what_was_written_under_it(self):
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

    def token_cache_lock_held(self) -> bool:
        """Whether an open of tokens.lock holds the lock: another open of the file cannot take it."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with (self.cache_dir / "tokens.lock").open("a", encoding="utf-8") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(other, fcntl.LOCK_UN)
            return False

    def test_a_checks_record_is_not_flushed_to_disk(self):
        """The record is good for a minute. It is written under the lock every call's check shares, so the write adds
        no flush to the time that lock is held."""
        cache_file = self.cache_entry("sjawhar", "live-token", 61)
        syncs: list[bool] = []
        real_fsync = os.fsync

        def fsync(fd: int) -> None:
            syncs.append(self.token_cache_lock_held())
            real_fsync(fd)

        before = datetime.now(timezone.utc)
        with patch.object(gh_app_token.os, "fsync", side_effect=fsync):
            answer = self.run_main(["machine", "--owner", "sjawhar"])
        after = datetime.now(timezone.utc)

        self.assertEqual(answer, (0, "live-token\n", ""))
        self.assertEqual(self.github.requests, [("/rate_limit", "live-token")])
        self.assert_checked_between(cache_file, before, after)
        self.assertEqual(syncs, [])

    def test_a_mint_holds_the_token_cache_lock_only_to_put_its_entries_in_place(self):
        """A mint names each entry (a git run) before it takes the lock, and flushes to disk only the covered-owners
        record, which never shrinks, outside it. A token entry lost to a crash costs one mint."""
        syncs: list[bool] = []
        lookups: list[bool] = []
        real_fsync = os.fsync

        def fsync(fd: int) -> None:
            syncs.append(self.token_cache_lock_held())
            real_fsync(fd)

        def lookup(key: str) -> str | None:
            lookups.append(self.token_cache_lock_held())
            return self.git_config.get(key)

        with patch.object(gh_app_token.os, "fsync", side_effect=fsync), \
                patch.object(gh_app_token, "git_config_optional", side_effect=lookup):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.broker_mints(), 1)
        self.assertEqual(syncs, [False])
        self.assertTrue(lookups)
        self.assertEqual(set(lookups), {False})
        self.assertEqual(gh_app_token.get_cached_token("machine", "sjawhar"), "broker-token-sjawhar")
        self.assertEqual(gh_app_token.get_cached_token("machine", "trajectory-labs-pbc"), "broker-token-trajectory")

    def test_a_cached_token_whose_check_outlasts_the_life_asked_for_is_not_served(self):
        class Clock(datetime):
            offset = timedelta(0)

            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + cls.offset

        self.cache_entry("sjawhar", "cached-token", 61, left=timedelta(seconds=1811))
        self.github.during = lambda: setattr(Clock, "offset", timedelta(seconds=20))

        with patch.object(gh_app_token, "datetime", Clock), \
                patch.dict(os.environ, {gh_app_token.MIN_LIFETIME_ENV: "1800"}):
            rc, stdout, stderr = self.run_main(["machine", "--owner", "sjawhar"])

        self.assertEqual(self.github.requests, [("/rate_limit", "cached-token")])
        self.assertEqual((rc, stdout), (0, "broker-token-sjawhar\n"), stderr)
        self.assertEqual(self.broker_mints(), 1)

class BoxEnrollmentWait(unittest.TestCase):
    """A new agent box has no broker identity for its first ~100 s, so its first GitHub call
    waits for the enrollment instead of failing it. The wait is keyed on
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
                self.marker.unlink()

        stderr = self.wait(sleep)
        self.assertEqual(len(slept), 3)
        self.assertEqual(stderr.count("still being enrolled"), 1)

    def test_the_wait_is_bounded_even_while_the_marker_stays_fresh(self):
        self.marker.touch()
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            os.utime(self.marker, None)

        with patch.object(gh_app_token.time, "monotonic", lambda: clock[0]):
            self.wait(sleep)
        self.assertEqual(clock[0], gh_app_token.ENROLLMENT_WAIT_SECONDS)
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
        os.mkfifo(log)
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
            result = subprocess.run([sys.executable, str(MODULE_PATH), "agent", "get"],
                                    env={**env, "GH_TOKEN": "ghs_exported_by_the_caller"}, input=request,
                                    capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("password=ghs_exported_by_the_caller", result.stdout)
        finally:
            reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
            deadline = time.monotonic() + 30
            lines = b""
            while time.monotonic() < deadline and lines.count(b"\n") < 3:
                try:
                    lines += os.read(reader, 65536)
                except BlockingIOError:
                    pass
                time.sleep(0.05)
            os.close(reader)
        self.assertEqual(lines.count(b"\n"), 3, "the decision lines were not written once the log could be")
        self.assertIn(b'"decision": "caller-GH_TOKEN"', lines)
        self.assertNotIn(b"exported_by_the_caller", lines)

    def test_the_decision_log_writer_does_not_keep_a_lock_its_caller_passed_down(self):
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
        (self.home / ".gitconfig").write_text(
            '[gh-app "agent"]\n'
            "\tapp-id = 123\n"
            "\tbroker-secret = GITHUB_APP_SJAWHAR\n"
            "\tfallback-secret = FALLBACK_PAT_STUB\n"
        )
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
            "DOTFILES_DIR": str(overlay_checkout(self.root)),
        }

    def cache_token(self, owner, token):
        (self.cache / f"token-agent--app-123--{owner}.json").write_text(
            json.dumps({"token": token, "expires_at": "2099-01-01T00:00:00Z", "checked_at": checked_now()})
        )

    def run_shim(self, env, *argv, stdin="", cwd=None, profile="agent"):
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), profile, *argv],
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
        refusing = '[gh-app "agent"]\n\trefuse-owner = trajectory-labs-pbc\n'
        git_dir = self.machine_config.parent

        def unreadable_file():
            self.machine_config.write_text(refusing)
            self.machine_config.chmod(0)

        def unsearchable_directory():
            self.machine_config.write_text(refusing)
            git_dir.chmod(0)

        def dangling_link():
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

    def decisions_after(self, count: int) -> list[dict[str, str]]:
        """The records decisions.log holds past its first count lines, once there is one: the shim's process writes
        its record from a detached child after it exits (log_decision_after_answer), so the line can come later."""
        log = self.cache / "decisions.log"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            lines = log.read_text().splitlines() if log.exists() else []
            if len(lines) > count and log.read_text().endswith("\n"):
                return [json.loads(line) for line in lines[count:]]
            time.sleep(0.05)
        self.fail(f"waited 30 s for a decision past line {count} of {log}")

    def test_a_config_value_that_is_not_utf8_is_refused_and_recorded(self):
        """git config hands back the bytes the file holds. A value that is not UTF-8 gets the helper's refusal, quit=1
        and a decision, whether or not the caller asked for a public read: a refusal of a caller that did not reads
        public-read-repo for its hint. The profile is a machine's own: the agent profile takes its public-read-repo
        from the repository's .gitconfig alone. Each case checks the one record it appended, with its own cause: on
        2026-12-31 a review dropped the second case's record, and the test, which read the last record of the log,
        still passed."""
        (self.home / ".gitconfig").write_bytes(
            b'[gh-app "machine"]\n\tapp-id = 123\n\tbroker-secret = GITHUB_APP_SJAWHAR\n'
            b"\tpublic-read-repo = sjawhar/dot\xfffiles\n"
        )
        log = self.cache / "decisions.log"
        for asked, cause in (
            ({}, "no App installation for owner METR and no fallback-secret on profile machine"),
            ({"GH_APP_TOKEN_PUBLIC_READ": "1"}, "git config gh-app.machine.public-read-repo is not UTF-8"),
        ):
            with self.subTest(asked=asked):
                count = len(log.read_text().splitlines()) if log.exists() else 0
                rc, stdout, stderr = self.run_shim(
                    {**self.env, **asked}, "get", stdin="host=github.com\npath=METR/hawk.git\n\n", profile="machine"
                )
                self.assertEqual((rc, stdout), (1, "quit=1\n"), stderr)
                self.assertIn(cause, stderr)
                if not asked:
                    self.assertNotIn(gh_app_token.PUBLIC_READ_ENV, stderr)
                records = self.decisions_after(count)
                self.assertEqual(
                    [(record["profile"], record["owner"], record["decision"]) for record in records],
                    [("machine", "METR", "refused")],
                )
                self.assertIn(cause, records[0]["detail"])
        self.assertEqual(self.calls(self.secrets_log), [])


if __name__ == "__main__":
    unittest.main()
