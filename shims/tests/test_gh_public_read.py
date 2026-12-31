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
401, where shims/gh can tell: a call knives does not route to a token is refused before gh runs, and so is a call
whose credential helper list does not resolve to profile agent, and a gh api call of a full github.com URL, from which
knives reads no owner; the shim answers gh auth status itself; an exported empty GH_TOKEN, which gh reads as unset and
knives as the caller's own, is dropped so that knives routes the call; and an agent's call tells knives
(KNIVES_GH_REQUIRE_TOKEN=1) to refuse a call it would run with no token. No refusal replays an argument value, which
can carry a credential.

The knives is the one mise.toml pins. knives 7.8.1 and later adds --include to an agent's single gh api call and takes
the HTTP head off what gh prints, so the words the fake gh records carry it (through_knives), and the fake gh prints a
head when it gets --include."""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path
from typing import cast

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
    'case " $* " in *" --include "*) printf \'HTTP/2.0 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n\' ;; esac\n'
    "echo '{}'\n"
)


def broker_call(owner: str, secret: str = "GITHUB_APP_SJAWHAR", narrowing: tuple[str, ...] = ()) -> list[str]:
    """The arguments gh-app-token passes the broker client for a release of secret, asked for owner."""
    return [secret, "--reason", f"gh-app-token {owner}", *narrowing, "--", "printenv", secret]


def through_knives(argv: list[str]) -> str:
    """The words the pinned knives hands gh for an agent's call of argv whose stdout is not a terminal: knives 7.8.1
    and later adds --include to a single gh api call (and takes the HTTP head off what gh prints)."""
    return " ".join(["api", "--include", *argv[1:]] if argv[:1] == ["api"] else argv)


def knives_pin() -> str:
    """The knives version mise.toml pins, whose gh calls these tests describe."""
    with (DOTFILES / "mise.toml").open("rb") as config:
        tools = cast(dict[str, object], tomllib.load(config)["tools"])
    pin = tools.get("github:sjawhar/knives")
    if not isinstance(pin, str):
        raise AssertionError(f"mise.toml pins github:sjawhar/knives as {pin!r}, not as one version")
    return pin


@functools.cache
def real_knives() -> Path:
    """The knives binary itself, not a wrapper, at the version mise.toml pins: the first `knives` on PATH that is an ELF
    file named knives (where CI's dev-box-tools puts the pinned install), else the one `mise which knives` names for the
    machine's pin. shims/knives is a script, and mise's shim for knives is a link to mise, which reads its own name and
    runs knives under `mise exec`, with mise's PATH ahead of the test's: the stub broker client would never run. Another
    version is refused by name: a knives older than the pin hands gh other words, and the tests would fail on it, or
    pass, for a reason that is not the shim's."""
    pin = knives_pin()
    candidates = [Path(entry) / "knives" for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    mise = shutil.which("mise")
    if mise:
        named = subprocess.run([mise, "which", "knives"], cwd="/", capture_output=True, text=True, check=False)
        candidates += [Path(line) for line in named.stdout.splitlines()[-1:] if named.returncode == 0]
    found: list[str] = []
    for candidate in candidates:
        binary = candidate.resolve()
        try:
            with binary.open("rb") as opened:
                elf = opened.read(4) == b"\x7fELF"
        except OSError:
            continue
        if not (elf and binary.name == "knives" and os.access(binary, os.X_OK)):
            continue
        version = subprocess.run([binary, "--version"], cwd="/", capture_output=True, text=True, timeout=60, check=False)
        if version.stdout.strip() == f"knives {pin}":
            return binary
        found.append(f"{binary}: {version.stdout.strip() or version.stderr.strip()}")
    raise AssertionError(
        f"no knives {pin}, the version mise.toml pins, on PATH or named by `mise which knives`; knives binaries found: "
        + ("; ".join(found) or "none")
    )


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
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
        self.assertEqual(result.stdout, "{}\n", "knives left the HTTP head of the --include it added")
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
            self.calls(self.gh_log),
            ["token=broker-token-sjawhar public_read=1 args=api --include repos/sjawhar/dotfiles/pulls/1"],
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
                self.assertIn("no App installation for owner colbymchenry", result.stderr)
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
        routed = f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"
        for empty, want, helper in (
            ({"GH_TOKEN": ""}, routed, ["agent get"]),
            ({"GITHUB_TOKEN": ""}, routed, ["agent get"]),
            ({"GH_TOKEN": "", "GITHUB_TOKEN": ""}, routed, ["agent get"]),
            ({"GH_TOKEN": "", "GITHUB_TOKEN": "caller-token"},
             f"token=none github_token=caller-token public_read=1 args={through_knives(READ)}", []),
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
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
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
        A caller's own token still goes through, and so does a command gh answers itself. A --help, -h or --version
        counts as help only as the last word, after a word that is not an option, with no -- ahead of it: an option's
        value (-h is --homepage in gh repo edit and gh repo create) and an operand are no help request, and a call
        such as gh pr list --draft --help is refused with the advice to run gh help <command>. The refusal names the
        call by gh and its first word only where that word is a plain command name, and replays no argument value."""
        no_knives = {**self.agent, "PATH": os.pathsep.join(
            str(entry) for entry in (self.root / "bin", self.root / "real", "/usr/bin", "/bin"))}
        refused = (
            (READ, "gh api …"),
            (["pr", "list", "--search", "--help"], "gh pr …"),
            (["api", "--preview", "--help", "repos/o/r"], "gh api …"),
            (["api", "--", "--help"], "gh api …"),
            (["search", "repos", "--", "--help"], "gh search …"),
            (["pr", "view", "--", "1", "--help"], "gh pr …"),
            (["api", "-H", "Authorization: token caller-secret-value", "repos/o/r"], "gh api …"),
            (["repo", "edit", "colbymchenry/codegraph", "-h", "https://example.org"], "gh repo …"),
            (["repo", "create", "colbymchenry/codegraph", "-h", "https://example.org", "--public"], "gh repo …"),
            (["repo", "edit", "colbymchenry/codegraph", "--homepage", "--help"], "gh repo …"),
            (["pr", "list", "--draft", "--help"], "gh pr …"),
            (["api", "-i", "--help"], "gh api …"),
            (["--repo=https://user:caller-secret-value@github.com/a/b", "pr", "list"], "gh …"),
            (["", "pr", "list"], "gh …"),
        )
        local = (["--version"], ["-h"], ["help"], ["version"], ["pr", "list", "--help"], ["api", "-X", "GET", "-h"],
                 ["repo", "edit", "--help"], ["pr", "list", "-R", "o/r", "--help"])
        for name, env, why in (
            ("bypass", {**self.agent, "KNIVES_GH_BYPASS": "1"}, "KNIVES_GH_BYPASS is set"),
            ("no knives", no_knives, "no knives is on PATH"),
        ):
            for argv, label in refused:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, env)
                    self.refused_before_gh(result, why)
                    self.assertIn(f"REFUSED: `{label}`", result.stderr)
                    self.assertIn("run gh help <command>", result.stderr)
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
        the URL named. gh sends GH_TOKEN to any host of github.com, by its name in any case, with or without its
        trailing dot and its port, so each form is refused, without replaying the URL, also behind options ahead of
        api. The endpoint is the first operand of gh api: a full URL that is an option's value is not refused. A host
        that only starts with api.github.com is not GitHub's, and a caller's own token still goes through."""
        url = "https://api.github.com/repos/colbymchenry/codegraph/pulls/4020"
        for argv in (
            ["api", url, "--jq", ".state"],
            ["api", "-X", "GET", url],
            ["api", "-iX", "GET", url],
            ["api", "--method=GET", "--", url],
            ["--help=false", "api", url],
            ["-X", "GET", "api", url],
            ["-f", "a=1", "api", url],
            ["api", "https://api.github.com/graphql"],
            ["api", "HTTPS://API.GITHUB.COM/repos/colbymchenry/codegraph"],
            ["api", "https://api.github.com:443/repos/colbymchenry/codegraph"],
            ["api", "https://api.github.com.:443/repos/colbymchenry/codegraph"],
            ["api", "https://API.GITHUB.COM./repos/colbymchenry/codegraph"],
            ["api", "http://api.github.com?per_page=1&token-in-query=caller-secret-value"],
            ["api", "http://api.github.com/repos/colbymchenry/codegraph"],
            ["api", "https://uploads.github.com/repos/colbymchenry/codegraph/releases/1/assets"],
            ["api", "https://user@api.github.com/repos/colbymchenry/codegraph"],
            ["api", "https://github.com/colbymchenry/codegraph"],
            ["api", "https://api.github.com"],
            ["api", "--no-such-option", "value", url],
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.refused_before_gh(result, "reads no owner from a full URL")
                self.assertIn("gh api repos/<owner>/<repo>/", result.stderr)
                self.assertNotIn("colbymchenry", result.stderr)
                self.assertNotIn("caller-secret-value", result.stderr)
        for argv in (
            ["api", "repos/colbymchenry/codegraph", "--template", "https://github.com/x/y"],
            ["api", "-t", "https://github.com/x/y", "repos/colbymchenry/codegraph"],
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(argv)}"])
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
                self.assertEqual(self.calls(self.gh_log), [f"{token} public_read=1 args={through_knives(['api', target])}"])

    def test_an_agents_call_is_refused_where_the_agent_route_does_not_resolve(self) -> None:
        """knives gh mints a call's token from the first `!gh-app-token <profile>` helper that git config names for
        https://github.com/, and runs gh on the placeholder login where it finds none: an inherited include of a
        gh-app-routes.gitconfig that is not there, or GIT_CONFIG naming another file. An earlier profile gets the call
        its own token. shims/gh reads the same list and refuses the call before knives runs unless the list resolves
        to profile agent both first to last and after its last empty value, and it prints no helper value. The
        control is an inherited include of the shipped routes: the call goes out on the read token."""
        routes = DOTFILES / "gh-app-routes.gitconfig"
        other = self.root / "other.gitconfig"
        _ = other.write_text("[user]\n\tname = other\n", encoding="utf-8")
        helper = "credential.https://github.com/.helper"

        def inherited(*pairs: tuple[str, str]) -> dict[str, str]:
            env = {"GIT_CONFIG_COUNT": str(len(pairs))}
            for index, (key, value) in enumerate(pairs):
                env |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
            return env

        gitconfig = self.home / ".gitconfig"
        shipped = gitconfig.read_text(encoding="utf-8")
        earlier = f'[credential "https://github.com/"]\n\thelper = !gh-app-token canary-profile\n{shipped}'
        for name, extra, config in (
            ("a missing routes file", inherited(("include.path", str(self.root / "missing" / routes.name))), shipped),
            ("GIT_CONFIG", {"GIT_CONFIG": str(other)}, shipped),
            ("an earlier profile", {}, earlier),
            ("another profile after the last reset",
             inherited(("include.path", str(routes)), (helper, ""), (helper, "!gh-app-token canary-profile")), shipped),
        ):
            with self.subTest(case=name):
                self.forget_the_calls()
                _ = gitconfig.write_text(config, encoding="utf-8")
                result = self.gh(READ, {**self.agent, **extra})
                self.refused_before_gh(result, "does not resolve to !gh-app-token agent")
                self.assertIn("REFUSED: `gh api …`", result.stderr)
                self.assertNotIn("canary-profile", result.stderr)
                self.assertEqual(self.calls(self.client_log), [])
        _ = gitconfig.write_text(shipped, encoding="utf-8")
        self.forget_the_calls()
        control = self.gh(READ, {**self.agent, **inherited(("include.path", str(routes)))})
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])

    def test_an_agents_gh_auth_status_with_no_token_is_answered_by_the_shim(self) -> None:
        """gh auth status on the agent config asks GitHub about the placeholder login, which GitHub answers with 401.
        With no token of the caller's, shims/gh answers itself: it names the placeholder login and how the agent's
        calls are routed, runs no gh, and exits 1, with knives, with KNIVES_GH_BYPASS, with no knives and with no
        agent route alike. The control brings a caller's token: gh then runs."""
        no_knives = {**self.agent, "PATH": os.pathsep.join(
            str(entry) for entry in (self.root / "bin", self.root / "real", "/usr/bin", "/bin"))}
        other = self.root / "other.gitconfig"
        _ = other.write_text("[user]\n\tname = other\n", encoding="utf-8")
        for name, env, routing in (
            ("knives", self.agent, "runs through knives gh"),
            ("bypass", {**self.agent, "KNIVES_GH_BYPASS": "1"}, "KNIVES_GH_BYPASS is set"),
            ("no knives", no_knives, "No knives is on PATH"),
            ("no route", {**self.agent, "GIT_CONFIG": str(other)}, "does not resolve to !gh-app-token agent"),
        ):
            with self.subTest(case=name):
                self.forget_the_calls()
                result = self.gh(["auth", "status"], env)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("account no-user-login-in-agent-sessions", result.stdout)
                self.assertIn(routing, result.stdout)
                self.assertNotIn("REFUSED", result.stderr)
                self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)), ([], []))
        self.forget_the_calls()
        control = self.gh(["auth", "status"], {**self.agent, "GH_TOKEN": "caller-token"})
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(self.calls(self.gh_log), ["token=caller-token public_read=1 args=auth status"])

    def test_an_agents_call_asks_knives_to_require_a_token(self) -> None:
        """shims/gh exports KNIVES_GH_REQUIRE_TOKEN=1 on an agent's call, so that a knives that reads it refuses a call
        it would run with no token; a person's call does not carry it. knives is a stub that records the variable."""
        stub = self.root / "stub-knives"
        knives_log = self.root / "knives.log"
        _ = write_executable(stub / "knives", '#!/bin/sh\nprintf \'%s\\n\' "${KNIVES_GH_REQUIRE_TOKEN-unset}" >> "$KNIVES_LOG"\n')
        path = os.pathsep.join(str(entry) for entry in (self.root / "bin", SHIMS, stub, self.root / "real", "/usr/bin", "/bin"))
        person = {name: value for name, value in self.agent.items() if name != "OMP_SESSION_ID"}
        for name, env, want in (("agent", self.agent, "1"), ("person", person, "unset")):
            with self.subTest(caller=name):
                knives_log.unlink(missing_ok=True)
                result = self.gh(READ, {**env, "PATH": path, "KNIVES_LOG": str(knives_log)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(knives_log), [want])


if __name__ == "__main__":
    unittest.main()
