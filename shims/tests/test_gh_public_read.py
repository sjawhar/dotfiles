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
401, where shims/gh can tell: a call knives does not route to a token is refused before gh runs; so is a call that
runs through knives, a help or version call too, whose credential helper list does not resolve to profile agent or is
not UTF-8 text; so is a call with an option ahead of its command words, and a gh api call of a full URL whose host ends
in github.com, from which knives reads no owner, or of a full URL whose scheme or host holds a placeholder gh fills.
Every agent call is refused where the agent config's config.yml has a hosts entry, whose logins gh reads in place of
those of hosts.yml. The shim answers gh auth status itself, and names the placeholder account only where the agent
config's hosts.yml is the file scripts/gh-agent-config writes; with a caller's token it runs gh with a new private gh
config directory, which holds no login and which it removes when gh exits, so that gh checks the caller's token alone.
An exported empty GH_TOKEN, which gh reads as unset and knives as the caller's own, is dropped so that knives routes
the call, and so is the placeholder token in GH_TOKEN or GITHUB_TOKEN, also with white space around it; and an agent's
call tells knives (KNIVES_GH_REQUIRE_TOKEN=1) to refuse a call it would run with no token. No refusal replays an
argument value, which can carry a credential.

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
AGENTBOX = DOTFILES / "scripts" / "agentbox"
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
# A gh for gh auth status with a caller's token: it records the token, whether its config directory holds a login
# (a hosts.yml or a config.yml, which can hold hosts too; with no GH_CONFIG_DIR, gh would read the person's own config)
# and the words it got, and writes the directory to $GH_LOG.dirs.
STATUS_GH = (
    '#!/bin/sh\nif [ -z "${GH_CONFIG_DIR:-}" ]; then login=default-config; '
    'elif [ -e "$GH_CONFIG_DIR/hosts.yml" ] || [ -e "$GH_CONFIG_DIR/config.yml" ]; then login=stored; '
    "else login=none; fi\n"
    "printf 'token=%s%s login=%s args=%s\\n' \"${GH_TOKEN:-none}\" "
    '"${GITHUB_TOKEN+ github_token=$GITHUB_TOKEN}" "$login" "$*" >> "$GH_LOG"\n'
    'printf \'%s\\n\' "${GH_CONFIG_DIR:-}" >> "$GH_LOG.dirs"\n'
)


def broker_call(owner: str, secret: str = "GITHUB_APP_SJAWHAR", narrowing: tuple[str, ...] = ()) -> list[str]:
    """The arguments gh-app-token passes the broker client for a release of secret, asked for owner."""
    return [secret, "--reason", f"gh-app-token {owner}", *narrowing, "--", "printenv", secret]


def through_knives(argv: list[str]) -> str:
    """The words the pinned knives hands gh for an agent's call of argv whose stdout is not a terminal: knives 7.8.1
    and later adds --include to a single gh api call (and takes the HTTP head off what gh prints)."""
    return " ".join(["api", "--include", *argv[1:]] if argv[:1] == ["api"] else argv)


def placeholder_login() -> tuple[str, str]:
    """The account name and the token of the placeholder login that scripts/gh-agent-config writes."""
    values: dict[str, str] = {}
    for line in (DOTFILES / "scripts" / "gh-agent-config").read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name in ("account", "token") and len(value) > 1 and value[0] == value[-1] == '"':
            values[name] = value[1:-1]
    if set(values) != {"account", "token"}:
        raise AssertionError(f"scripts/gh-agent-config names no account and token as these tests read them: {sorted(values)}")
    return values["account"], values["token"]


