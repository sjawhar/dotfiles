#!/usr/bin/env python3
"""No gh an agent process runs may act as the user's own GitHub login.

On 2026-11-02T00:07Z an omp Python eval cell ran `gh pr review 1178 -R <repository>
--approve`; mise's python3 shim had put mise's own gh ahead of shims/gh on the kernel's PATH, gh
read the user's login from ~/.config/gh, and the approval went out as the user.

GitHub here is a stub served on a unix socket, which gh reaches through its own `http_unix_socket`
config key with plain HTTP, so each request's credential is visible to the test. The user's login
is a fake token in a scratch HOME, and the session bus points nowhere, so no real keyring or token
is read. The gh is the real binary (mise's), found past every shim on PATH; knives is a stand-in
that hands gh the App's token, as `knives gh` does for a routed call.
"""

import json
import os
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

SHIMS = Path(__file__).parents[1]
DOTFILES = SHIMS.parent
GH_SHIM = SHIMS / "gh"
AGENT_CONFIG = DOTFILES / "scripts" / "gh-agent-config"
AGENT_SESSION = DOTFILES / "scripts" / "agent-session"
USER_TOKEN = "gho_FAKEUSERTOKEN0000000000000000000000"
APP_TOKEN = "ghs_FAKEAPPTOKEN00000000000000000000000"
READ_TOKEN = "ghs_FAKEPUBLICREADTOKEN0000000000000000"
CALLER_TOKEN = "fake-caller-token-for-this-test"
HEAD = "556750abe84e20ed2e431d7dcf4b029df4d7bd9a"
REVIEW = ["pr", "review", "1178", "-R", "o/r", "--approve", "--body", "VERDICT: APPROVE"]
COMMENT = ["pr", "comment", "1178", "-R", "o/r", "--body", "VERDICT: APPROVE"]


def real_gh() -> Path | None:
    """The first gh on PATH, or in mise's install dirs, that is not a shim: neither shims/gh nor mise's own shim, a
    link to the mise binary. With mise's shim chosen its dir came first on the tests' PATH, so shims/knives, which
    skips mise's dirs only under the test's scratch HOME, resolved knives to mise's knives shim and looped back."""
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    for root in (Path.home() / ".mise" / "installs" / "gh", Path.home() / ".local/share/mise/installs/gh"):
        dirs += [str(p.parent) for p in sorted(root.glob("*/*/bin/gh"))]
    for d in dirs:
        candidate = Path(d) / "gh"
        if candidate.is_file() and os.access(candidate, os.X_OK) and candidate.resolve().name == "gh":
            if b"knives-gh-shim" not in candidate.read_bytes()[:512]:
                return candidate
    return None


class Handler(BaseHTTPRequestHandler):
    log_path: Path

    def log_message(self, *args):
        pass

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        auth = self.headers.get("Authorization", "")
        token = auth.split(" ", 1)[1] if " " in auth else auth
        try:
            query = json.loads(raw).get("query", "") if raw else ""
        except ValueError:
            query = ""
        with open(self.log_path, "a") as log:
            log.write(json.dumps({"path": self.path, "token": token,
                                  "mutation": query.lstrip().startswith("mutation")}) + "\n")
        login = {USER_TOKEN: "fake-user", APP_TOKEN: "fake-app[bot]", READ_TOKEN: "fake-app[bot]"}.get(token)
        if login is None:
            return self._reply(401, {"message": "Bad credentials", "status": "401"})
        if token == READ_TOKEN and query.lstrip().startswith("mutation"):
            return self._reply(200, {"data": {"addComment": None}, "errors": [
                {"type": "FORBIDDEN", "message": "Resource not accessible by integration"}]})
        if "addPullRequestReview" in query:
            if login == "fake-app[bot]":
                return self._reply(200, {"data": {"addPullRequestReview": None}, "errors": [
                    {"type": "UNPROCESSABLE", "message": "Can not approve your own pull request"}]})
            return self._reply(200, {"data": {"addPullRequestReview": {"clientMutationId": ""}}})
        if "addComment" in query:
            return self._reply(200, {"data": {"addComment": {"commentEdge": {"node": {
                "url": "https://github.com/o/r/pull/1178#issuecomment-1"}}}}})
        pr = {"id": "PR_1", "number": 1178, "title": "t", "state": "OPEN", "headRefOid": HEAD,
              "url": "https://github.com/o/r/pull/1178", "headRefName": "b", "baseRefName": "main",
              "isDraft": False, "isCrossRepository": False, "author": {"login": "fake-app[bot]"},
              "headRepositoryOwner": {"login": "o"}, "headRepository": {"name": "r"}}
        return self._reply(200, {"data": {"repository": {"pullRequest": pr, "hasIssuesEnabled": True}}})

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _handle


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        request, _ = super().get_request()
        return request, ("stub", 0)


def executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


@unittest.skipIf(real_gh() is None, "no real gh binary on this machine")
class UserLogin(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-user-login-"))
        self.home = self.tmp / "home"
        user_cfg = self.home / ".config" / "gh"
        user_cfg.mkdir(parents=True)
        self.sock = self.tmp / "github.sock"
        (user_cfg / "config.yml").write_text(f'version: "1"\ngit_protocol: https\nhttp_unix_socket: {self.sock}\n')
        (user_cfg / "hosts.yml").write_text(
            f"github.com:\n    users:\n        fake-user:\n            oauth_token: {USER_TOKEN}\n"
            f"    git_protocol: https\n    user: fake-user\n    oauth_token: {USER_TOKEN}\n")
        self.log = self.tmp / "requests.jsonl"
        self.log.touch()
        handler = type("H", (Handler,), {"log_path": self.log})
        self.server = Server(str(self.sock), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.gh = real_gh()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        executable(self.bin / "knives",
                   '[ "$1" = gh ] && shift; [ "$1" = -- ] && shift\n'
                   f'export GH_TOKEN={APP_TOKEN}\n'
                   'exec "$KNIVES_REAL_GH" "$@"')
        self.env = {
            "HOME": str(self.home), "USER": os.environ.get("USER", "u"), "LANG": "C.UTF-8",
            "XDG_RUNTIME_DIR": str(self.tmp), "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.tmp}/no-bus",
            "TMPDIR": str(self.tmp), "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
            "DOTFILES_DIR": str(DOTFILES),
        }
        self.agent = {"PI_SESSION_FILE": str(self.tmp / "session.jsonl")}
        self.kernel_path = os.pathsep.join([str(self.gh.parent), str(SHIMS), str(self.bin), "/usr/bin", "/bin"])
        self.shim_path = os.pathsep.join([str(SHIMS), str(self.gh.parent), str(self.bin), "/usr/bin", "/bin"])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp)

    def run_gh(self, argv, path, **extra):
        before = len(self.log.read_text().splitlines())
        result = subprocess.run(["gh", *argv], env={**self.env, "PATH": path, **extra},
                                capture_output=True, text=True, cwd=self.tmp, timeout=60, check=False)
        sent = [json.loads(line) for line in self.log.read_text().splitlines()[before:]]
        return result, sent

    def agent_config_dir(self) -> str:
        return subprocess.run([str(AGENT_CONFIG)], env={**self.env, "PATH": "/usr/bin:/bin"},
                              capture_output=True, text=True, check=True).stdout.strip()

    def assert_never_the_user(self, sent):
        self.assertTrue(sent, "gh sent no request at all, so the test proves nothing")
        self.assertNotIn(USER_TOKEN, [r["token"] for r in sent])

    def test_control_the_kernel_path_without_the_agent_config_acts_as_the_user(self):
        for argv in (REVIEW, COMMENT):
            result, sent = self.run_gh(argv, self.kernel_path, **self.agent)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual({r["token"] for r in sent}, {USER_TOKEN})
            self.assertEqual(sum(r["mutation"] for r in sent), 1)

    def test_a_gh_past_the_shim_with_the_agent_config_never_sends_the_user_token(self):
        agent_cfg = self.agent_config_dir()
        for argv in (REVIEW, COMMENT):
            result, sent = self.run_gh(argv, self.kernel_path, GH_CONFIG_DIR=agent_cfg, **self.agent)
            self.assertNotEqual(result.returncode, 0)
            self.assert_never_the_user(sent)
            self.assertFalse(any(r["mutation"] for r in sent))

    def test_the_agent_config_hides_the_keyring_from_gh_auth_too(self):
        env = {**self.env, "PATH": self.kernel_path, "GH_CONFIG_DIR": self.agent_config_dir()}
        token = subprocess.run([str(self.gh), "auth", "token"], env=env, capture_output=True, text=True, check=False)
        self.assertNotIn("gho_", token.stdout)
        self.assertIn("placeholder-not-a-token", token.stdout)
        cred = subprocess.run([str(self.gh), "auth", "git-credential", "get"], env=env, capture_output=True,
                              text=True, input="protocol=https\nhost=github.com\n\n", check=False)
        self.assertNotIn(USER_TOKEN, cred.stdout)

    def test_the_agent_config_is_rewritten_when_changed_and_keeps_the_user_config_link(self):
        agent_cfg = Path(self.agent_config_dir())
        (agent_cfg / "hosts.yml").write_text(f"github.com:\n    user: fake-user\n    oauth_token: {USER_TOKEN}\n")
        self.assertEqual(Path(self.agent_config_dir()), agent_cfg)
        self.assertNotIn(USER_TOKEN, (agent_cfg / "hosts.yml").read_text())
        self.assertEqual(oct((agent_cfg / "hosts.yml").stat().st_mode & 0o777), "0o600")
        self.assertEqual(os.readlink(agent_cfg / "config.yml"), str(self.home / ".config" / "gh" / "config.yml"))

    def test_a_login_in_the_users_config_yml_is_refused_before_gh_runs(self):
        """gh reads the logins of a hosts entry in config.yml in place of those of hosts.yml, and scripts/gh-agent-config
        links the agent config's config.yml to the user's. The control: gh past the shim, with the agent config the
        generator made from a user config.yml that holds a login, sends that login's token, also where the key is an
        alias (*hosts : with &hosts on another value), whose name gh takes as the key, while PyYAML and yq read the
        value it stands for. Through the shim each agent call is refused before gh runs, a routed one too, and gh auth
        status names no placeholder login, so the agentbox doctor's check fails. The last control: a config.yml that
        names hosts and holds a backslash anywhere but in a top-level key routes the comment to the App as before."""
        user_config = self.home / ".config" / "gh" / "config.yml"
        settings = user_config.read_text()
        login = f"{{github.com: {{user: fake-user, oauth_token: {USER_TOKEN}}}}}"
        agent_cfg = Path(self.agent_config_dir())
        self.assertEqual(os.readlink(agent_cfg / "config.yml"), str(user_config))
        for form, entry in (
            ("a hosts mapping", f"hosts:\n    github.com:\n        user: fake-user\n        oauth_token: {USER_TOKEN}\n"),
            ("an alias as the key", f"foo: &hosts benign\n*hosts : {login}\n"),
            ("an alias as an explicit key", f"foo: &hosts benign\n? *hosts\n: {login}\n"),
        ):
            user_config.write_text(settings + entry)
            with self.subTest(form=form, control="gh past the shim"):
                result, sent = self.run_gh(["api", "user"], self.kernel_path, GH_CONFIG_DIR=str(agent_cfg), **self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({r["token"] for r in sent}, {USER_TOKEN})
            for argv in (["api", "user"], COMMENT, ["auth", "status"]):
                with self.subTest(form=form, argv=argv):
                    result, sent = self.run_gh(argv, self.shim_path, **self.agent)
                    self.assertEqual(sent, [])
                    self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                    self.assertIn("gh shim: REFUSED", result.stderr)
                    self.assertIn(f"{agent_cfg / 'config.yml'} has a hosts entry", result.stderr)
                    self.assertNotIn(USER_TOKEN, result.stderr)
                    self.assertNotIn("no-user-login-in-agent-sessions", result.stderr)
        user_config.write_text(settings + 'aliases:\n    hosts: api meta\neditor: "vim -c \\"set nowrap\\""\n')
        result, sent = self.run_gh(COMMENT, self.shim_path, **self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({r["token"] for r in sent}, {APP_TOKEN})

    def test_the_shim_keeps_a_login_in_a_launchers_gh_config_dir_that_the_agent_config_links_to(self):
        """A launcher may export a GH_CONFIG_DIR of its own, which scripts/agent-session and session-env.ts keep, with
        ~/.config/gh-agent a link to it. main's shim ran scripts/gh-agent-config only where hosts.yml or config.yml
        was missing, and left that directory's login as it was. A review saw a later shim have scripts/gh-agent-config
        replace it with the placeholder on gh --version and gh auth status, through each spelling of the directory.
        The shim again runs scripts/gh-agent-config only where one of the two files is missing, and gh answers gh auth
        status, as on main."""
        other = self.home / "other"
        launcher_cfg = other / "gh"
        launcher_cfg.mkdir(parents=True)
        (other / "link").symlink_to(launcher_cfg)
        login = "github.com:\n    user: launcher-login\n    oauth_token: fake-launcher-token\n"
        (launcher_cfg / "hosts.yml").write_text(login)
        (launcher_cfg / "config.yml").write_text(f'version: "1"\nhttp_unix_socket: {self.sock}\n')
        (self.home / ".config" / "gh-agent").symlink_to(launcher_cfg)
        inode = (launcher_cfg / "hosts.yml").stat().st_ino
        for spelling in (str(launcher_cfg), f"{other / 'link'}/../gh"):
            for argv in (["--version"], ["auth", "status"]):
                with self.subTest(spelling=spelling, argv=argv):
                    result, sent = self.run_gh(argv, self.shim_path, GH_CONFIG_DIR=spelling, **self.agent)
                    if argv == ["--version"]:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        # gh answers, as on main: the shim neither answers nor refuses, and gh asks the stand-in.
                        self.assertNotIn("gh shim: REFUSED", result.stderr)
                        self.assertNotEqual(sent, [], result.stderr)
                    self.assertEqual((launcher_cfg / "hosts.yml").read_text(), login)
                    self.assertEqual((launcher_cfg / "hosts.yml").stat().st_ino, inode)

    def test_gh_reads_the_agent_config_the_shim_checked_where_the_config_home_holds_a_link_and_dotdot(self):
        """gh cleans GH_CONFIG_DIR as text, so other/link/.. is other to gh, while each file read, the shim's checks
        too, follows the link and then goes up from its target. A review set XDG_CONFIG_HOME to other/link/.., the link
        pointing at the user's gh config directory: the shim checked .config/gh-agent, which holds the placeholder,
        and gave gh other/link/../gh-agent, and gh read other/gh-agent, where a login was, in hosts.yml or in a hosts
        entry of config.yml; the agentbox doctor passed. The shim now gives gh the agent config by its physical path.
        The control: gh past the shim, given that same text as GH_CONFIG_DIR, sends the login. knives here hands gh
        no token, as for a call it does not route; gh sends the placeholder, which this GitHub stand-in answers with
        401."""
        executable(self.bin / "knives", '[ "$1" = gh ] && shift; [ "$1" = -- ] && shift\nexec "$KNIVES_REAL_GH" "$@"')
        agent_cfg = Path(self.agent_config_dir())
        placeholder = (agent_cfg / "hosts.yml").read_text()
        other = self.home / "other"
        other.mkdir()
        (other / "link").symlink_to(self.home / ".config" / "gh")
        config_home = f"{other / 'link'}/.."
        planted = other / "gh-agent"
        planted.mkdir()
        settings = f'version: "1"\nhttp_unix_socket: {self.sock}\n'
        with self.subTest(run="scripts/gh-agent-config", why="agent-session exports the directory it prints"):
            printed = subprocess.run([str(AGENT_CONFIG)], capture_output=True, text=True, check=False,
                                     env={**self.env, "PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": config_home})
            self.assertEqual((printed.returncode, printed.stdout), (0, f"{agent_cfg}\n"), printed.stderr)
        for where, hosts, config in (
            ("hosts.yml", f"github.com:\n    user: fake-user\n    oauth_token: {USER_TOKEN}\n", settings),
            ("a hosts entry of config.yml", placeholder,
             f"{settings}hosts:\n    github.com:\n        user: fake-user\n        oauth_token: {USER_TOKEN}\n"),
        ):
            (planted / "hosts.yml").write_text(hosts)
            (planted / "config.yml").write_text(config)
            with self.subTest(where=where, control="gh past the shim"):
                result, sent = self.run_gh(["api", "user"], self.kernel_path, GH_CONFIG_DIR=f"{config_home}/gh-agent",
                                           **self.agent)
                self.assertEqual({r["token"] for r in sent}, {USER_TOKEN}, result.stderr)
            for argv in (["api", "user"], COMMENT):
                with self.subTest(where=where, argv=argv):
                    result, sent = self.run_gh(argv, self.shim_path, XDG_CONFIG_HOME=config_home, **self.agent)
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assert_never_the_user(sent)
            with self.subTest(where=where, argv="auth status"):
                result, sent = self.run_gh(["auth", "status"], self.shim_path, XDG_CONFIG_HOME=config_home, **self.agent)
                self.assertEqual(sent, [])
                self.assertIn(f"account no-user-login-in-agent-sessions ({agent_cfg / 'hosts.yml'})", result.stdout)
            self.assertEqual(((planted / "hosts.yml").read_text(), (agent_cfg / "hosts.yml").read_text()),
                             (hosts, placeholder))

    def test_gh_auth_status_with_a_callers_token_reads_no_login_planted_where_the_shim_once_looked(self):
        """With a caller's token the shim runs gh auth status with a gh config of its own that holds no login. It once
        named the fixed directory gh-agent/no-login: a review made that a link to the user's gh config, and gh sent the
        user's token to GitHub to check it, and with a login stored there gh auth status --json hosts --show-token
        printed that token. The shim now gives gh a new private directory, which it removes when gh exits. With no
        config, gh would ask api.github.com; a proxy on a port that refuses connections keeps every request here."""
        agent_cfg = Path(self.agent_config_dir())
        refuser = socket.socket()
        self.addCleanup(refuser.close)
        refuser.bind(("127.0.0.1", 0))
        proxy = f"http://127.0.0.1:{refuser.getsockname()[1]}"
        path = os.pathsep.join(entry for entry in self.shim_path.split(os.pathsep) if entry != str(self.bin))
        fixed = agent_cfg / "no-login"
        for planted in ("a link to the user's gh config", "a stored login"):
            if planted == "a stored login":
                fixed.unlink()
                fixed.mkdir()
                shutil.copy(self.home / ".config" / "gh" / "hosts.yml", fixed / "hosts.yml")
                (fixed / "config.yml").write_text(f'version: "1"\nhttp_unix_socket: {self.sock}\n')
            else:
                fixed.symlink_to(self.home / ".config" / "gh")
            for argv in (["auth", "status"], ["auth", "status", "--json", "hosts", "--show-token"]):
                with self.subTest(planted=planted, argv=argv):
                    before = sorted(self.tmp.iterdir())
                    result, sent = self.run_gh(argv, path, GH_TOKEN=CALLER_TOKEN, HTTPS_PROXY=proxy, **self.agent)
                    self.assertEqual(sent, [])
                    self.assertNotIn(USER_TOKEN, result.stdout + result.stderr)
                    self.assertNotIn("fake-user", result.stdout + result.stderr)
                    self.assertIn("GH_TOKEN", result.stdout + result.stderr)
                    self.assertEqual(sorted(self.tmp.iterdir()), before, "the shim left gh's config directory behind")

    def test_the_shim_routes_a_comment_to_the_app(self):
        result, sent = self.run_gh(COMMENT, self.shim_path, **self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({r["token"] for r in sent}, {APP_TOKEN})
        self.assertNotIn("REFUSED", result.stderr)

    def test_a_write_to_an_owner_without_the_app_goes_out_on_the_public_read_token_and_github_refuses_it(self):
        """gh-app-token answers a gh call for an owner the App does not cover with a read-only token when the shim asks
        for one (GH_APP_TOKEN_PUBLIC_READ, shims/gh-app-token), and refuses otherwise. The shim lets the write through
        to GitHub, which refuses it: the write never goes out as the user, or on any token that could make it."""
        executable(self.bin / "gh-app-token",
                   f'[[ "${{GH_APP_TOKEN_PUBLIC_READ:-}}" == 1 ]] && {{ echo {READ_TOKEN}; exit 0; }}\n'
                   'echo "gh-app-token: no App installation for owner upstream" >&2; exit 1')
        executable(self.bin / "knives",
                   '[ "$1" = gh ] && shift; [ "$1" = -- ] && shift\n'
                   'GH_TOKEN="$(gh-app-token agent --owner upstream)" || exit 1\n'
                   'export GH_TOKEN\n'
                   'exec "$KNIVES_REAL_GH" "$@"')
        argv = ["pr", "comment", "1178", "-R", "upstream/r", "--body", "a comment"]
        result, sent = self.run_gh(argv, os.pathsep.join([str(self.bin), self.shim_path]), **self.agent)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("Resource not accessible by integration", result.stderr)
        self.assertEqual({r["token"] for r in sent}, {READ_TOKEN})
        self.assertEqual(sum(r["mutation"] for r in sent), 1)
        self.assertNotIn("REFUSED", result.stderr)

    def test_the_shim_refuses_gh_auth_token(self):
        result, sent = self.run_gh(["auth", "token"], self.shim_path, **self.agent)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(sent, [])
        self.assertIn("gh shim: REFUSED: `gh auth token`", result.stderr)
        self.assertIn("reads or changes the user's own GitHub login", result.stderr)
        self.assertIn("Instead: ", result.stderr)

    def test_agent_session_exports_the_agent_config_and_keeps_a_chosen_one(self):
        """A GH_CONFIG_DIR that names the person's gh config directory is replaced by the agent config, in any spelling
        gh reads as that directory (gh cleans the path as text, and a link leads to the same directory): a review's
        gh/., gh//, gh/../gh and a link to gh were kept as a launcher's choice, and gh past the shim acted as the person.
        A directory of its own stays."""
        dotfiles = self.tmp / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        shutil.copy(AGENT_CONFIG, dotfiles / "scripts" / "gh-agent-config")
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        executable(self.bin / "print-env", 'printf "%s\\n" "$GH_CONFIG_DIR"')
        env = {**self.env, "DOTFILES_DIR": str(dotfiles), "PATH": f"{self.bin}:/usr/bin:/bin",
               "XDG_CONFIG_HOME": str(self.home / ".config")}
        user_cfg, agent = self.home / ".config" / "gh", os.path.realpath(self.home / ".config" / "gh-agent")
        (self.tmp / "link-to-gh").symlink_to(user_cfg)
        for given, want in ((None, agent), (str(user_cfg), agent), (f"{user_cfg}/", agent), (f"{user_cfg}/.", agent),
                            (f"{user_cfg}//", agent), (f"{user_cfg}/../gh", agent), (str(self.tmp / "link-to-gh"), agent),
                            ("/legion/state/gh", "/legion/state/gh")):
            run_env = dict(env) if given is None else {**env, "GH_CONFIG_DIR": given}
            out = subprocess.run([str(AGENT_SESSION), str(self.bin / "print-env")], env=run_env,
                                 capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out, want, f"GH_CONFIG_DIR given {given!r}")

    def test_agent_session_gives_a_gh_past_the_shim_no_login_where_scripts_gh_agent_config_refuses(self):
        """scripts/gh-agent-config writes nothing where the agent config directory is the person's gh config directory,
        one a link to the other, or where its hosts.yml is a directory, a link to one, or the person's own file.
        scripts/agent-session then left GH_CONFIG_DIR unset, or the person's, and a review's gh run by its absolute path,
        past shims/gh, sent the person's login for gh api user and gh pr comment. A first fix gave the session a private
        directory with the placeholder login and a link to the person's config.yml: gh sent a login that config.yml
        held in a hosts entry, and, where the placeholder could not be written, read the keyring. The session now gets
        GH_CONFIG_DIR=/dev/null, which is no directory: gh reads no config, login or keyring there and stops before any
        request, and gh auth token and gh auth git-credential print no token. (gh past the shim with no GH_CONFIG_DIR
        sends the person's login: test_control_the_kernel_path_without_the_agent_config_acts_as_the_user.)"""
        dotfiles = self.tmp / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        shutil.copy(AGENT_CONFIG, dotfiles / "scripts" / "gh-agent-config")
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        config = self.home / ".config"
        user_cfg, agent_cfg, elsewhere = config / "gh", config / "gh-agent", self.tmp / "elsewhere"
        elsewhere.mkdir()
        user_hosts = (user_cfg / "hosts.yml").read_bytes()

        def agent_is_a_link_to_the_persons():
            agent_cfg.symlink_to(user_cfg)

        def persons_is_a_link_to_the_agents():
            user_cfg.rename(agent_cfg)
            user_cfg.symlink_to(agent_cfg)

        def hosts_yml_a_directory():
            (agent_cfg / "hosts.yml").mkdir(parents=True)

        def hosts_yml_a_link_to_a_directory():
            agent_cfg.mkdir()
            (agent_cfg / "hosts.yml").symlink_to(elsewhere)

        def persons_hosts_yml_a_link_to_the_agents():
            agent_cfg.mkdir()
            (user_cfg / "hosts.yml").rename(agent_cfg / "hosts.yml")
            (user_cfg / "hosts.yml").symlink_to(agent_cfg / "hosts.yml")

        def undo():
            if user_cfg.is_symlink():
                user_cfg.unlink()
                agent_cfg.rename(user_cfg)
            elif agent_cfg.is_symlink():
                agent_cfg.unlink()
            else:
                if (user_cfg / "hosts.yml").is_symlink():
                    (user_cfg / "hosts.yml").unlink()
                    (agent_cfg / "hosts.yml").rename(user_cfg / "hosts.yml")
                shutil.rmtree(agent_cfg)

        settings = (user_cfg / "config.yml").read_text()
        login = f"{{github.com: {{user: fake-user, oauth_token: {USER_TOKEN}}}}}"
        config_entries = (
            ("no login", ""),
            ("a hosts entry", f"hosts:\n    github.com:\n        user: fake-user\n        oauth_token: {USER_TOKEN}\n"),
            ("an alias as the key", f"foo: &hosts benign\n*hosts : {login}\n"),
        )
        calls = (["api", "user"], COMMENT, ["auth", "token"], ["auth", "git-credential", "get"])
        env = {**self.env, "DOTFILES_DIR": str(dotfiles), "PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": str(config)}
        for layout in (agent_is_a_link_to_the_persons, persons_is_a_link_to_the_agents, hosts_yml_a_directory,
                       hosts_yml_a_link_to_a_directory, persons_hosts_yml_a_link_to_the_agents):
            layout()
            for entry_name, entry in config_entries:
                (user_cfg / "config.yml").write_text(settings + entry)
                for given in ({}, {"GH_CONFIG_DIR": str(user_cfg)}):
                    for argv in calls:
                        with self.subTest(layout=layout.__name__, config=entry_name, given=given, argv=argv):
                            before = len(self.log.read_text().splitlines())
                            result = subprocess.run([str(AGENT_SESSION), str(self.gh), *argv], env={**env, **given},
                                                    input="protocol=https\nhost=github.com\n\n", capture_output=True,
                                                    text=True, cwd=self.tmp, timeout=60, check=False)
                            sent = [json.loads(line) for line in self.log.read_text().splitlines()[before:]]
                            self.assertEqual(sent, [], result.stderr)
                            self.assertNotEqual(result.returncode, 0, result.stderr)
                            self.assertNotIn(USER_TOKEN, result.stdout + result.stderr)
                            self.assertIn("/dev/null/config.yml", result.stderr)
                            self.assertIn("agent-session: scripts/gh-agent-config refused", result.stderr)
                            self.assertEqual((user_cfg / "hosts.yml").read_bytes(), user_hosts)
            (user_cfg / "config.yml").write_text(settings)
            undo()


@unittest.skipIf(shutil.which("mise") is None and not (DOTFILES / "bin" / "mise").exists()
                 and not (Path.home() / ".dotfiles" / "bin" / "mise").exists(), "no mise")
class MisePath(unittest.TestCase):
    def test_every_path_mise_builds_starts_with_shims(self):
        mise = shutil.which("mise") or str(next(p for p in (DOTFILES / "bin" / "mise",
                                                            Path.home() / ".dotfiles" / "bin" / "mise") if p.exists()))
        env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "MISE_GLOBAL_CONFIG_FILE": str(DOTFILES / "mise.toml"),
               "DOTFILES_DIR": str(DOTFILES), "MISE_DATA_DIR": os.environ.get("MISE_DATA_DIR", str(Path.home() / ".mise"))}
        out = subprocess.run([mise, "env", "--json"], env=env, capture_output=True, text=True, cwd="/", check=True)
        self.assertEqual(json.loads(out.stdout)["PATH"].split(os.pathsep)[0], str(SHIMS))


if __name__ == "__main__":
    unittest.main()
