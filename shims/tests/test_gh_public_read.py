#!/usr/bin/env python3
"""An agent's gh read of a repository whose owner the App does not cover goes out on the public-read token
(shims/gh-app-token, GH_APP_TOKEN_PUBLIC_READ): shims/gh sets the variable for an agent's call, knives gh asks
gh-app-token for the target's token as git does, and gh-app-token answers with the read-only token of the shipped
agent profile's public-read-repo. shims/gh, knives and gh-app-token are the real ones in real processes, and
~/.gitconfig includes the repository's own .gitconfig. The broker client (agent-secrets) and the secrets store
(secrets) are the stubs test_gh_app_token uses: the owner-wide release covers sjawhar and trajectory-labs-pbc, and the
read profile's release covers sjawhar. The gh that knives runs records the token it was handed, and GITHUB_TOKEN
where the call carries one. A person's call, and git's own credential request through shims/gh, do not set the
variable.

No agent call reaches GitHub on the placeholder login of its gh (scripts/gh-agent-config), which GitHub answers with
401, where shims/gh can tell: a call knives does not route to a token is refused before gh runs, and so is a gh api
call of a full github.com URL, from which knives reads no owner; and an exported empty GH_TOKEN, which gh reads as
unset and knives as the caller's own, is dropped so that knives routes the call. No refusal replays an argument
value, which can carry a credential."""
from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

from test_gh_app_token import BROKER_RESPONSE, CLIENT_STUB, PUBLIC_READ_RESPONSE, SECRETS_STUB

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = Path(__file__).resolve().parents[2]
SESSION = "019af3d2-6c41-7e58-a0b3-5f1d2c7e9a64"
READ = ["api", "repos/colbymchenry/codegraph/pulls/4020"]
READ_TOKEN = "broker-token-sjawhar-public-read"
HELPER_RECORDER = '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$HELPER_LOG"\nexec "$REAL_HELPER" "$@"\n'
REAL_GH = (
    "#!/bin/sh\nprintf 'token=%s%s public_read=%s args=%s\\n' \"${GH_TOKEN:-none}\" "
    '"${GITHUB_TOKEN+ github_token=$GITHUB_TOKEN}" "${GH_APP_TOKEN_PUBLIC_READ:-unset}" "$*" >> "$GH_LOG"\n'
    "echo '{}'\n"
)


def broker_call(owner: str, secret: str = "GITHUB_APP_SJAWHAR", narrowing: tuple[str, ...] = ()) -> list[str]:
    """The arguments gh-app-token passes the broker client for a release of secret, asked for owner."""
    return [secret, "--reason", f"gh-app-token {owner}", *narrowing, "--", "printenv", secret]


