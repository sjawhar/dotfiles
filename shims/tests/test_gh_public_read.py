#!/usr/bin/env python3
"""An agent's gh read of a repository whose owner the App does not cover goes out on the public-read token
(shims/gh-app-token, GH_APP_TOKEN_PUBLIC_READ): shims/gh sets the variable for an agent's call, knives gh asks
gh-app-token for the target's token as git does, and gh-app-token answers with the read-only token of the shipped
agent profile's public-read-repo. shims/gh, knives and gh-app-token are the real ones in real processes, and
~/.gitconfig includes the repository's own .gitconfig. The broker client (agent-secrets) and the secrets store
(secrets) are the stubs test_gh_app_token uses: the owner-wide release covers sjawhar and trajectory-labs-pbc, and the
read profile's release covers sjawhar. The gh that knives runs records the token it was handed, and GITHUB_TOKEN
where the call carries one. A person's call, and git's own credential request through shims/gh, do not set the
variable; for an agent, the shim hands git's request to gh-app-token before it reads gh's config, so that no refusal of
its own sends git on to the next helper.

No agent call reaches GitHub on the placeholder login of its gh (scripts/gh-agent-config), which GitHub answers with
401, where shims/gh can tell: a call knives does not route to a token is refused before gh runs; so is a call that
runs through knives, a help or version call too, whose credential helper list does not resolve to profile agent or is
not UTF-8 text. A call with an option ahead of its command words, and a gh api call of a full URL, go to knives as on
main. As on main, the shim has scripts/gh-agent-config write the agent config only where hosts.yml is not a file or
config.yml is missing, and leaves any hosts.yml it finds as it is; the generator writes none over the person's gh config
or into a directory. Every agent call is refused where there is still no hosts.yml file, or where the agent config's
config.yml has a hosts entry, whose logins gh reads in place of those of hosts.yml, or, in a file that names hosts or
holds a backslash or a NUL byte, a YAML anchor, alias or complex key. gh gets the agent config by its physical path,
which it reads as the shim does. The shim answers gh auth status itself, naming the placeholder account, where hosts.yml
is the file scripts/gh-agent-config writes, and gh answers for any other; with a caller's token the shim runs gh with a
new private gh config directory, which holds no login and which it removes on each exit, so that gh checks the
caller's token alone.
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
    if isinstance(pin, dict):  # { version = "<pin>", os = ["linux"] }: knives releases only a Linux binary
        pin = cast(dict[str, object], pin).get("version")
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

    def test_a_persons_gh_call_runs_gh_with_its_words_and_exit_status_on_linux_and_on_macos(self) -> None:
        """A person's gh runs gh with the words it got and exits with gh's status: through knives on Linux, on gh alone
        where no knives is on PATH, and on gh alone on macOS. knives releases only a Linux binary, and mise.toml pins it
        to Linux alone, so on macOS the knives on PATH is shims/knives, which has no knives to run: there, the shim of
        main handed the call to it (here a knives past it on PATH, which records the call and exits 99). On macOS gh
        also reads its own aliases: the shim's alias expansion needs bash 4, and the /bin/bash of macOS is 3.2."""
        exiting = self.root / "exiting"
        _ = write_executable(exiting / "gh", '#!/bin/sh\nprintf "<%s>" "$@" >> "$GH_LOG"\necho >> "$GH_LOG"\nexit 3\n')
        knives_log = self.root / "knives.log"
        recorder = self.root / "recorded-knives"
        _ = write_executable(recorder / "knives", f'#!/bin/sh\necho "$*" >> "{knives_log}"\nexit 99\n')
        person = {name: value for name, value in self.agent.items() if name != "OMP_SESSION_ID"}
        argv = ["api", "repos/o/r/issues/5/comments", "-f", "body=two  words", "-f", "empty="]

        def on_path(*entries: Path) -> str:
            return os.pathsep.join(str(entry) for entry in (self.root / "bin", *entries, "/usr/bin", "/bin"))

        for name, env in (
            ("Linux with knives", {**person, "PATH": on_path(SHIMS, self.root / "knives", exiting)}),
            ("Linux without knives", {**person, "PATH": on_path(exiting)}),
            ("macOS", {**person, "OSTYPE": "darwin23", "PATH": on_path(SHIMS, recorder, exiting)}),
        ):
            with self.subTest(case=name):
                self.forget_the_calls()
                knives_log.unlink(missing_ok=True)
                result = self.gh(argv, env)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(
                    self.calls(self.gh_log), ["<api><repos/o/r/issues/5/comments><-f><body=two  words><-f><empty=>"]
                )
                self.assertEqual((self.calls(knives_log), self.calls(self.helper_log)), ([], []))
        aliases = self.xdg / "gh" / "config.yml"
        aliases.parent.mkdir(parents=True, exist_ok=True)
        _ = aliases.write_text('version: "1"\naliases:\n    recent: pr list\n    local-hello: "!echo hello"\n', encoding="utf-8")
        mac = {**person, "OSTYPE": "darwin23", "PATH": on_path(SHIMS, recorder, exiting)}
        for words in (["recent", "--limit", "7"], ["local-hello"]):
            with self.subTest(case="macOS, a gh alias", words=words):
                self.forget_the_calls()
                result = self.gh(words, mac)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(self.calls(self.gh_log), ["".join(f"<{word}>" for word in words)])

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

    def test_gits_credential_request_never_reaches_the_next_helper_whatever_gh_s_config_holds(self) -> None:
        """git asks the helpers of credential.https://github.com.helper in turn, and asks the next one where a helper
        prints neither a password nor quit=1. The shipped .gitconfig names `!gh auth git-credential`, which shims/gh
        hands to gh-app-token for an agent. A refusal of the shim's came first where the agent config's config.yml had
        a hosts entry, or held aliases that scripts/gh-expand-aliases could not read: it exited 1 with no quit=1, and
        git took the password of a helper named after the shipped one. shims/gh now hands git's request to gh-app-token
        before it reads gh's config: a covered owner gets the App's token, an uncovered one quit=1, and a caller's
        token is that token, and the next helper is never asked. The first config is the control: it holds neither.
        The hand-off once came ahead of the drop of the agent config's placeholder token, so gh-app-token took that
        token in GH_TOKEN or GITHUB_TOKEN, white space around it too, for the caller's and gave it to git as the
        password: the shim drops it first, as for its other calls."""
        placeholder = placeholder_login()[1]
        next_log = self.root / "next-helper.log"
        next_helper = write_executable(
            self.root / "next-helper",
            '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$NEXT_HELPER_LOG"\n'
            '[ "$1" = get ] && printf "username=next\\npassword=the-next-helpers-password\\n"\nexit 0\n',
        )
        with (self.home / ".gitconfig").open("a", encoding="utf-8") as gitconfig:
            _ = gitconfig.write(f'[credential "https://github.com"]\n\thelper = !{next_helper}\n')
        user_config = self.xdg / "gh" / "config.yml"
        user_config.parent.mkdir()
        env = {**self.agent, "NEXT_HELPER_LOG": str(next_log)}
        for config, text in (
            ("no hosts entry", 'version: "1"\n'),
            ("an empty hosts", 'version: "1"\nhosts: {}\n'),
            ("a login in hosts",
             'version: "1"\nhosts:\n    github.com:\n        user: some-person-login\n        oauth_token: gho_fake\n'),
            ("aliases that gh-expand-aliases cannot read", 'version: "1"\naliases: [\n'),
        ):
            _ = user_config.write_text(text, encoding="utf-8")
            for owner, own, want in (
                ("sjawhar", {}, "password=broker-token-sjawhar"),
                ("upstream", {}, ""),
                ("upstream", {"GH_TOKEN": "caller-token"}, "password=caller-token"),
                ("sjawhar", {"GH_TOKEN": placeholder}, "password=broker-token-sjawhar"),
                ("upstream", {"GH_TOKEN": placeholder}, ""),
                ("sjawhar", {"GH_TOKEN": "", "GITHUB_TOKEN": f" {placeholder}\t"}, "password=broker-token-sjawhar"),
                ("upstream", {"GITHUB_TOKEN": f"{placeholder} "}, ""),
            ):
                with self.subTest(config=config, owner=owner, own=own):
                    self.forget_the_calls()
                    next_log.unlink(missing_ok=True)
                    result = self.launch(["git", "credential", "fill"], cwd=self.root, env={**env, **own},
                                         input=f"protocol=https\nhost=github.com\npath={owner}/project.git\n\n",
                                         timeout=60)
                    self.assertEqual(self.calls(next_log), [], result.stderr)
                    self.assertEqual(self.calls(self.helper_log), ["agent get"], result.stderr)
                    if want:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(want, result.stdout.splitlines())
                    else:
                        self.assertEqual(result.returncode, 128, result.stderr)
                        self.assertNotIn("password=", result.stdout)
                        self.assertIn("no App installation for owner upstream", result.stderr)

    def test_gits_request_on_the_sessions_route_takes_no_placeholder_token_for_the_callers(self) -> None:
        """scripts/agent-session exports an include of gh-app-routes.gitconfig, after which git asks
        `!gh-app-token agent` itself, not through shims/gh. gh-app-token took the placeholder token of
        scripts/gh-agent-config in GH_TOKEN or GITHUB_TOKEN, white space around it too, for the caller's and gave it to
        git as the password, as the shim's hand-off once did. gh-app-token now skips it, as the shim drops it, and takes
        the next variable's token where there is one. The controls: a caller's own token, and no token. GIT_TRACE
        shows that git ran gh-app-token itself and no gh."""
        placeholder = placeholder_login()[1]
        routes = DOTFILES / "gh-app-routes.gitconfig"
        env = {**self.agent, "GIT_TRACE": "1", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "include.path",
               "GIT_CONFIG_VALUE_0": str(routes)}
        for owner, own, want in (
            ("sjawhar", {"GH_TOKEN": placeholder}, "password=broker-token-sjawhar"),
            ("upstream", {"GH_TOKEN": placeholder}, ""),
            ("sjawhar", {"GH_TOKEN": "", "GITHUB_TOKEN": f" {placeholder}\t"}, "password=broker-token-sjawhar"),
            ("upstream", {"GITHUB_TOKEN": f"{placeholder} "}, ""),
            ("upstream", {"GH_TOKEN": placeholder, "GITHUB_TOKEN": "caller-token"}, "password=caller-token"),
            ("upstream", {"GH_TOKEN": "caller-token"}, "password=caller-token"),
            ("sjawhar", {}, "password=broker-token-sjawhar"),
            ("upstream", {}, ""),
        ):
            with self.subTest(owner=owner, own=own):
                self.forget_the_calls()
                result = self.launch(["git", "credential", "fill"], cwd=self.root, env={**env, **own},
                                     input=f"protocol=https\nhost=github.com\npath={owner}/project.git\n\n", timeout=60)
                self.assertEqual(self.calls(self.helper_log), ["agent get"], result.stderr)
                self.assertIn("gh-app-token agent", result.stderr)
                self.assertNotIn("git-credential", result.stderr)
                self.assertNotIn(placeholder, result.stdout)
                if want:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(want, result.stdout.splitlines())
                else:
                    self.assertEqual(result.returncode, 128, result.stderr)
                    self.assertNotIn("password=", result.stdout)
                    self.assertIn("no App installation for owner upstream", result.stderr)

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
        """KNIVES_GH_BYPASS, no knives on PATH, or macOS (knives releases only a Linux binary, and mise.toml pins it to
        Linux alone, so the knives on PATH there is shims/knives with nothing to run) hands the call to gh itself, which
        has only the placeholder login. A caller's own token still goes through, and so does a command gh answers itself.
        A --help, -h or --version counts as help only as the last word, after a word that is not an option, with no --
        ahead of it: an option's value (-h is --homepage in gh repo edit and gh repo create) and an operand are no help
        request, and a call such as gh pr list --draft --help is refused with the advice to run gh help <command>. gh
        auth status --help runs gh, which prints the help. The refusal names the call by gh and its first word only
        where that word is a plain command name, and replays no argument value."""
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
            ("macOS", {**self.agent, "OSTYPE": "darwin23"}, "on macOS no knives routes this call"),
        ):
            for argv, label in refused:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, env)
                    self.refused_before_gh(result, why)
                    self.assertEqual(self.calls(self.helper_log), [], "knives ran and asked gh-app-token for a token")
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

    def test_a_full_url_gh_api_call_goes_to_knives_as_on_main(self) -> None:
        """main's shim hands a gh api call of a full URL to knives. A later shim refused each full github.com URL before
        gh ran, and a review saw it refuse gh api https://api.github.com/repos/sjawhar/dotfiles in a sjawhar checkout, a
        read main runs on the right token. That refusal is removed: hardening that refuses a call main runs goes (the
        architect's rule for this change). knives 7.9.3 and later (sjawhar/knives#289) route a full URL of GitHub's API
        host by the owner in it, so a read of an owner the App does not cover runs on the public-read token, also with no
        GH_REPO and no checkout (knives 7.9.2 read no owner from the URL and refused that call). A full URL of another
        host gets no App token: knives refuses it before gh runs, also where GH_REPO names a covered owner (knives 7.9.2
        ran gh with that owner's App token in GH_TOKEN). A caller's own token still goes through."""
        url = "https://api.github.com/repos/colbymchenry/codegraph/pulls/4020"
        filled = {**self.agent, "GH_REPO": "sjawhar/github"}
        covered = {**self.agent, "GH_REPO": "sjawhar/dotfiles"}
        for argv in (
            ["api", "https://api.github.com/repos/sjawhar/dotfiles"],
            ["api", "-X", "GET", "https://api.github.com/repos/sjawhar/dotfiles", "--jq", ".full_name"],
        ):
            with self.subTest(argv=argv, route="GH_REPO names a covered owner"):
                self.forget_the_calls()
                result = self.gh(argv, covered)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("gh shim: REFUSED", result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token=broker-token-sjawhar public_read=1 args={through_knives(argv)}"])
        # gh-app-token answers a caller's GITHUB_TOKEN first, for any owner, and knives hands it to gh as GH_TOKEN. The
        # owner in the URL wins over GH_REPO's (knives 7.9.2 took GH_REPO's, here a covered owner's App token).
        for env, token in (
            ({**self.agent, "GH_TOKEN": "caller-token"}, "token=caller-token"),
            ({**self.agent, "GITHUB_TOKEN": "caller-token"}, "token=caller-token github_token=caller-token"),
            (self.agent, f"token={READ_TOKEN}"),
            (covered, f"token={READ_TOKEN}"),
        ):
            with self.subTest(target=url, token=token, gh_repo=env.get("GH_REPO")):
                self.forget_the_calls()
                result = self.gh(["api", url], env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"{token} public_read=1 args={through_knives(['api', url])}"])
        lookalike = "https://api.github.com.example.test/repos/colbymchenry/codegraph"
        for env, target in ((self.agent, lookalike), (filled, "https://api.github.com.example.test/repos/{owner}/{repo}")):
            with self.subTest(target=target, route="another host"):
                self.forget_the_calls()
                result = self.gh(["api", target], env)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertNotIn("gh shim: REFUSED", result.stderr)
                self.assertIn("knives gh: gh sends no GH_TOKEN with this call, so no App token can reach it", result.stderr)
                self.assertEqual(self.calls(self.gh_log), [])

    def test_an_agents_call_is_refused_where_the_agent_route_does_not_resolve(self) -> None:
        """knives gh mints a call's token from the first `!gh-app-token <profile>` helper that git config names for
        https://github.com/, and runs gh on the placeholder login where it finds none: an inherited include of a
        gh-app-routes.gitconfig that is not there, or a list that is not UTF-8 text, which the pinned knives cannot
        read: an earlier helper value with the byte 0xff, a code point past U+10FFFF (f4 90 80 80) or a five-byte
        sequence (f8 88 80 80 80), the last two of which iconv took as UTF-8. An earlier profile gets the call its own
        token. shims/gh reads the same list and refuses the call before knives runs unless the list is UTF-8 text that
        resolves to profile agent both first to last and after its last empty value, and it prints no helper value. A
        call gh answers itself is refused too: knives 7.9.2 minted before gh ran, and an earlier profile's helper
        handed gh its personal token for gh api repos/<owner>/<repo> --help. knives 7.9.3 and later read that list
        without GIT_CONFIG, as git's credential step does (GIT_CONFIG steers the git config command alone), and
        gh-app-token reads its gh-app.<profile>.* keys through GIT_CONFIG: the shim requires the list to resolve to
        profile agent both without GIT_CONFIG and through it. Where GIT_CONFIG names a file with the agent route and
        git's own config resolves to another profile, the shim refuses the call (with the list read through GIT_CONFIG
        alone, it let the call go, and knives 7.9.5 minted the other profile's token); where GIT_CONFIG names a file
        without the route, it refuses as on main. The controls are an inherited include of the shipped routes, the
        same earlier helper value in plain text, and one that ends in the highest code point (f4 8f bf bf): the call
        goes out on the read token, and the calls gh answers itself run gh."""
        routes = DOTFILES / "gh-app-routes.gitconfig"
        other = self.root / "other.gitconfig"
        _ = other.write_text("[user]\n\tname = other\n", encoding="utf-8")
        agent_route = self.root / "agent-route.gitconfig"
        _ = agent_route.write_text('[credential "https://github.com/"]\n\thelper =\n\thelper = !gh-app-token agent\n',
                                   encoding="utf-8")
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
        another_after_reset = inherited(("include.path", str(routes)), (helper, ""), (helper, "!gh-app-token canary-profile"))
        calls = (
            (READ, "gh api …"),
            ([*READ, "--help"], "gh api …"),
            (["pr", "view", "-R", "colbymchenry/codegraph", "--help"], "gh pr …"),
            (["--version"], "gh …"),
            (["auth", "status", "--help"], "gh auth …"),
        )
        for name, extra, config in (
            ("a missing routes file", inherited(("include.path", str(self.root / "missing" / routes.name))), shipped),
            ("GIT_CONFIG naming a file without the route", {"GIT_CONFIG": str(other)}, shipped),
            ("an earlier profile", {}, earlier),
            ("another profile after the last reset", another_after_reset, shipped),
            ("GIT_CONFIG naming a file with the agent route, over another profile after the last reset",
             {**another_after_reset, "GIT_CONFIG": str(agent_route)}, shipped),
            ("a helper value that is not UTF-8", {}, unreadable),
            ("a code point past U+10FFFF", {}, too_high),
            ("a five-byte sequence", {}, five_bytes),
        ):
            _ = gitconfig.write_bytes(config)
            for argv, label in calls:
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, {**self.agent, **extra})
                    self.assertEqual(self.calls(self.helper_log), [], "gh-app-token ran: knives minted a token")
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
        calls are routed, runs no gh, and exits 1, with knives, with KNIVES_GH_BYPASS, with no knives, on macOS and with no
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
            ("macOS", {**self.agent, "OSTYPE": "darwin23"}, "on macOS no knives routes a call"),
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

    def test_a_callers_gh_auth_status_leaves_no_private_directory_where_the_shim_stops_before_gh(self) -> None:
        """With a caller's token, shims/gh makes a new private directory as gh's config for gh auth status, and removed
        it only when gh exited: the three exits ahead of gh left it behind (no real gh, 127; knives gh entered the
        shim three times, 70; DOTFILES_GH_SHIM at its hop limit, 127). The shim now removes it on each exit. TMPDIR is
        the test's own, and empty before each call; the call with no system directory on PATH finds the tools it runs
        ahead of gh in one of the test's, and the agent config that an earlier call made."""
        _ = self.gh(["auth", "status"], self.agent)
        tools = self.root / "tools"
        tools.mkdir()
        for tool in ("mktemp", "rm"):
            found = shutil.which(tool, path="/usr/bin:/bin")
            self.assertIsNotNone(found, f"no {tool} in /usr/bin or /bin")
            (tools / tool).symlink_to(str(found))
        caller = {**self.agent, "GH_TOKEN": "caller-token", "MISE_DATA_DIR": str(self.root / "no-mise")}
        for name, env, code, said in (
            ("no real gh", {**caller, "PATH": str(tools)}, 127, "no real gh found on PATH"),
            ("knives gh entered the shim three times", {**caller, "KNIVES_GH_SHIM_DEPTH": "3"}, 70,
             "knives gh is looping through this shim"),
            ("the hop limit", {**caller, "DOTFILES_GH_SHIM": "1234 8 - ignored"}, 127,
             "already handed a call to a gh 8 times"),
        ):
            with self.subTest(exit=name):
                self.forget_the_calls()
                self.assertEqual(list(self.tmpdir.iterdir()), [])
                result = self.gh(["auth", "status"], env)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(said, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [])
                self.assertEqual(list(self.tmpdir.iterdir()), [], "the shim left gh's private config directory behind")

    def test_the_shim_writes_the_agent_hosts_yml_only_where_it_is_missing_and_leaves_any_other_as_it_is(self) -> None:
        """As on main, shims/gh has scripts/gh-agent-config write the agent config's hosts.yml only where it is not a
        file (or config.yml is missing), and leaves any hosts.yml it finds as it is: a launcher may export a
        GH_CONFIG_DIR of its own and link gh-agent to it, and a later shim that wrote any other file again replaced that
        login (astra review 9, finding 6). The read still goes out on the read token that knives hands gh. Where
        scripts/gh-agent-config refuses (a directory at hosts.yml), there is no agent hosts.yml for gh to read, and the
        call is refused with the reason."""
        _ = self.gh(["auth", "status"], self.agent)
        hosts = self.xdg / "gh-agent" / "hosts.yml"
        want = hosts.read_bytes()
        for name, text in (
            ("a login of another account", b"github.com:\n    user: launcher-login\n    oauth_token: fake-launcher-token\n"),
            ("the placeholder file with one more newline", want + b"\n"),
        ):
            with self.subTest(hosts=name):
                self.forget_the_calls()
                _ = hosts.write_bytes(text)
                inode = hosts.stat().st_ino
                result = self.gh(READ, self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
                self.assertEqual((hosts.read_bytes(), hosts.stat().st_ino), (text, inode))
        with self.subTest(hosts="no file"):
            self.forget_the_calls()
            hosts.unlink()
            result = self.gh(READ, self.agent)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
            self.assertEqual(hosts.read_bytes(), want)
        hosts.unlink()
        hosts.mkdir()
        for argv in (READ, ["auth", "status"]):
            with self.subTest(hosts="a directory", argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.refused_before_gh(result, f"{hosts.parent} has no hosts.yml")
                self.assertIn(f"{hosts} is a directory", result.stderr)
                self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)), ([], []))

    def test_scripts_gh_agent_config_writes_over_no_persons_gh_config_and_into_no_directory(self) -> None:
        """scripts/gh-agent-config writes the placeholder hosts.yml with mv -f, and shims/gh has it write one where none
        is there before an agent call (the shim leaves a hosts.yml it finds as it is, as main does). A review made the agent config a link to the person's gh config directory, or the
        person's a link to the agent's: mv replaced the person's own hosts.yml, login and all. Where hosts.yml was a
        directory, or a link to one, mv put a new file inside it on each call. scripts/gh-agent-config now writes
        nothing where the agent config is the person's gh config directory or where hosts.yml is a directory, and says
        why; shims/gh refuses the call where that leaves no hosts.yml, and no longer says to remove a directory. Where
        the agent config is a link to the person's (or the other way round), the shim leaves the login as it is; that a
        call knives does not route then reads it is a known limit (a link planted in the agent's home). The control:
        with two directories, the agent's missing file is written and the person's stays as it was."""
        agent, person, elsewhere = self.xdg / "gh-agent", self.xdg / "gh", self.root / "elsewhere"
        login = b"github.com:\n    user: some-person-login\n    oauth_token: gho_fake-person-token\n"
        settings = b'version: "1"\n'

        def directory_with_a_login(path: Path) -> Path:
            path.mkdir()
            _ = (path / "config.yml").write_bytes(settings)
            _ = (path / "hosts.yml").write_bytes(login)
            return path / "hosts.yml"

        def generate() -> subprocess.CompletedProcess[str]:
            return self.launch([str(DOTFILES / "scripts" / "gh-agent-config")], cwd=self.root, timeout=60,
                               env={"PATH": "/usr/bin:/bin", "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg)})

        for name, links in (("the agent config is a link to the person's", (agent, person)),
                            ("the person's gh config is a link to the agent's", (person, agent))):
            link, target = links
            hosts = directory_with_a_login(target)
            link.symlink_to(target)
            inode = hosts.stat().st_ino
            with self.subTest(case=name, run="scripts/gh-agent-config"):
                result = generate()
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"{agent} is the person's gh config directory {person}", result.stderr)
                self.assertEqual((hosts.read_bytes(), hosts.stat().st_ino), (login, inode))
            for argv in (READ, ["auth", "status"]):
                with self.subTest(case=name, argv=argv):
                    self.forget_the_calls()
                    _ = self.gh(argv, self.agent)
                    self.assertEqual((hosts.read_bytes(), hosts.stat().st_ino), (login, inode))
            link.unlink()
            shutil.rmtree(target)
        _ = directory_with_a_login(person)
        agent.mkdir()
        elsewhere.mkdir()
        for name, plant in (("a directory", lambda hosts: hosts.mkdir()),
                            ("a link to a directory", lambda hosts: hosts.symlink_to(elsewhere))):
            hosts = agent / "hosts.yml"
            plant(hosts)
            for argv in (READ, ["auth", "status"], READ):
                with self.subTest(hosts=name, argv=argv):
                    self.forget_the_calls()
                    result = self.gh(argv, self.agent)
                    self.refused_before_gh(result, f"{agent} has no hosts.yml")
                    self.assertIn(f"{hosts} is a directory", result.stderr)
                    self.assertNotIn("rm -r", result.stderr)
                    self.assertEqual(sorted(path.name for path in agent.iterdir()), ["hosts.yml"])
                    self.assertEqual((list(hosts.iterdir()), list(elsewhere.iterdir())), ([], []))
            if hosts.is_symlink():
                hosts.unlink()
            else:
                hosts.rmdir()
        with self.subTest(control="two directories"):
            self.forget_the_calls()
            result = self.gh(READ, self.agent)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.calls(self.gh_log), [f"token={READ_TOKEN} public_read=1 args={through_knives(READ)}"])
            self.assertTrue((agent / "hosts.yml").is_file())
            self.assertNotEqual((agent / "hosts.yml").read_bytes(), login)
            self.assertEqual((person / "hosts.yml").read_bytes(), login)

    def test_scripts_gh_agent_config_writes_over_no_login_gh_reads_as_the_persons(self) -> None:
        """gh reads the person's gh config at XDG_CONFIG_HOME/gh cleaned as text (other/link/.. is other), while a file
        read follows the link and goes up from its target. A review set XDG_CONFIG_HOME to other/link/.., the link
        pointing at .config/gh, and made the agent config a link to other/gh, where gh found the person's login:
        scripts/gh-agent-config compared the agent config with .config/gh alone, and replaced that login. Another made
        the agent config a link to a directory named gh and a newline: $(pwd -P) dropped the newline, and the generator
        replaced the login in gh beside it. scripts/gh-agent-config now writes nothing where the agent config is the
        person's gh config directory by either reading, or where its path holds a newline, which no caller that reads
        the printed path as a line keeps; shims/gh, which runs it only where a file is missing, leaves the login as it
        is too (that a call knives does not route then reads it is a known limit: it needs links planted in the agent's
        config home). It also writes nothing where a realpath
        that fails gives it no text reading (the comparison took an empty path, and the login went), or where the
        person's hosts.yml is a link to the agent's, which then holds the login. The control: the agent config a
        directory of its own under the same XDG_CONFIG_HOME, which gets the placeholder, and the person's login stays."""
        login = b"github.com:\n    user: some-person-login\n    oauth_token: gho_fake-person-token\n"
        layout = self.root / "layout"
        config, other = layout / ".config", layout / "other"
        made = self.root / "made"
        made.mkdir()

        def generate(xdg: str, first: Path | None = None) -> subprocess.CompletedProcess[str]:
            path = f"{first}:/usr/bin:/bin" if first else "/usr/bin:/bin"
            return self.launch([str(DOTFILES / "scripts" / "gh-agent-config")], cwd=self.root, timeout=60,
                               env={"PATH": path, "HOME": str(self.home), "XDG_CONFIG_HOME": xdg})

        self.assertEqual(generate(str(made)).returncode, 0)
        placeholder = (made / "gh-agent" / "hosts.yml").read_bytes()

        def person_at(path: Path, hosts: bytes = login) -> Path:
            path.mkdir(parents=True)
            _ = (path / "config.yml").write_bytes(b'version: "1"\n')
            _ = (path / "hosts.yml").write_bytes(hosts)
            return path / "hosts.yml"

        def refused(xdg: str, hosts: Path, written: bytes, why: str, first: Path | None = None) -> None:
            inode = hosts.stat().st_ino
            with self.subTest(xdg=xdg, run="scripts/gh-agent-config", first=first):
                result = generate(xdg, first)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(why, result.stderr)
                self.assertEqual((hosts.read_bytes(), hosts.stat().st_ino), (written, inode))
            env = {**self.agent, "XDG_CONFIG_HOME": xdg}
            if first:
                env["PATH"] = f"{first}{os.pathsep}{env['PATH']}"
            for argv in (READ, ["auth", "status"]):
                with self.subTest(xdg=xdg, argv=argv, first=first):
                    self.forget_the_calls()
                    _ = self.gh(argv, env)
                    self.assertEqual((hosts.read_bytes(), hosts.stat().st_ino), (written, inode))

        (config / "gh").mkdir(parents=True)
        hosts = person_at(other / "gh")
        (other / "link").symlink_to(config / "gh")
        (config / "gh-agent").symlink_to(other / "gh")
        refused(f"{other / 'link'}/..", hosts, login, "is the person's gh config directory")
        failing = self.root / "realpath-fails"
        _ = write_executable(failing / "realpath",
                             '#!/bin/sh\n[ "$1" = -ms ] && exit 42\nexec /usr/bin/env PATH=/usr/bin:/bin realpath "$@"\n')
        refused(f"{other / 'link'}/..", hosts, login, "", failing)
        (config / "gh-agent").unlink()
        _ = hosts.write_bytes(login)
        with self.subTest(control="the agent config a directory of its own"):
            result = generate(f"{other / 'link'}/..")
            self.assertEqual((result.returncode, result.stdout), (0, f"{os.path.realpath(config / 'gh-agent')}\n"),
                             result.stderr)
            self.assertEqual((config / "gh-agent" / "hosts.yml").read_bytes(), placeholder)
            self.assertEqual(hosts.read_bytes(), login)
        shutil.rmtree(layout)
        for name, written in (("a login", login), ("the placeholder login alone", placeholder)):
            hosts = person_at(config / "gh", written)
            _ = person_at(config / "gh\n", placeholder)
            (config / "gh-agent").symlink_to("gh\n")
            with self.subTest(beside=name):
                refused(str(config), hosts, written, "holds a newline")
                self.assertEqual((config / "gh\n" / "hosts.yml").read_bytes(), placeholder)
            shutil.rmtree(layout)
        agent_hosts = config / "gh-agent" / "hosts.yml"
        agent_hosts.parent.mkdir(parents=True)
        _ = agent_hosts.write_bytes(login)
        (config / "gh").mkdir()
        _ = (config / "gh" / "config.yml").write_bytes(b'version: "1"\n')
        (config / "gh" / "hosts.yml").symlink_to(agent_hosts)
        with self.subTest(beside="the person's hosts.yml a link to the agent's"):
            refused(str(config), agent_hosts, login, "is the person's own hosts.yml")
        shutil.rmtree(layout)

    def test_scripts_gh_agent_config_moves_its_file_into_no_directory_made_after_its_check(self) -> None:
        """scripts/gh-agent-config writes nothing where hosts.yml is a directory, and checks that before it writes its
        temporary file. A review made the directory, or a link to one, in that time, with a chmod that ran the real one
        first: mv -f moved the temporary file into it, and the generator exited 0. With mv -T the file goes to the path
        itself: over a link, which then is the placeholder file, and not over a directory, where mv fails and the
        generator's exit trap removes the file."""
        xdg, elsewhere = self.root / "race", self.root / "race-elsewhere"
        agent = xdg / "gh-agent"
        hook = self.root / "race-bin"
        _ = write_executable(hook / "chmod", '#!/bin/sh\n/usr/bin/env PATH=/usr/bin:/bin chmod "$@" || exit\n'
                             'case "$RACE" in dir) mkdir "$RACE_AT" ;; link) ln -s "$RACE_TO" "$RACE_AT" ;; esac\n')
        for race in ("dir", "link"):
            shutil.rmtree(xdg, ignore_errors=True)
            shutil.rmtree(elsewhere, ignore_errors=True)
            agent.mkdir(parents=True)
            elsewhere.mkdir()
            with self.subTest(race=race):
                result = self.launch([str(DOTFILES / "scripts" / "gh-agent-config")], cwd=self.root, timeout=60,
                                     env={"PATH": f"{hook}:/usr/bin:/bin", "HOME": str(self.home),
                                          "XDG_CONFIG_HOME": str(xdg), "RACE": race,
                                          "RACE_AT": str(agent / "hosts.yml"), "RACE_TO": str(elsewhere)})
                self.assertEqual([path.name for path in agent.iterdir() if path.name.startswith(".hosts.yml.")], [])
                self.assertEqual(list(elsewhere.iterdir()), [])
                hosts = agent / "hosts.yml"
                if race == "dir":
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(list(hosts.iterdir()), [])
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(hosts.is_symlink())
                    self.assertIn(PLACEHOLDER_TOKEN, hosts.read_text(encoding="utf-8"))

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
        """shims/gh answers gh auth status itself only where hosts.yml is, byte for byte, the file scripts/gh-agent-config
        writes, and its answer names the placeholder account, so the agentbox doctor's check, main's, passes. For any
        other hosts.yml (another login, the placeholder's name with another token, the placeholder with an entry gh
        config set adds) gh answers, as on main, and the shim leaves the file as it is; where there is no hosts.yml
        file (a directory) the call is refused, and the doctor's check fails. A later doctor passed only on the shim's
        own line, and a review saw it fail after gh config set git_protocol https --host github.com, where real gh
        names the placeholder's failed login, which main's check passes: the doctor's check is main's again (the
        architect's rule for this change: hardening that regresses main goes). A stub gh prints real gh's answers here:
        the placeholder's login refused, and no login, pass; a person's login alone fails."""
        check = self.doctor_gh_auth_check()
        result = self.gh(["auth", "status"], self.agent)
        self.assertIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
        self.assertIn("ok gh auth: no user login", self.run_doctor_check(check, self.agent))
        hosts = self.xdg / "gh-agent" / "hosts.yml"
        self.assertTrue(hosts.is_file(), "the shim did not write the agent config where this test reads it")
        written = hosts.read_bytes()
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
            ("the placeholder with the entry gh config set git_protocol https --host github.com adds (gh 2.106.1)",
             users + f"        {PLACEHOLDER_ACCOUNT}:\n            oauth_token: {PLACEHOLDER_TOKEN}\n            git_protocol: https\n"
             + f"    git_protocol: https\n    user: {PLACEHOLDER_ACCOUNT}\n    oauth_token: {PLACEHOLDER_TOKEN}\n"),
        ):
            with self.subTest(hosts=name):
                self.forget_the_calls()
                _ = hosts.write_text(text, encoding="utf-8")
                result = self.gh(["auth", "status"], self.agent)
                self.assertNotIn(f"Logged in to github.com account {PLACEHOLDER_ACCOUNT} (", result.stdout)
                self.assertNotIn("gh shim: REFUSED", result.stderr)
                self.assertEqual([line.partition(" args=")[2] for line in self.calls(self.gh_log)], ["auth status"])
                self.assertEqual(hosts.read_text(encoding="utf-8"), text)
        _ = hosts.write_bytes(written)
        with self.subTest(hosts="the file scripts/gh-agent-config writes, again"):
            self.assertIn("ok gh auth: no user login", self.run_doctor_check(check, self.agent))
        hosts.unlink()
        hosts.mkdir()
        with self.subTest(hosts="a directory"):
            self.forget_the_calls()
            self.refused_before_gh(self.gh(["auth", "status"], self.agent), f"{hosts.parent} has no hosts.yml")
            self.assertIn("FAIL gh auth status shows a login", self.run_doctor_check(check, self.agent))
        stub = self.root / "stub-gh"
        for name, printed, want in (
            ("real gh: the placeholder's login refused alone",
             f"github.com\n  X Failed to log in to github.com account {PLACEHOLDER_ACCOUNT} ({hosts})\n"
             + "  - Active account: true\n",
             "ok gh auth: no user login"),
            ("real gh: no login", "You are not logged into any GitHub hosts. To log in, run: gh auth login\n",
             "ok gh auth: no user login"),
            ("real gh: a person's login alone",
             f"github.com\n  \u2713 Logged in to github.com account {person} (keyring)\n  - Active account: true\n",
             "FAIL gh auth status shows a login"),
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
        keyring. The doctor's check fails then. gh took the name of an alias as the key (*hosts : with &hosts on another
        value) where PyYAML and yq read the value the alias stands for, so a review's alias key got past the check; the
        shim does not try to read anchors, aliases and complex keys as gh does, and refuses each call where config.yml
        holds one: the last case, an anchor and an alias in values, gh reads as no hosts key. A config.yml that names
        hosts, or holds a backslash, anywhere but in a top-level key runs as before."""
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
            ("an alias as the key", f'version: "1"\nfoo: &hosts benign\n*hosts : {login}\n'.encode()),
            ("an alias as an explicit key", f'version: "1"\nfoo: &hosts benign\n? *hosts\n: {login}\n'.encode()),
            ("an alias as the key in UTF-16", f'version: "1"\nfoo: &hosts benign\n*hosts : {login}\n'.encode("utf-16")),
            ("a complex key", f'version: "1"\n? [hosts]\n: {login}\n'.encode()),
            ("an anchor and an alias in values", b'version: "1"\naliases:\n    hosts: &a api meta\n    meta: *a\n'),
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

    def config_hosts_program(self) -> str:
        """The Python program that gh_shim_config_has_hosts in shims/gh runs on config.yml, as the shim holds it."""
        shim = (SHIMS / "gh").read_text(encoding="utf-8")
        body = shim.partition("\ngh_shim_config_has_hosts() {\n")[2]
        program = body.partition("/usr/bin/python3 -I -c '")[2].partition("'")[0]
        self.assertIn("import yaml", program, "shims/gh holds no program in gh_shim_config_has_hosts where this looks")
        return program

    def test_both_readers_of_config_yml_count_an_anchor_an_alias_or_a_complex_key_as_a_hosts_key(self) -> None:
        """gh_shim_config_has_hosts reads config.yml with PyYAML, else with yq, and exit status 3 alone says the file has
        no hosts key. Both read an alias as the value it stands for, and yq reads a complex key as an empty one, where
        gh 2.106.1 took an alias's name as the key: with foo: &hosts benign, *hosts : was gh's hosts key and PyYAML's
        and yq's benign. Each reader now counts a file with an anchor, an alias or a complex key as one with the key.
        The program runs here as the shim holds it, with /usr/bin/python3 -I as the shim runs it, and with -S as well,
        which hides site-packages, so that it reads with yq. The control: with no yq on PATH the -S run counts a file
        with no hosts key as one with the key, so the -S runs above read with yq."""
        program = self.config_hosts_program()
        yq = shutil.which("yq")
        if yq is None:
            self.fail("no yq on PATH: the shim reads config.yml with yq where the system python3 has no PyYAML")
        env = {"PATH": os.pathsep.join([str(Path(yq).parent), "/usr/bin", "/bin"]), "LANG": "C.UTF-8"}
        shim_reader, yq_reader = ["/usr/bin/python3", "-I", "-c", program], ["/usr/bin/python3", "-I", "-S", "-c", program]
        login = "{github.com: {user: some-person-login, oauth_token: gho_fake}}"
        for name, text, has_key in (
            ("an alias as the key", f"foo: &hosts benign\n*hosts : {login}\n", True),
            ("an alias as an explicit key", f"foo: &hosts benign\n? *hosts\n: {login}\n", True),
            ("an anchor and an alias in values", "aliases:\n    hosts: &a api meta\n    meta: *a\n", True),
            ("an anchor alone", "aliases:\n    hosts: &a api meta\n", True),
            ("a complex key", f"? [hosts]\n: {login}\n", True),
            ("a complex key in flow style", "{[a]: b, hostsinfo: c}\n", True),
            ("a hosts key", f"hosts: {login}\n", True),
            ("no hosts key", 'version: "1"\naliases:\n    hosts: api meta\n', False),
        ):
            for reader, argv in (("as the shim runs it", shim_reader), ("with yq", yq_reader)):
                with self.subTest(config=name, reader=reader):
                    result = self.launch(argv, cwd=self.root, env=env, input=text, timeout=60)
                    self.assertEqual(result.returncode != 3, has_key, f"exit {result.returncode}: {result.stderr}")
        control = self.launch(yq_reader, cwd=self.root, env={**env, "PATH": "/nonexistent"}, input='version: "1"\n',
                              timeout=60)
        self.assertNotIn(control.returncode, (0, 3), control.stderr)
        self.assertIn("yq", control.stderr)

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

    def test_an_agents_call_with_an_option_ahead_of_its_command_words_goes_to_knives_as_on_main(self) -> None:
        """gh finds its command words past the options ahead of them, and main's shim hands such a call to knives,
        which routes gh -R sjawhar/dotfiles pr view 1 to the covered owner's App token. A later shim refused every
        agent call whose first word is an option, and a review saw it refuse that read and its --repo= spelling, which
        main runs on the right token. That refusal is removed: hardening that refuses a call main runs goes (the
        architect's rule for this change). The same read with its options after api runs on the read token, commands
        gh answers itself run, and so does a caller's own call with an option first."""
        for argv in (
            ["-R", "sjawhar/dotfiles", "pr", "view", "1", "--json", "title"],
            ["--repo=sjawhar/dotfiles", "pr", "view", "1", "--json", "title"],
        ):
            with self.subTest(argv=argv):
                self.forget_the_calls()
                result = self.gh(argv, self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("gh shim: REFUSED", result.stderr)
                self.assertEqual(self.calls(self.gh_log), [f"token=broker-token-sjawhar public_read=1 args={' '.join(argv)}"])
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
        it would run with no token; a person's call does not carry it. An agent's gh auth status that the shim hands to
        knives (hosts.yml is not the file scripts/gh-agent-config writes) goes without it, also where the caller's
        environment holds it: knives 7.9.3 and later refuse gh auth status under it, and the agentbox doctor's check
        reads gh's answer. knives is a stub that records the variable."""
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
        hosts = self.xdg / "gh-agent" / "hosts.yml"
        self.assertTrue(hosts.is_file(), "the agent's call above did not write the agent config where this test reads it")
        _ = hosts.write_text("github.com:\n    git_protocol: https\n", encoding="utf-8")
        for inherited in ({}, {"KNIVES_GH_REQUIRE_TOKEN": "1"}):
            with self.subTest(caller="agent", call="gh auth status", inherited=inherited):
                knives_log.unlink(missing_ok=True)
                result = self.gh(["auth", "status"], {**self.agent, **inherited, "PATH": path, "KNIVES_LOG": str(knives_log)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(knives_log), ["unset"])


if __name__ == "__main__":
    unittest.main()