PLACEHOLDER_ACCOUNT, PLACEHOLDER_TOKEN = placeholder_login()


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
        such as gh pr list --draft --help is refused with the advice to run gh help <command>. gh auth status --help
        runs gh, which prints the help. The refusal names the call by gh and its first word only where that word is a
        plain command name, and replays no argument value. (A call with an option ahead of its command words is refused
        by its own rule: see test_an_agents_call_with_an_option_ahead_of_its_command_words_is_refused.)"""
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
            (["", "pr", "list"], "gh …"),
        )
        local = (["--version"], ["-h"], ["help"], ["version"], ["pr", "list", "--help"], ["api", "-X", "GET", "-h"],
                 ["repo", "edit", "--help"], ["pr", "list", "-R", "o/r", "--help"], ["auth", "status", "--help"])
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
        the URL named. gh sends the token to a host of github.com named in any case or with a port, so each such form
        is refused, without replaying the URL; so is a host with a trailing dot, to which gh was seen to send no
        token, since the shim does not rely on gh and knives reading such a host alike. gh fills {owner}, {repo},
        {branch}, :owner and :repo in the endpoint before it sends it: with GH_REPO=sjawhar/github,
        https://api.{repo}.com/… reached api.github.com on the checkout owner's token, so a full URL with one of them in
        its scheme or host is refused too. The endpoint is the first operand of gh api: a full URL that is an option's
        value is not refused. A host that only starts with api.github.com is not GitHub's, also with placeholders in
        its path, and a caller's own token still goes through. A host whose name ends in .github.com is refused whatever
        comes before that suffix: gh sent https://bücher.github.com/… to xn--bcher-kva.github.com with the token, and
        the shim's check took only ASCII letters, digits and hyphens there. (An option ahead of api is refused by its
        own rule: see test_an_agents_call_with_an_option_ahead_of_its_command_words_is_refused.)"""
        url = "https://api.github.com/repos/colbymchenry/codegraph/pulls/4020"
        filled = {**self.agent, "GH_REPO": "sjawhar/github"}
        for argv, env in (
            (["api", url, "--jq", ".state"], self.agent),
            (["api", "-X", "GET", url], self.agent),
            (["api", "-iX", "GET", url], self.agent),
            (["api", "--method=GET", "--", url], self.agent),
            (["api", "https://api.github.com/graphql"], self.agent),
            (["api", "HTTPS://API.GITHUB.COM/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://api.github.com:443/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://api.github.com.:443/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://API.GITHUB.COM./repos/colbymchenry/codegraph"], self.agent),
            (["api", "http://api.github.com?per_page=1&token-in-query=caller-secret-value"], self.agent),
            (["api", "http://api.github.com/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://uploads.github.com/repos/colbymchenry/codegraph/releases/1/assets"], self.agent),
            (["api", "https://user@api.github.com/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://github.com/colbymchenry/codegraph"], self.agent),
            (["api", "https://api.github.com"], self.agent),
            (["api", "https://b\u00fccher.github.com/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://B\u00dcCHER.GITHUB.COM/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://\uff41pi.github.com/repos/colbymchenry/codegraph"], self.agent),
            (["api", "https://x_y.api.github.com/repos/colbymchenry/codegraph"], self.agent),
            (["api", "--no-such-option", "value", url], self.agent),
            (["api", "https://api.{repo}.com/repos/colbymchenry/codegraph"], filled),
            (["api", "https://api.:repo.com/repos/colbymchenry/codegraph"], filled),
            (["api", "https://x@{owner}.example?x=caller-secret-value"], filled),
            (["api", "{owner}://api.github.com/repos/colbymchenry/codegraph"], filled),
            (["api", "-X", "GET", "https://api.{repo}.com:443#colbymchenry"], filled),
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, env)
                self.refused_before_gh(result, "reads no owner from a full URL")
                self.assertIn("gh api repos/<owner>/<repo>/", result.stderr)
                self.assertNotIn("colbymchenry", result.stderr)
                self.assertNotIn("caller-secret-value", result.stderr)
                self.assertEqual(self.calls(self.client_log), [])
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
        for env, token, target in (
            ({**self.agent, "GH_TOKEN": "caller-token"}, "token=caller-token", url),
            ({**self.agent, "GITHUB_TOKEN": "caller-token"}, "token=none github_token=caller-token", url),
            (self.agent, "token=none", lookalike),
            (filled, "token=broker-token-sjawhar", "https://api.github.com.example.test/repos/{owner}/{repo}"),
        ):
            with self.subTest(target=target, token=token):
                self.forget_the_calls()
                result = self.gh(["api", target], env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"{token} public_read=1 args={through_knives(['api', target])}"])

    def test_an_agents_call_is_refused_where_the_agent_route_does_not_resolve(self) -> None:
        """knives gh mints a call's token from the first `!gh-app-token <profile>` helper that git config names for
        https://github.com/, and runs gh on the placeholder login where it finds none: an inherited include of a
        gh-app-routes.gitconfig that is not there, GIT_CONFIG naming another file, or a list that is not UTF-8 text,
        which the pinned knives cannot read: an earlier helper value with the byte 0xff, a code point past U+10FFFF
        (f4 90 80 80) or a five-byte sequence (f8 88 80 80 80), the last two of which iconv took as UTF-8. An earlier
        profile gets the call its own token. shims/gh reads the same list and refuses the call before knives runs unless
        the list is UTF-8 text that resolves to profile agent both first to last and after its last empty value, and it
        prints no helper value. A call gh answers itself is refused too: knives mints before gh runs, and an earlier
        profile's helper handed gh its personal token for gh api repos/<owner>/<repo> --help. The controls are an
        inherited include of the shipped routes, the same earlier helper value in plain text, and one that ends in the
        highest code point (f4 8f bf bf): the call goes out on the read token, and the calls gh answers itself run gh."""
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
        shipped = gitconfig.read_bytes()
        earlier = b'[credential "https://github.com/"]\n\thelper = !gh-app-token canary-profile\n' + shipped
        unreadable = b'[credential "https://github.com/"]\n\thelper = cache-canary-caf\xff\n' + shipped
        readable = unreadable.replace(b"caf\xff", b"cafe")
        too_high = unreadable.replace(b"caf\xff", b"caf\xf4\x90\x80\x80")
        five_bytes = unreadable.replace(b"caf\xff", b"caf\xf8\x88\x80\x80\x80")
        highest = unreadable.replace(b"caf\xff", b"caf\xf4\x8f\xbf\xbf")
        calls = (
            (READ, "gh api …"),
            ([*READ, "--help"], "gh api …"),
            (["pr", "view", "-R", "colbymchenry/codegraph", "--help"], "gh pr …"),
            (["--version"], "gh …"),
            (["auth", "status", "--help"], "gh auth …"),
        )
        for name, extra, config in (
            ("a missing routes file", inherited(("include.path", str(self.root / "missing" / routes.name))), shipped),
            ("GIT_CONFIG", {"GIT_CONFIG": str(other)}, shipped),
            ("an earlier profile", {}, earlier),
            ("another profile after the last reset",
             inherited(("include.path", str(routes)), (helper, ""), (helper, "!gh-app-token canary-profile")), shipped),
            ("a helper value that is not UTF-8", {}, unreadable),
            ("a code point past U+10FFFF", {}, too_high),
            ("a five-byte sequence", {}, five_bytes),
        ):
            _ = gitconfig.write_bytes(config)
            for argv, label in calls:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, {**self.agent, **extra})
                    self.refused_before_gh(result, "does not resolve to !gh-app-token agent")
                    self.assertIn(f"REFUSED: `{label}`", result.stderr)
                    self.assertNotIn("canary", result.stderr)
                    self.assertEqual(self.calls(self.client_log), [])
        for name, extra, config in (
            ("the shipped routes, inherited", inherited(("include.path", str(routes))), shipped),
            ("an earlier helper value in plain text", {}, readable),
            ("an earlier helper value that ends in U+10FFFF", {}, highest),
        ):
            _ = gitconfig.write_bytes(config)
            with self.subTest(control=name):
                self.forget_the_calls()
                control = self.gh(READ, {**self.agent, **extra})
                self.assertEqual(control.returncode, 0, control.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
            for argv, _label in calls[1:]:
                with self.subTest(control=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, {**self.agent, **extra})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual([line.partition(" args=")[2] for line in self.calls(self.gh_log)], [" ".join(argv)])
                    self.assertEqual(self.calls(self.secrets_log), [])

    def test_an_agents_gh_auth_status_with_no_token_is_answered_by_the_shim(self) -> None:
        """gh auth status on the agent config asks GitHub about the placeholder login, which GitHub answers with 401.
        With no token of the caller's, shims/gh answers itself: it names the placeholder login and how the agent's
        calls are routed, runs no gh, and exits 1, with knives, with KNIVES_GH_BYPASS, with no knives and with no
        agent route alike, and for gh auth status --json too (the shim does not imitate gh's JSON). gh auth status
        --help runs gh, which prints the help, except where knives would run it on an agent route that does not
        resolve: that call is refused."""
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
            for argv in (["auth", "status"], ["auth", "status", "--json", "hosts"]):
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, env)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
                    self.assertIn(routing, result.stdout)
                    self.assertNotIn("REFUSED", result.stderr)
                    self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)), ([], []))
            with self.subTest(case=name, argv="auth status --help"):
                self.forget_the_calls()
                result = self.gh(["auth", "status", "--help"], env)
                if name == "no route":
                    self.refused_before_gh(result, "does not resolve to !gh-app-token agent")
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("REFUSED", result.stderr)
                self.assertEqual([line.partition(" args=")[2] for line in self.calls(self.gh_log)], ["auth status --help"])

    def test_an_agents_gh_auth_status_with_a_callers_token_checks_that_token_alone(self) -> None:
        """With a caller's token, gh auth status also checks each login of the agent config, and so sends the
        placeholder to GitHub (a GET / on it). shims/gh once added --active for this, which changed the call: gh auth
        status --active --active=false still checked the placeholder, gh auth status --json hosts --template got
        --active as the template, and gh auth status -- got it as an operand. Then it ran such a call with the fixed
        directory gh-agent/no-login as gh's config, and a review stored a second login there, or made it a link to a
        person's gh config: gh checked that login too, and printed its token for --show-token. shims/gh now runs such
        a call with its words as given and a new private directory (mktemp -d) as gh's config, which it removes when
        gh exits, so gh checks the caller's token alone, whatever the fixed directory holds. gh, a stub here, records
        the words it gets, whether its config directory holds a login, and the directory."""
        stub = self.root / "status-gh"
        _ = write_executable(stub / "gh", STATUS_GH)
        dirs = Path(f"{self.gh_log}.dirs")
        path = os.pathsep.join(
            str(entry) for entry in (self.root / "bin", SHIMS, self.root / "knives", stub, "/usr/bin", "/bin"))
        fixed = self.xdg / "gh-agent" / "no-login"
        person = self.root / "person-gh"
        person.mkdir()
        _ = (person / "hosts.yml").write_text("github.com:\n    user: some-person-login\n    oauth_token: gho_fake\n",
                                              encoding="utf-8")
        for planted in ("nothing", "a stored login", "a link to a person's gh config"):
            if planted == "a stored login":
                fixed.mkdir(parents=True)
                _ = shutil.copy(person / "hosts.yml", fixed / "hosts.yml")
            elif planted != "nothing":
                shutil.rmtree(fixed)
                fixed.symlink_to(person)
            for own, token in (({"GH_TOKEN": "caller-token"}, "token=caller-token"),
                               ({"GITHUB_TOKEN": "caller-token"}, "token=none github_token=caller-token")):
                for argv in (["auth", "status"], ["auth", "status", "-a"],
                             ["auth", "status", "--active", "--active=false"],
                             ["auth", "status", "--json", "hosts", "--template"], ["auth", "status", "--"]):
                    with self.subTest(planted=planted, own=own, argv=argv):
                        self.forget_the_calls()
                        dirs.unlink(missing_ok=True)
                        result = self.gh(argv, {**self.agent, **own, "PATH": path})
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.calls(self.gh_log), [f"{token} login=none args={' '.join(argv)}"])
                        used = self.calls(dirs)
                        self.assertEqual(len(used), 1, used)
                        self.assertEqual(Path(used[0]).parent, self.tmpdir, "gh's config is not a new private directory")
                        self.assertFalse(os.path.lexists(used[0]), "the shim left gh's config directory behind")

    def test_the_placeholder_token_in_gh_token_or_github_token_is_no_token_of_the_callers(self) -> None:
        """The placeholder token of scripts/gh-agent-config, exported in GH_TOKEN or GITHUB_TOKEN, went out to GitHub
        as if it were the caller's own, and knives routed nothing. shims/gh drops it, also with white space around it,
        which gh's request does not carry (a review saw the placeholder arrive with a trailing space or tab trimmed):
        gh auth status gets the shim's answer, and a read of an uncovered owner goes out on the read token."""
        for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
            for value in (PLACEHOLDER_TOKEN, PLACEHOLDER_TOKEN + " ", PLACEHOLDER_TOKEN + "\t", " " + PLACEHOLDER_TOKEN):
                env = {**self.agent, variable: value}
                with self.subTest(variable=variable, value=value, argv="auth status"):
                    self.forget_the_calls()
                    result = self.gh(["auth", "status"], env)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
                    self.assertEqual(self.calls(self.gh_log), [])
                with self.subTest(variable=variable, value=value, argv=READ):
                    self.forget_the_calls()
                    result = self.gh(READ, env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.calls(self.gh_log),
                                     [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])

    def bash(self, script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return self.launch(["bash", "-c", script, "-", *args], cwd=self.root, env=env, timeout=60)

    def doctor_gh_auth_check(self) -> str:
        """The agentbox doctor's gh auth status check: its line of DOCTOR_BOX_SCRIPT in scripts/agentbox."""
        script = self.bash('source "$1" && printf "%s" "$DOCTOR_BOX_SCRIPT"', {**self.agent, "DOTFILES_DIR": str(DOTFILES)},
                           str(AGENTBOX))
        self.assertEqual(script.returncode, 0, script.stderr)
        lines = [line for line in script.stdout.splitlines() if line.startswith('gs="$(gh auth status')]
        self.assertEqual(len(lines), 1, script.stdout)
        return lines[0]

    def run_doctor_check(self, check: str, env: dict[str, str]) -> str:
        result = self.bash('ok() { echo "ok $*"; }; fail() { echo "FAIL $*"; }; ' + check, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_gh_auth_status_names_the_placeholder_only_where_the_agent_config_holds_it_alone(self) -> None:
        """The agentbox doctor passes its gh auth check on the shim's answer that names the placeholder account. That
        answer once named it for any login: its line for a config that did not hold the placeholder named the
        placeholder too, and it took the placeholder's name with another token as the placeholder. Then it read
        hosts.yml line by line, and a quoted key ("oauth_token": <token>), a space before the colon, or a host in flow
        style with a person's token got past it, while gh read that token. shims/gh now names the account only where
        hosts.yml is, byte for byte, the file scripts/gh-agent-config writes. For any other file its answer names no
        account, and the doctor's check fails. The doctor's pattern is the line of the shim's held answer, which real
        gh never prints, so real gh's own lines that name the placeholder (a stub gh prints them here), as a login that
        works or beside another login, fail the check too; real gh's "not logged" answer passes it."""
        check = self.doctor_gh_auth_check()
        result = self.gh(["auth", "status"], self.agent)
        self.assertIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
        self.assertIn("ok gh auth: no user login", self.run_doctor_check(check, self.agent))
        hosts = self.xdg / "gh-agent" / "hosts.yml"
        self.assertTrue(hosts.is_file(), "the shim did not write the agent config where this test reads it")
        person = "some-person-login"
        person_token = "gho_fake-token-of-a-person-for-this-test"
        users = "github.com:\n    users:\n"
        for name, text in (
            ("another login", users + f"        {person}:\n            oauth_token: {person_token}\n"
             + f"    git_protocol: https\n    user: {person}\n    oauth_token: {person_token}\n"),
            ("the placeholder's name with another token",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {person_token}\n"
             + f"    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n    oauth_token: {person_token}\n"),
            ("the placeholder's name with its token in a keyring",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n"),
            ("another login beside the placeholder",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {PLACEHOLDER_TOKEN}\n"
             + f"        {person}:\n            oauth_token: {person_token}\n    git_protocol: https\n"
             + f"    user: {PLACEHOLDER_ACCOUNT}\n    oauth_token: {PLACEHOLDER_TOKEN}\n"),
            ("a quoted key with another token",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {PLACEHOLDER_TOKEN}\n"
             + f"    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n    \"oauth_token\": {person_token}\n"),
            ("a space before the colon with another token",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {PLACEHOLDER_TOKEN}\n"
             + f"    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n    oauth_token : {person_token}\n"),
            ("another host in flow style",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {PLACEHOLDER_TOKEN}\n"
             + f"    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n    oauth_token: {PLACEHOLDER_TOKEN}\n"
             + f"ghe.example.test: {{user: {person}, oauth_token: {person_token}}}\n"),
            ("no login", "github.com:\n    git_protocol: https\n"),
        ):
            with self.subTest(hosts=name):
                self.forget_the_calls()
                _ = hosts.write_text(text, encoding="utf-8")
                result = self.gh(["auth", "status"], self.agent)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn(PLACEHOLDER_ACCOUNT, result.stdout + result.stderr)
                self.assertNotIn(person_token, result.stdout + result.stderr)
                self.assertEqual(self.calls(self.gh_log), [])
                self.assertIn("FAIL gh auth status shows a login", self.run_doctor_check(check, self.agent))
        stub = self.root / "stub-gh"
        for name, printed, want in (
            ("real gh: another login beside the placeholder",
             f"github.com\n  \u2713 Logged in to github.com account {person} (keyring)\n  - Active account: true\n\n"
             + f"  X Failed to log in to github.com account {PLACEHOLDER_ACCOUNT} ({hosts})\n  - Active account: false\n",
             "FAIL gh auth status shows a login"),
            ("real gh: the placeholder's name logged in",
             f"github.com\n  \u2713 Logged in to github.com account {PLACEHOLDER_ACCOUNT} ({hosts})\n"
             + "  - Active account: true\n  - Git operations protocol: https\n",
             "FAIL gh auth status shows a login"),
            ("real gh: the placeholder's login refused alone",
             f"github.com\n  X Failed to log in to github.com account {PLACEHOLDER_ACCOUNT} ({hosts})\n"
             + "  - Active account: true\n",
             "FAIL gh auth status shows a login"),
            ("real gh: no login", "You are not logged into any GitHub hosts. To log in, run: gh auth login\n",
             "ok gh auth: no user login"),
        ):
            with self.subTest(gh=name):
                _ = write_executable(stub / "gh", f"#!/bin/sh\nprintf '%s' '{printed}' >&2\nexit 1\n")
                path = os.pathsep.join(str(entry) for entry in (stub, "/usr/bin", "/bin"))
                self.assertIn(want, self.run_doctor_check(check, {**self.agent, "PATH": path}))

    def test_an_agents_call_is_refused_where_the_agent_configs_config_yml_has_a_hosts_entry(self) -> None:
        """gh reads the logins of a hosts entry in config.yml in place of those of hosts.yml (go-gh adds hosts.yml under
        a second hosts key, and reads the first), and scripts/gh-agent-config links the agent config's config.yml to
        the person's own. A review put a person's login there: an agent's gh api user outside a checkout went out on
        that person's token, and the agentbox doctor passed, since the shim's gh auth status answer read hosts.yml
        alone. shims/gh now refuses each agent call before gh runs, gh auth status and a version call too, where
        config.yml has a top-level hosts key in any YAML form: gh 2.106.1 read the login of each form below, and read
        an empty or a null hosts, or one of another host alone, as no login for github.com, which leaves gh to the
        keyring. The doctor's check fails then. A config.yml that names hosts, or holds a backslash, anywhere but in a
        top-level key runs as before."""
        check = self.doctor_gh_auth_check()
        _ = self.gh(["auth", "status"], self.agent)
        config = self.xdg / "gh-agent" / "config.yml"
        self.assertTrue(os.path.lexists(config), "the shim did not make the agent config where this test reads it")
        person_token = "gho_fake-token-of-a-person-for-this-test"
        login = f"{{github.com: {{user: some-person-login, oauth_token: {person_token}}}}}"
        block = f'version: "1"\nhosts:\n    github.com:\n        user: some-person-login\n        oauth_token: {person_token}\n'
        for name, text in (
            ("a hosts mapping", block.encode()),
            ("an escaped key", block.replace("hosts:", '"\\x68osts":').encode()),
            ("a quoted key", block.replace("hosts:", "'hosts':").encode()),
            ("an explicit key", f'version: "1"\n? hosts\n: {login}\n'.encode()),
            ("flow style", f'{{version: "1", hosts: {login}}}\n'.encode()),
            ("UTF-16 with a byte order mark", block.encode("utf-16")),
            ("another host alone", f'version: "1"\nhosts:\n    ghe.example.test:\n        oauth_token: {person_token}\n'.encode()),
            ("an empty hosts", b'version: "1"\nhosts: {}\n'),
            ("a null hosts", b'version: "1"\nhosts:\n'),
        ):
            config.unlink()
            _ = config.write_bytes(text)
            for argv in (READ, ["auth", "status"], ["--version"]):
                with self.subTest(config=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, self.agent)
                    self.refused_before_gh(result, f"{config} has a hosts entry")
                    self.assertNotIn(person_token, result.stdout + result.stderr)
                    self.assertNotIn(PLACEHOLDER_ACCOUNT, result.stdout + result.stderr)
                    self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)), ([], []))
            with self.subTest(config=name, check="doctor"):
                self.assertIn("FAIL gh auth status shows a login", self.run_doctor_check(check, self.agent))
        for name, text in (
            ("hosts named in a comment and in nested keys",
             b'version: "1"\n# gh keeps its logins in hosts.yml\naliases:\n    hosts: api meta\n    hostsinfo: api meta\n'),
            ("a top-level key that starts with hosts", b'version: "1"\nhosts_note: kept in hosts.yml\n'),
            ("a backslash in a value", b'version: "1"\neditor: "vim -c \\"set nowrap\\""\n'),
            ("no config", b""),
        ):
            config.unlink()
            _ = config.write_bytes(text)
            with self.subTest(control=name, argv=READ):
                self.forget_the_calls()
                result = self.gh(READ, self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
            with self.subTest(control=name, argv="auth status"):
                result = self.gh(["auth", "status"], self.agent)
                self.assertIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
                self.assertIn("ok gh auth: no user login", self.run_doctor_check(check, self.agent))

    def test_a_gh_auth_refusal_replays_no_argument_value(self) -> None:
        """An agent's gh auth call other than status and git-credential is refused, and the refusal named the call's
        second word, which can be an option's value: gh auth --repo=https://user:<secret>@github.com/a/b status printed
        the secret. No part of stderr or stdout replays such a value now. The last case, whose value is not the second
        word, is the control: it was refused without the value before the fix too."""
        canary = "caller-secret-value"
        for argv in (
            ["auth", f"--repo=https://user:{canary}@github.com/a/b", "status"],
            ["auth", f"--hostname={canary}", "token"],
            ["auth", "token", "--hostname", canary],
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.assertNotIn(canary, result.stdout + result.stderr)
                self.refused_before_gh(result, "the user's own GitHub login (gh's hosts.yml and keyring)")

    def test_an_agents_call_with_an_option_ahead_of_its_command_words_is_refused(self) -> None:
        """gh finds its command words past the options ahead of them, but shims/gh's rules and the pinned knives read
        the first word: gh --help=false auth status went out on the placeholder login, gh --help=false auth token and
        gh --help=false auth git-credential get, with GH_REPO naming a covered owner, printed or returned that owner's
        installation token (for a request of an uncovered owner, too), and knives 7.9.1 read no endpoint in gh -X GET
        api repos/<owner>/<repo>. Such a call is refused where it brings no token of its own, and, for gh auth, with
        a caller's token too; the refusal says to put the options after the command words, and replays no argument
        value. A command gh answers itself runs, and so does the same read with its options after api, on the read
        token, and a caller's own call with an option first that is not gh auth."""
        url = "https://api.github.com/repos/colbymchenry/codegraph/pulls/4020"
        covered = {**self.agent, "GH_REPO": "sjawhar/dotfiles"}
        request = "protocol=https\nhost=github.com\npath=colbymchenry/codegraph.git\n\n"
        for argv, env, stdin in (
            (["--help=false", "auth", "status"], self.agent, ""),
            (["--help=false", "auth", "token"], covered, ""),
            (["--help=false", "auth", "git-credential", "get"], covered, request),
            (["-X", "GET", "api", "repos/colbymchenry/codegraph"], self.agent, ""),
            (["--help=false", "api", url], self.agent, ""),
            (["-X", "GET", "api", url], self.agent, ""),
            (["-f", "a=1", "api", url], self.agent, ""),
            (["--repo=https://user:caller-secret-value@github.com/a/b", "pr", "list"], self.agent, ""),
            (["--", "api", "repos/colbymchenry/codegraph"], self.agent, ""),
            (["--help=false", "auth", "token"], {**covered, "GH_TOKEN": "caller-token"}, ""),
            (["-R", "colbymchenry/codegraph", "auth", "setup-git"], {**self.agent, "GITHUB_TOKEN": "caller-token"}, ""),
        ):
            with self.subTest(argv=argv, token="GH_TOKEN" in env or "GITHUB_TOKEN" in env):
                self.forget_the_calls()
                result = self.gh(argv, env, stdin)
                self.refused_before_gh(result, "an option comes ahead of gh's command words")
                self.assertIn("REFUSED: `gh …`", result.stderr)
                self.assertIn("put the options after the command words", result.stderr)
                self.assertNotIn("colbymchenry", result.stderr)
                self.assertNotIn("caller-secret-value", result.stderr)
                self.assertEqual(self.calls(self.client_log), [])
        after = ["api", "-X", "GET", "repos/colbymchenry/codegraph"]
        self.forget_the_calls()
        result = self.gh(after, self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(after)}"])
        for argv in (["--version"], ["-h"], ["--help"]):
            with self.subTest(local=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([line.partition(" args=")[2] for line in self.calls(self.gh_log)], [" ".join(argv)])
        own = ["-X", "GET", "api", "repos/o/r"]
        self.forget_the_calls()
        result = self.gh(own, {**self.agent, "GH_TOKEN": "caller-token"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line.partition(" public_read=1 args=")[::2] for line in self.calls(self.gh_log)],
                         [("token=caller-token", " ".join(own))])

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