def real_knives() -> Path:
    """The knives binary itself, not a wrapper: the first `knives` on PATH that is an ELF file named knives (where CI's
    dev-box-tools puts the pinned install), else the one `mise which knives` names for the machine's pin. shims/knives
    is a script, and mise's shim for knives is a link to mise, which reads its own name and runs knives under `mise
    exec`, with mise's PATH ahead of the test's: the stub broker client would never run."""
    candidates = [Path(entry) / "knives" for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    mise = shutil.which("mise")
    if mise:
        named = subprocess.run([mise, "which", "knives"], cwd="/", capture_output=True, text=True, check=False)
        candidates += [Path(line) for line in named.stdout.splitlines()[-1:] if named.returncode == 0]
    for candidate in candidates:
        binary = candidate.resolve()
        try:
            with binary.open("rb") as opened:
                elf = opened.read(4) == b"\x7fELF"
        except OSError:
            continue
        if elf and binary.name == "knives" and os.access(binary, os.X_OK):
            return binary
    raise AssertionError(f"no knives binary on PATH or named by mise among {[str(c) for c in candidates]}")


class GhPublicRead(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.secrets_log: Path
        self.client_log: Path
        self.helper_log: Path
        self.gh_log: Path
        self.agent: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        _ = write_executable(self.root / "bin" / "secrets", SECRETS_STUB)
        _ = write_executable(self.root / "bin" / "agent-secrets", CLIENT_STUB)
        _ = write_executable(self.root / "bin" / "gh-app-token", HELPER_RECORDER)
        _ = write_executable(self.root / "real" / "gh", REAL_GH)
        (self.root / "knives").mkdir()
        (self.root / "knives" / "knives").symlink_to(real_knives())
        self.secrets_log = self.root / "secrets.log"
        self.client_log = self.root / "agent-secrets.log"
        self.helper_log = self.root / "gh-app-token.log"
        self.gh_log = self.root / "gh.log"
        secretsd_config = self.root / "secretsd" / "config.toml"
        secretsd_config.parent.mkdir()
        _ = secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n', encoding="utf-8")
        _ = (self.home / ".gitconfig").write_text(f"[include]\n\tpath = {DOTFILES / '.gitconfig'}\n", encoding="utf-8")
        self.agent = {
            "PATH": os.pathsep.join(
                str(entry) for entry in (self.root / "bin", SHIMS, self.root / "knives", self.root / "real", "/usr/bin", "/bin")
            ),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "USER": "no-such-user-gh-app-token-test",
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "AGENT_SECRETS_KEY_DIR": str(self.root / "agent-secrets"),
            "SECRETS_STUB_LOG": str(self.secrets_log),
            "SECRETSD_CONFIG": str(secretsd_config),
            "CLIENT_STUB_LOG": str(self.client_log),
            "CLIENT_STUB_RESPONSE": BROKER_RESPONSE,
            "CLIENT_STUB_READ_RESPONSE": PUBLIC_READ_RESPONSE,
            "HELPER_LOG": str(self.helper_log),
            "REAL_HELPER": str(SHIMS / "gh-app-token"),
            "GH_LOG": str(self.gh_log),
            "DOTFILES_DIR": str(DOTFILES),
            "OMP_SESSION_ID": SESSION,
        }

    @staticmethod
    def calls(log: Path) -> list[str]:
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def gh(self, argv: list[str], env: dict[str, str], stdin: str = "") -> subprocess.CompletedProcess[str]:
        return self.launch([str(SHIMS / "gh"), *argv], cwd=self.root, env=env, input=stdin, timeout=60)

    def forget_the_calls(self) -> None:
        for log in (self.client_log, self.secrets_log, self.helper_log, self.gh_log):
            log.unlink(missing_ok=True)

    def with_fallback_secret(self) -> None:
        """The agent profile of a machine that still names a fallback secret, after the shipped one it includes."""
        with (self.home / ".gitconfig").open("a", encoding="utf-8") as gitconfig:
            _ = gitconfig.write('[gh-app "agent"]\n\tfallback-secret = FALLBACK_PAT_STUB\n')

    def test_an_agents_gh_read_of_an_uncovered_owner_goes_out_on_the_public_read_token(self) -> None:
        result = self.gh(READ, self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={' '.join(READ)}"])
        self.assertIn("read-only token of sjawhar/dotfiles", result.stderr)
        self.assertEqual(self.calls(self.helper_log), ["agent get"])
        self.assertEqual(
            self.calls(self.client_log),
            broker_call("colbymchenry")
            + broker_call("sjawhar", "GITHUB_APP_SJAWHAR_READ", ("--target", "sjawhar/dotfiles")),
        )
        self.assertEqual(self.calls(self.secrets_log), [])

    def test_an_agents_gh_read_of_a_covered_owner_gets_that_owner_s_app_token(self) -> None:
        """The control for the case above: the same route reaches the App's own token for an owner it covers, so the
        case above shows the variable at work, not a route that hands every call the read token."""
        result = self.gh(["api", "repos/sjawhar/dotfiles/pulls/1"], self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.calls(self.gh_log), ["token=broker-token-sjawhar public_read=1 args=api repos/sjawhar/dotfiles/pulls/1"]
        )
        self.assertEqual(self.calls(self.client_log), broker_call("sjawhar"))

    def test_a_persons_gh_call_does_not_ask_for_a_public_read(self) -> None:
        person = {name: value for name, value in self.agent.items() if name != "OMP_SESSION_ID"}
        result = self.gh(READ, person)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token=none public_read=unset args={' '.join(READ)}"])
        self.assertEqual((self.calls(self.helper_log), self.calls(self.client_log)), ([], []))

    def test_gits_credential_request_through_the_gh_shim_is_refused_for_an_uncovered_owner(self) -> None:
        """git reaches shims/gh as `gh auth git-credential get` in a session that lost the gh-app-routes include. The
        shim hands that request to gh-app-token without the variable, also where a caller exported it, so a push to
        such an owner is refused, and the refusal says how a read gets a token."""
        for inherited in ({}, {"GH_APP_TOKEN_PUBLIC_READ": "1"}):
            with self.subTest(inherited=inherited):
                self.forget_the_calls()
                result = self.gh(["auth", "git-credential", "get"], {**self.agent, **inherited},
                                 stdin="protocol=https\nhost=github.com\npath=colbymchenry/codegraph.git\n\n")
                self.assertEqual((result.returncode, result.stdout), (1, "quit=1\n"), result.stderr)
                self.assertIn(
                    "no App installation for owner colbymchenry and no fallback-secret on profile agent", result.stderr
                )
                self.assertIn("GH_APP_TOKEN_PUBLIC_READ=1", result.stderr)
                self.assertEqual(self.calls(self.client_log), broker_call("colbymchenry"))
                self.assertEqual((self.calls(self.secrets_log), self.calls(self.gh_log)), ([], []))

    def test_a_hosts_credential_request_through_the_gh_shim_gets_no_public_read_token(self) -> None:
        """On a host whose own git config names gh-app.host-profile, a person's git reaches gh-app-token through
        `gh auth git-credential get` as well, and the shim clears an inherited variable there too. The control runs
        gh-app-token itself with the same variable: it answers with the read token, so the refusal is the shim's."""
        (self.xdg / "git").mkdir()
        _ = (self.xdg / "git" / "config").write_text("[gh-app]\n\thost-profile = agent\n", encoding="utf-8")
        person = {name: value for name, value in self.agent.items() if name != "OMP_SESSION_ID"}
        inherited = {**person, "GH_APP_TOKEN_PUBLIC_READ": "1"}
        request = "protocol=https\nhost=github.com\npath=colbymchenry/codegraph.git\n\n"
        result = self.gh(["auth", "git-credential", "get"], inherited, stdin=request)
        self.assertEqual((result.returncode, result.stdout), (1, "quit=1\n"), result.stderr)
        self.assertEqual(self.calls(self.helper_log), ["agent get"])
        self.assertEqual(self.calls(self.client_log), broker_call("colbymchenry"))
        self.forget_the_calls()
        control = self.launch([str(SHIMS / "gh-app-token"), "agent", "get"], cwd=self.root, env=inherited,
                              input=request, timeout=60)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertIn(f"password={READ_TOKEN}", control.stdout.splitlines())

    def test_an_exported_empty_token_does_not_stop_knives_from_routing_the_call(self) -> None:
        """gh reads an exported empty GH_TOKEN or GITHUB_TOKEN as unset; knives read an empty GH_TOKEN as the caller's
        own and routed nothing, so gh ran on the agent config's placeholder and GitHub answered 401. An empty GH_TOKEN
        beside a caller's GITHUB_TOKEN stays: gh then runs on the caller's token, and knives routes nothing."""
        routed = f"token={READ_TOKEN} public_read=1 args={' '.join(READ)}"
        for empty, want, helper in (
            ({"GH_TOKEN": ""}, routed, ["agent get"]),
            ({"GITHUB_TOKEN": ""}, routed, ["agent get"]),
            ({"GH_TOKEN": "", "GITHUB_TOKEN": ""}, routed, ["agent get"]),
            ({"GH_TOKEN": "", "GITHUB_TOKEN": "caller-token"},
             f"token=none github_token=caller-token public_read=1 args={' '.join(READ)}", []),
        ):
            with self.subTest(empty=empty):
                self.forget_the_calls()
                result = self.gh(READ, {**self.agent, **empty})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [want])
                self.assertEqual(self.calls(self.helper_log), helper)

    def test_a_failed_public_read_mint_runs_no_gh_and_reads_no_fallback_secret(self) -> None:
        """A machine's profile may still name a fallback secret. When the read profile's release does not parse, the
        helper refuses, knives runs no gh, and the fallback secret is never read. The control is the same profile
        with a release that parses: the call goes out on the read token, still ahead of the fallback secret."""
        self.with_fallback_secret()
        read_mint = broker_call("colbymchenry") + broker_call(
            "sjawhar", "GITHUB_APP_SJAWHAR_READ", ("--target", "sjawhar/dotfiles"))
        result = self.gh(READ, {**self.agent, "CLIENT_STUB_READ_RESPONSE": "not a release"})
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("the read-only token of sjawhar/dotfiles (gh-app.agent.public-read-repo):", result.stderr)
        self.assertNotIn("answered with the read-only token", result.stderr)
        self.assertEqual(self.calls(self.client_log), read_mint)
        self.assertEqual((self.calls(self.secrets_log), self.calls(self.gh_log)), ([], []))
        self.forget_the_calls()
        control = self.gh(READ, self.agent)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(control.stderr.count("answered with the read-only token of sjawhar/dotfiles"), 1, control.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={' '.join(READ)}"])
        self.assertEqual((self.calls(self.client_log), self.calls(self.secrets_log)), (read_mint, []))

    def test_an_agents_gh_write_to_an_uncovered_owner_carries_only_the_read_token(self) -> None:
        """A write goes out on the same read token, which GitHub refuses (on 2026-12-30 a no-op PATCH on such a token
        got 403 "Resource not accessible by integration"): knives routes it by -R, and gh-app-token answers it as any
        call of an agent that the App does not cover, with no personal token."""
        write = ["pr", "comment", "4020", "-R", "colbymchenry/codegraph", "--body", "x"]
        self.with_fallback_secret()
        result = self.gh(write, self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={' '.join(write)}"])
        self.assertEqual(
            self.calls(self.client_log),
            broker_call("colbymchenry") + broker_call("sjawhar", "GITHUB_APP_SJAWHAR_READ", ("--target", "sjawhar/dotfiles")),
        )
        self.assertEqual(self.calls(self.secrets_log), [])

    def refused_before_gh(self, result: subprocess.CompletedProcess[str], why: str) -> None:
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertEqual(result.stderr.count("gh shim: REFUSED"), 1, result.stderr)
        self.assertIn(why, result.stderr)
        self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)), ([], []), result.stderr)

    def test_an_agents_call_that_knives_does_not_route_is_refused(self) -> None:
        """KNIVES_GH_BYPASS, or no knives on PATH, hands the call to gh itself, which has only the placeholder login.
        A caller's own token still goes through, and so does a command gh answers itself. A --help that is an
        option's value, or an operand after --, is no help request, and the refusal replays no argument value."""
        no_knives = {**self.agent, "PATH": os.pathsep.join(
            str(entry) for entry in (self.root / "bin", self.root / "real", "/usr/bin", "/bin"))}
        refused = (
            READ,
            ["pr", "list", "--search", "--help"],
            ["api", "--preview", "--help", "repos/o/r"],
            ["api", "--", "--help"],
            ["search", "repos", "--", "--help"],
            ["api", "-H", "Authorization: token caller-secret-value", "repos/o/r"],
        )
        local = (["--version"], ["help"], ["version"], ["pr", "list", "--help"], ["api", "-X", "GET", "-h"], ["auth", "status"])
        for name, env, why in (
            ("bypass", {**self.agent, "KNIVES_GH_BYPASS": "1"}, "KNIVES_GH_BYPASS is set"),
            ("no knives", no_knives, "no knives is on PATH"),
        ):
            for argv in refused:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, env)
                    self.refused_before_gh(result, why)
                    self.assertNotIn("caller-secret-value", result.stderr)
            for argv in local:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.calls(self.gh_log), [f"token=none public_read=1 args={' '.join(argv)}"])
            for own in ({"GH_TOKEN": "caller-token"}, {"GITHUB_TOKEN": "caller-token"}):
                with self.subTest(case=name, own=own):
                    self.forget_the_calls()
                    result = self.gh(READ, {**env, **own})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    token = "token=caller-token" if "GH_TOKEN" in own else "token=none github_token=caller-token"
                    self.assertEqual(self.calls(self.gh_log), [f"{token} public_read=1 args={' '.join(READ)}"])

    def test_a_full_url_gh_api_call_is_refused(self) -> None:
        """knives routes a gh api call by the owner its path names and reads none from a full URL: outside a checkout
        the call went out on the placeholder login, inside one on the token of the checkout's owner, whatever owner
        the URL named. gh sends GH_TOKEN to any host of github.com, by its name in any case and without its port, so
        each form is refused, without replaying the URL. A host that only starts with api.github.com is not
        GitHub's, and a caller's own token still goes through."""
        url = "https://api.github.com/repos/colbymchenry/codegraph/pulls/4020"
        for argv in (
            ["api", url, "--jq", ".state"],
            ["api", "-X", "GET", url],
            ["api", "https://api.github.com/graphql"],
            ["api", "HTTPS://API.GITHUB.COM/repos/colbymchenry/codegraph"],
            ["api", "https://api.github.com:443/repos/colbymchenry/codegraph"],
            ["api", "http://api.github.com?per_page=1&token-in-query=caller-secret-value"],
            ["api", "http://api.github.com/repos/colbymchenry/codegraph"],
            ["api", "https://uploads.github.com/repos/colbymchenry/codegraph/releases/1/assets"],
            ["api", "https://user@api.github.com/repos/colbymchenry/codegraph"],
            ["api", "https://github.com/colbymchenry/codegraph"],
            ["api", "https://api.github.com"],
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.refused_before_gh(result, "reads no owner from a full URL")
                self.assertIn("gh api repos/<owner>/<repo>/", result.stderr)
                self.assertNotIn("colbymchenry", result.stderr)
                self.assertNotIn("caller-secret-value", result.stderr)
        lookalike = "https://api.github.com.example.test/repos/colbymchenry/codegraph"
        for env, token in (
            ({**self.agent, "GH_TOKEN": "caller-token"}, "token=caller-token"),
            ({**self.agent, "GITHUB_TOKEN": "caller-token"}, "token=none github_token=caller-token"),
            (self.agent, "token=none"),
        ):
            target = lookalike if env is self.agent else url
            with self.subTest(target=target, token=token):
                self.forget_the_calls()
                result = self.gh(["api", target], env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"{token} public_read=1 args=api {target}"])


if __name__ == "__main__":
    unittest.main()
