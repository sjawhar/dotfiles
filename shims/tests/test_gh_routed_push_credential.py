#!/usr/bin/env python3
"""An agent's push takes this route in every session whose git reads the gh-app-routes include, the normal case:
scripts/agent-session and scripts/agentbox put the include in GIT_CONFIG_*, and a pod of Sami's image names it in the
gitconfig that ~/.gitconfig includes. The include empties git's helper list for https://github.com/ and names
`!gh-app-token agent`, so git runs gh-app-token itself and never reaches shims/gh. Here ~/.gitconfig includes the
repository's own .gitconfig, and the include is the repository's own gh-app-routes.gitconfig; git, shims/gh and
gh-app-token are the real ones in real processes. Only the broker client (agent-secrets) and the secrets store
(secrets) are stubs, the ones test_gh_app_token uses: the broker's release covers sjawhar and not METR, and the shipped
profile names no fallback secret, so a METR push is refused. A `gh-app-token` first on PATH records each run of the real
one before it hands over, and in a routed case a `gh` ahead of shims/gh records any call and fails it, so a routed case
also shows that git never asked gh."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Literal

from bounded_launch import BoundedTestCase, write_executable

from test_gh_app_token import BROKER_RESPONSE, CLIENT_STUB, SECRETS_STUB

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = Path(__file__).resolve().parents[2]
ROUTES = DOTFILES / "gh-app-routes.gitconfig"
SESSION = "019af3d2-6c41-7e58-a0b3-5f1d2c7e9a64"
CALLER_TOKEN = "ghs_exported_by_the_caller"
OTHER_TOKEN = "ghs_the_other_variable"
APP_TOKEN = "broker-token-sjawhar"
FALLBACK_TOKEN = "ghp_stub_upstream_token"
FALLBACK_SECRET = "FALLBACK_PAT_STUB"
GH_TRIPWIRE = '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$GH_TRIPWIRE_LOG"\nexit 1\n'
HELPER_RECORDER = '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$HELPER_LOG"\nexec "$REAL_HELPER" "$@"\n'
MINTING = "gh-app-token: minting token for profile agent (owner={}) through the broker...\n"
REFUSAL = "gh-app-token: no App installation for owner METR"
# The one line each fix writes when it answers with the caller's token; shims/gh's is the same after its prefix.
NOTICE = re.compile(r"^(gh shim|gh-app-token): github\.com credential answered with the caller's (GH_TOKEN|GITHUB_TOKEN)\b",
                    re.MULTILINE)

# How the include reaches git: "environment" as scripts/agent-session exports it, "file" as the image's gitconfig
# includes it, None for a session that lost it (an omp eval kernel), where git runs shims/gh.
Route = Literal["environment", "file"] | None
ROUTED: tuple[Route, ...] = ("environment", "file")


def request(path: str, host: str = "github.com") -> str:
    return f"protocol=https\nhost={host}\npath={path}\n\n"


def credential(path: str, password: str) -> list[str]:
    """What `git credential fill` prints for a github.com request for PATH answered with PASSWORD."""
    return ["protocol=https", "host=github.com", f"path={path}", "username=x-access-token", f"password={password}"]


def with_config(env: dict[str, str], key: str, value: str) -> dict[str, str]:
    """ENV with KEY=VALUE added to its GIT_CONFIG_* list, after every entry it holds: git reads it after every file."""
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    return {**env, "GIT_CONFIG_COUNT": str(index + 1), f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}


# A credential helper that answers every request with its own password.
SECONDARY_HELPER = "!f() { printf 'username=secondary\\npassword=secondary-stub\\n'; }; f"
NO_PERSONAL_TOKEN = "and profile agent answers with no personal token"


class RoutedPushCredential(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.secrets_log: Path
        self.client_log: Path
        self.gh_log: Path
        self.helper_log: Path
        self.agent: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        _ = write_executable(self.root / "bin" / "secrets", SECRETS_STUB)
        _ = write_executable(self.root / "bin" / "agent-secrets", CLIENT_STUB)
        _ = write_executable(self.root / "bin" / "gh-app-token", HELPER_RECORDER)
        _ = write_executable(self.root / "tripwire" / "gh", GH_TRIPWIRE)
        self.secrets_log = self.root / "secrets.log"
        self.client_log = self.root / "agent-secrets.log"
        self.gh_log = self.root / "gh.log"
        self.helper_log = self.root / "gh-app-token.log"
        secretsd_config = self.root / "secretsd" / "config.toml"
        secretsd_config.parent.mkdir()
        _ = secretsd_config.write_text('[source.dotfiles]\npath = "~/.dotfiles"\n', encoding="utf-8")
        self.agent = {
            "PATH": os.pathsep.join([str(self.root / "bin"), str(SHIMS), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "USER": "no-such-user-gh-app-token-test",
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "AGENT_SECRETS_KEY_DIR": str(self.root / "agent-secrets"),
            # The broker address comes from the private overlay, which a runner has not got: the
            # caller's value wins, and the stand-in client never dials it.
            "AGENT_SECRETS_URL": "https://broker.example.test",
            "SECRETS_STUB_LOG": str(self.secrets_log),
            "SECRETSD_CONFIG": str(secretsd_config),
            "CLIENT_STUB_LOG": str(self.client_log),
            "CLIENT_STUB_RESPONSE": BROKER_RESPONSE,
            "GH_TRIPWIRE_LOG": str(self.gh_log),
            "HELPER_LOG": str(self.helper_log),
            "REAL_HELPER": str(SHIMS / "gh-app-token"),
            "DOTFILES_DIR": str(DOTFILES),
            "OMP_SESSION_ID": SESSION,
        }

    @staticmethod
    def calls(log: Path) -> list[str]:
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def forget_the_stub_calls(self) -> None:
        for log in (self.secrets_log, self.client_log, self.gh_log, self.helper_log):
            log.unlink(missing_ok=True)

    def broker_and_secrets(self) -> tuple[list[str], list[str]]:
        return self.calls(self.client_log), self.calls(self.secrets_log)

    def environment(self, route: Route, exported: dict[str, str], *, tripwire: bool) -> dict[str, str]:
        """The session's environment, its ~/.gitconfig written for ROUTE, with EXPORTED added, and with TRIPWIRE the
        recording gh first on PATH."""
        gitconfig = f"[include]\n\tpath = {DOTFILES / '.gitconfig'}\n"
        if route == "file":
            gitconfig += f"\tpath = {ROUTES}\n"
        _ = (self.home / ".gitconfig").write_text(gitconfig, encoding="utf-8")
        env = {**self.agent, **exported}
        if tripwire:
            env["PATH"] = os.pathsep.join([str(self.root / "tripwire"), env["PATH"]])
        if route == "environment":
            env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "include.path", "GIT_CONFIG_VALUE_0": str(ROUTES)})
        return env

    def fill(self, route: Route, path: str = "METR/hawk.git", exported: dict[str, str] | None = None, *,
             host: str = "github.com", tripwire: bool | None = None,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """git itself, through the helpers ~/.gitconfig and ROUTE name, for a HOST request for PATH, with EXPORTED in
        the environment (ENV in place of the session's when given); a routed case runs with the tripwire."""
        session = self.environment(route, exported or {}, tripwire=route is not None if tripwire is None else tripwire)
        return self.launch(["git", "credential", "fill"], cwd=self.root, env={**session, **(env or {})},
                           input=request(path, host), timeout=60)

    def assert_answered(self, result: subprocess.CompletedProcess[str], path: str, password: str) -> None:
        self.assertEqual(result.returncode, 0, f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
        self.assertEqual(result.stdout.splitlines(), credential(path, password))

    def test_a_routed_fill_with_an_exported_token_returns_that_token(self) -> None:
        """A caller that exported a token chose the identity GitHub records for its push. On 2026-12-29 a session
        exported legion-implementer[bot]'s token and pushed; gh-app-token answered git with its own mint, and GitHub
        recorded the push as sjawhar-agent[bot]. The App's token for sjawhar is in the cache first, so the exported
        token also wins over a cached one."""
        self.assert_answered(self.fill("environment", "sjawhar/dotfiles.git"), "sjawhar/dotfiles.git", APP_TOKEN)
        exports = {"GH_TOKEN": {"GH_TOKEN": CALLER_TOKEN}, "GITHUB_TOKEN": {"GITHUB_TOKEN": CALLER_TOKEN},
                   "GITHUB_TOKEN after an empty GH_TOKEN": {"GH_TOKEN": "", "GITHUB_TOKEN": CALLER_TOKEN}}
        for route in ROUTED:
            for label, exported in exports.items():
                for path in ("sjawhar/dotfiles.git", "METR/hawk.git"):
                    with self.subTest(route=route, exported=label, path=path):
                        self.forget_the_stub_calls()
                        result = self.fill(route, path, exported)
                        self.assert_answered(result, path, CALLER_TOKEN)
                        self.assertEqual(self.broker_and_secrets(), ([], []))
                        self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))
                        variable = label.split()[0]
                        self.assertEqual(result.stderr, f"gh-app-token: github.com credential answered with the "
                                                         f"caller's {variable}, not an App token of this session\n")

    def test_a_routed_fill_with_nothing_exported_still_mints_as_before(self) -> None:
        """The control for the case above: with nothing exported, or each variable exported empty (gh reads an empty
        one as unset), the App answers for an owner it covers, and stderr is what it was: a line naming the profile and
        owner when the App's token is minted, nothing when it comes from the cache. None of them names the identity
        GitHub will record. An owner the App does not cover is refused: the shipped profile names no fallback secret
        (dispatch://INFRA-6812, comment 5c5e0f6e under ask 6fe4941d), so no personal token is read, from secretsd or
        the broker, and git gets no password."""
        broker = ["GITHUB_APP_SJAWHAR", "--reason", "gh-app-token sjawhar", "--", "printenv", "GITHUB_APP_SJAWHAR"]
        for route in ROUTED:
            for exported in ({}, {"GH_TOKEN": "", "GITHUB_TOKEN": ""}):
                with self.subTest(route=route, exported=exported):
                    shutil.rmtree(self.home / ".cache", ignore_errors=True)
                    self.forget_the_stub_calls()
                    cold = self.fill(route, "sjawhar/dotfiles.git", exported)
                    self.assert_answered(cold, "sjawhar/dotfiles.git", APP_TOKEN)
                    self.assertEqual((cold.stderr, self.calls(self.client_log)), (MINTING.format("sjawhar"), broker))
                    self.forget_the_stub_calls()
                    cached = self.fill(route, "sjawhar/dotfiles.git", exported)
                    self.assert_answered(cached, "sjawhar/dotfiles.git", APP_TOKEN)
                    self.assertEqual((cached.stderr, self.calls(self.client_log)), ("", []))
                    self.forget_the_stub_calls()
                    refused = self.fill(route, "METR/hawk.git", exported)
                    self.assertNotEqual(refused.returncode, 0, refused.stdout)
                    self.assertNotIn("password=", refused.stdout)
                    self.assertTrue(refused.stderr.startswith(MINTING.format("metr") + REFUSAL), refused.stderr)
                    self.assertEqual(self.broker_and_secrets(), (broker[:2] + ["gh-app-token metr"] + broker[3:], []))
                    self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))

    def test_gh_token_is_read_before_github_token_as_gh_reads_it(self) -> None:
        result = self.fill("environment", exported={"GH_TOKEN": CALLER_TOKEN, "GITHUB_TOKEN": OTHER_TOKEN})
        self.assert_answered(result, "METR/hawk.git", CALLER_TOKEN)
        self.assertEqual(NOTICE.findall(result.stderr), [("gh-app-token", "GH_TOKEN")])

    def test_the_tripwire_records_a_fill_that_reaches_gh(self) -> None:
        """The control for the routed cases' empty gh log: with the include gone, git runs `!gh auth git-credential`,
        and the tripwire records it."""
        result = self.fill(None, exported={"GH_TOKEN": CALLER_TOKEN}, tripwire=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(self.gh_log), ["auth git-credential get"])

    def test_the_scope_is_the_host_not_the_repository(self) -> None:
        """The exported token answers every github.com repository, as gh answers it: the helper cannot know which
        repositories a caller's token reaches, and GitHub refuses a push the token does not allow (403)."""
        paths = ("METR/hawk.git", "sjawhar/dotfiles.git", "example-org/other-repo.git")
        routes: tuple[Route, ...] = (*ROUTED, None)
        for route in routes:
            for path in paths:
                with self.subTest(route=route, path=path):
                    self.forget_the_stub_calls()
                    result = self.fill(route, path, {"GH_TOKEN": CALLER_TOKEN})
                    self.assert_answered(result, path, CALLER_TOKEN)
                    self.assertEqual(self.broker_and_secrets(), ([], []))
                    self.assertEqual(len(NOTICE.findall(result.stderr)), 1, result.stderr)

    def test_a_refused_owner_mints_nothing_and_still_gets_the_callers_own_token(self) -> None:
        """A deliberate asymmetry, decided for this repository on 2026-12-29. `refuse-owner` guards the App's own
        identity: this machine must not mint for that owner, and it still does not. A token the caller exported is
        not that identity, and refusing it here would not take the access away - the same caller reaches the same
        owner through real gh, which reads no `refuse-owner` - it would only make the routes disagree. Both halves
        are pinned here: let the mint through, or stop the caller's token, and this fails."""
        owner = "trajectory-labs-pbc"
        (self.home / ".config" / "git").mkdir(parents=True)
        _ = (self.home / ".config" / "git" / "config").write_text(
            f'[gh-app "agent"]\n\trefuse-owner = {owner}\n', encoding="utf-8")
        routes: tuple[Route, ...] = (*ROUTED, None)
        for route in routes:
            with self.subTest(route=route, exported=False):
                self.forget_the_stub_calls()
                refused = self.fill(route, f"{owner}/agent-c.git")
                self.assertNotEqual(refused.returncode, 0, refused.stdout)
                self.assertNotIn("password=", refused.stdout)
                self.assertIn("refuse-owner", refused.stderr)
                self.assertEqual(self.broker_and_secrets(), ([], []))
            with self.subTest(route=route, exported=True):
                self.forget_the_stub_calls()
                answered = self.fill(route, f"{owner}/agent-c.git", {"GH_TOKEN": CALLER_TOKEN})
                self.assert_answered(answered, f"{owner}/agent-c.git", CALLER_TOKEN)
                self.assertNotIn("refuse-owner", answered.stderr)
                self.assertEqual(len(NOTICE.findall(answered.stderr)), 1, answered.stderr)
                self.assertEqual(self.broker_and_secrets(), ([], []))

    def test_the_exported_token_goes_to_github_com_alone(self) -> None:
        """No other host gets it. gh-app-token answers no other host, with a token exported or not, and git sends
        gist.github.com to the gh shim on every route (the include names github.com alone), which gets no password
        either. store and erase answer nothing and keep nothing, whatever git sends them."""
        for exported in ({}, {"GH_TOKEN": CALLER_TOKEN}):
            env = {**self.agent, **exported}
            for host in ("gist.github.com", "github.com.example.net", "example.com"):
                with self.subTest(exported=exported, host=host):
                    result: subprocess.CompletedProcess[str] = self.launch(
                        ["gh-app-token", "agent", "get"], cwd=self.root, env=env, input=request("METR/hawk.git", host),
                        timeout=60)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        routes: tuple[Route, ...] = (*ROUTED, None)
        for route in routes:
            with self.subTest(route=route, host="gist.github.com through git"):
                self.forget_the_stub_calls()
                asked = self.fill(route, exported={"GH_TOKEN": CALLER_TOKEN}, host="gist.github.com", tripwire=True)
                self.assertNotEqual(asked.returncode, 0)
                self.assertEqual((self.calls(self.gh_log), self.calls(self.helper_log)),
                                 (["auth git-credential get"], []))
                self.forget_the_stub_calls()
                result = self.fill(route, exported={"GH_TOKEN": CALLER_TOKEN}, host="gist.github.com", tripwire=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("password=", result.stdout)
                self.assertEqual(NOTICE.findall(result.stderr), [])
                # The real shim hands the request on and gh-app-token declines it.
                self.assertEqual(self.calls(self.helper_log), ["agent get"])
        full = "protocol=https\nhost=github.com\npath=METR/hawk.git\nusername=x-access-token\npassword=ghs_kept\n\n"
        for verb in ("store", "erase"):
            with self.subTest(verb=verb):
                result = self.launch(["gh-app-token", "agent", verb], cwd=self.root,
                                     env={**self.agent, "GH_TOKEN": CALLER_TOKEN}, input=full, timeout=60)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.broker_and_secrets(), ([], []))
        self.assertFalse((self.home / ".cache").exists(), "store or erase wrote a cache")

    def test_without_the_include_the_gh_shim_and_the_helper_answer_once_between_them(self) -> None:
        """A session that lost the include sends git to shims/gh: an agent's through its agent route, a person's on a
        machine with gh-app.host-profile through its host route. With sjawhar/dotfiles#1015 the shim answers a
        caller's token itself and never runs gh-app-token; without it, the shim hands the request to gh-app-token,
        which answers. Either way git gets one answer, the caller's token, and stderr one notice, from whichever of
        the two ran last. The machine's profile is hostprof, not agent, so the recorder's line says which of the two
        routes ran; with nothing exported the recorder sees gh-app-token run, so it can see it. Then, with nothing
        exported, the agent route's push to METR is refused, as the shipped agent profile names no fallback secret, and
        the host route's gets hostprof's own fallback secret, the generic option a machine's profile may still name."""
        _ = (self.xdg / "git").mkdir()
        _ = (self.xdg / "git" / "config").write_text("[gh-app]\n\thost-profile = hostprof\n", encoding="utf-8")
        person = {name: value for name, value in self.agent.items() if name != "OMP_SESSION_ID"}
        routes = (("agent route", self.agent, "agent", None), ("host route", person, "hostprof", FALLBACK_TOKEN))
        for label, env, profile, minted_password in routes:
            with self.subTest(route=label):
                self.forget_the_stub_calls()
                launched = {**env, **self.environment(None, {"GH_TOKEN": CALLER_TOKEN}, tripwire=False)}
                if env is person:
                    del launched["OMP_SESSION_ID"]
                _ = (self.home / ".gitconfig").write_text(
                    f"[include]\n\tpath = {DOTFILES / '.gitconfig'}\n"
                    '[gh-app "hostprof"]\n\tapp-id = 4943528\n\tbroker-secret = GITHUB_APP_SJAWHAR\n'
                    f"\tfallback-secret = {FALLBACK_SECRET}\n", encoding="utf-8")
                exported = self.launch(["git", "credential", "fill"], cwd=self.root, env=launched,
                                       input=request("METR/hawk.git"), timeout=60)
                self.assert_answered(exported, "METR/hawk.git", CALLER_TOKEN)
                self.assertEqual(self.broker_and_secrets(), ([], []))
                notices = NOTICE.findall(exported.stderr)
                self.assertEqual([variable for _, variable in notices], ["GH_TOKEN"], exported.stderr)
                answered_by = notices[0][0]
                self.assertEqual(self.calls(self.helper_log),
                                 [] if answered_by == "gh shim" else [f"{profile} get"])
                self.forget_the_stub_calls()
                del launched["GH_TOKEN"]
                minted = self.launch(["git", "credential", "fill"], cwd=self.root, env=launched,
                                     input=request("METR/hawk.git"), timeout=60)
                if minted_password is None:
                    self.assertNotEqual(minted.returncode, 0, minted.stdout)
                    self.assertNotIn("password=", minted.stdout)
                    self.assertIn(REFUSAL, minted.stderr)
                    self.assertEqual(self.calls(self.secrets_log), [])
                else:
                    self.assert_answered(minted, "METR/hawk.git", minted_password)
                    self.assertEqual(self.calls(self.secrets_log), [f"get {FALLBACK_SECRET} --value"])
                self.assertEqual(NOTICE.findall(minted.stderr), [])
                self.assertEqual(self.calls(self.helper_log), [f"{profile} get"])

    def test_a_fallback_secret_in_any_other_git_config_never_answers_an_uncovered_owner(self) -> None:
        """On 2026-12-31 a review added gh-app.agent.fallback-secret with `git config --local` in a session with the
        shipped route, and git's request for an owner the App does not cover got the personal token. The agent profile
        is the repository's own .gitconfig's, and reads no fallback secret from any git config: the request is refused,
        and no personal token is read, from secretsd or the broker. Each case first shows git sees the value there."""
        repository = self.root / "repository"
        made: subprocess.CompletedProcess[str] = self.launch(["git", "init", "-q", str(repository)], cwd=self.root,
                                                             env=self.agent, timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        made = self.launch(["git", "config", "--local", "gh-app.agent.fallback-secret", FALLBACK_SECRET],
                           cwd=repository, env=self.agent, timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        broker = ["GITHUB_APP_SJAWHAR", "--reason", "gh-app-token metr", "--", "printenv", "GITHUB_APP_SJAWHAR"]
        for route in ROUTED:
            session = self.environment(route, {}, tripwire=True)
            places = {
                "a repository's config": (session, repository),
                "GIT_CONFIG_*": (with_config(session, "gh-app.agent.fallback-secret", FALLBACK_SECRET), self.root),
            }
            for place, (env, cwd) in places.items():
                with self.subTest(route=route, place=place):
                    seen: subprocess.CompletedProcess[str] = self.launch(
                        ["git", "config", "--get", "gh-app.agent.fallback-secret"], cwd=cwd, env=env, timeout=60)
                    self.assertEqual(seen.stdout.strip(), FALLBACK_SECRET, "the control: git did not see the value")
                    shutil.rmtree(self.home / ".cache", ignore_errors=True)
                    self.forget_the_stub_calls()
                    result: subprocess.CompletedProcess[str] = self.launch(
                        ["git", "credential", "fill"], cwd=cwd, env=env, input=request("METR/hawk.git"), timeout=60)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertNotIn("password=", result.stdout)
                    self.assertIn(REFUSAL, result.stderr)
                    self.assertIn(NO_PERSONAL_TOKEN, result.stderr)
                    self.assertEqual(self.broker_and_secrets(), (broker, []))
                    self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))

    def test_no_form_of_github_com_falls_through_to_the_next_helper(self) -> None:
        """git's credential.https://github.com/ matches github.com in any case, with a trailing dot, and with an empty
        port or port 443 with leading zeros, and runs the agent helper for each. On 2026-12-31 a review put a second
        helper after the agent helper, and the agent helper declined host github.com:443 and github.com., so git took
        the second helper's password; a second review got it for github.com:0443, github.com: and github.com.:00443.
        The agent helper answers each form, so a request for an owner the App does not cover is refused there, and git
        asks no later helper. The control: for github.com:8443, which the route does not match, the second helper
        answers."""
        for route in ROUTED:
            env = with_config(self.environment(route, {}, tripwire=True), "credential.helper", SECONDARY_HELPER)
            for host in ("github.com:443", "github.com.", "GITHUB.COM.", "github.com:0443", "github.com:",
                         "github.com.:00443"):
                with self.subTest(route=route, host=host):
                    self.forget_the_stub_calls()
                    result: subprocess.CompletedProcess[str] = self.launch(
                        ["git", "credential", "fill"], cwd=self.root, env=env, input=request("METR/hawk.git", host),
                        timeout=60)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertNotIn("password=", result.stdout)
                    self.assertIn(REFUSAL, result.stderr)
                    self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))
                    self.assertEqual(self.calls(self.secrets_log), [])
            with self.subTest(route=route, host="github.com:8443"):
                self.forget_the_stub_calls()
                result = self.launch(["git", "credential", "fill"], cwd=self.root, env=env,
                                     input=request("METR/hawk.git", "github.com:8443"), timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("password=secondary-stub", result.stdout.splitlines())
                self.assertEqual(self.calls(self.helper_log), [])

    def test_a_unicode_lookalike_of_github_com_gets_nothing_from_a_helper_named_for_every_host(self) -> None:
        """The shipped route names the agent helper for https://github.com/ alone, and git does not run it for
        gıthub.com (dotless i) or gİthub.com (dotted capital I). A helper named for every host gets each request. On
        2026-12-31 a review configured the agent helper that way, and git got the App's token of the request's owner
        for the dotless-i host; a second review got it for github.com followed by U+00A0 or U+3000, which git passes on
        unchanged and the helper's str.strip() took off. The helper now answers no such host, so git gets no password;
        the helper log shows git ran it, and the broker shows nothing was minted."""
        env = with_config(self.environment("environment", {}, tripwire=True), "credential.helper", "!gh-app-token agent")
        for host in ("g\u0131thub.com", "g\u0130thub.com", "github.com\u00a0", "github.com\u3000"):
            with self.subTest(host=host):
                self.forget_the_stub_calls()
                result: subprocess.CompletedProcess[str] = self.launch(
                    ["git", "credential", "fill"], cwd=self.root, env=env, input=request("sjawhar/dotfiles.git", host),
                    timeout=60)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotIn("password=", result.stdout)
                self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))
                self.assertEqual(self.broker_and_secrets(), ([], []))
        # The control: the same configuration answers github.com itself with the App's token, from the route's helper.
        self.forget_the_stub_calls()
        result = self.launch(["git", "credential", "fill"], cwd=self.root, env=env,
                             input=request("sjawhar/dotfiles.git"), timeout=60)
        self.assert_answered(result, "sjawhar/dotfiles.git", APP_TOKEN)

    def test_a_request_with_no_path_is_refused_whatever_gh_app_owner_names(self) -> None:
        """git sends the request's path only with credential.useHttpPath on, and the path names the owner. On
        2026-12-31 a review turned it off with `git config --local` and put a second helper after the agent helper:
        git's request for an owner the App does not cover got the second helper's password, and with an inherited
        GH_APP_OWNER=sjawhar, sjawhar's owner-wide token. The agent helper refuses a request with no path, naming the
        cause, so git asks no later helper and nothing is minted, whatever GH_APP_OWNER says."""
        repository = self.root / "repository"
        made: subprocess.CompletedProcess[str] = self.launch(["git", "init", "-q", str(repository)], cwd=self.root,
                                                             env=self.agent, timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        made = self.launch(["git", "config", "--local", "credential.useHttpPath", "false"], cwd=repository,
                           env=self.agent, timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        for route in ROUTED:
            session = with_config(self.environment(route, {}, tripwire=True), "credential.helper", SECONDARY_HELPER)
            seen: subprocess.CompletedProcess[str] = self.launch(
                ["git", "config", "--get", "credential.useHttpPath"], cwd=repository, env=session, timeout=60)
            self.assertEqual(seen.stdout.strip(), "false", "the control: git does not see useHttpPath off")
            for inherited in ({}, {"GH_APP_OWNER": "sjawhar"}):
                with self.subTest(route=route, inherited=inherited):
                    self.forget_the_stub_calls()
                    result: subprocess.CompletedProcess[str] = self.launch(
                        ["git", "credential", "fill"], cwd=repository, env={**session, **inherited},
                        input=request("METR/hawk.git"), timeout=60)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertNotIn("password=", result.stdout)
                    self.assertIn("git's request names no path, so no owner: credential.useHttpPath is off",
                                  result.stderr)
                    self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (["agent get"], []))
                    self.assertEqual(self.broker_and_secrets(), ([], []))

    def test_a_repositorys_own_helper_replaces_the_agent_helper_only_where_the_routes_come_from_a_file(self) -> None:
        """git runs the helpers that its config names for the URL in the order it reads them, and an empty value
        empties the list so far. A review put an empty credential.helper and `!gh-app-token oldprofile` in a
        repository's own config, under credential.helper and under credential.https://github.com.helper (no slash),
        with the routes included from ~/.gitconfig, and plain git got that profile's answer, a personal token on that
        machine: the repository's file is read after the global one. So the agent profile's guarantee covers only a
        request that reaches the agent helper. scripts/agent-session and scripts/agentbox put the include in
        GIT_CONFIG_*, which git reads after every file: its empty value clears what the repository named, and the agent
        helper alone answers (refused here: the App does not cover METR). With the include in a file, the
        repository's helper answers in its place."""
        repository = self.root / "repository"
        made: subprocess.CompletedProcess[str] = self.launch(["git", "init", "-q", str(repository)], cwd=self.root,
                                                             env=self.agent, timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        for key in ("credential.helper", "credential.https://github.com.helper"):
            for value in ("", "!gh-app-token oldprofile"):
                made = self.launch(["git", "config", "--local", "--add", key, value], cwd=repository, env=self.agent,
                                   timeout=60)
                self.assertEqual(made.returncode, 0, made.stderr)
            cases: tuple[tuple[Route, list[str]], ...] = (("environment", ["agent get"]), ("file", ["oldprofile get"]))
            for route, want in cases:
                with self.subTest(key=key, route=route):
                    self.forget_the_stub_calls()
                    result: subprocess.CompletedProcess[str] = self.launch(
                        ["git", "credential", "fill"], cwd=repository,
                        env=self.environment(route, {}, tripwire=True), input=request("METR/hawk.git"), timeout=60)
                    self.assertNotIn("password=", result.stdout)
                    self.assertEqual((self.calls(self.helper_log), self.calls(self.gh_log)), (want, []))
            made = self.launch(["git", "config", "--local", "--unset-all", key], cwd=repository, env=self.agent,
                               timeout=60)
            self.assertEqual(made.returncode, 0, made.stderr)


if __name__ == "__main__":
    unittest.main()
