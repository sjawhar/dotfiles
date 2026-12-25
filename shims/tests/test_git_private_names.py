#!/usr/bin/env python3
"""Exercise Git and Jujutsu pushes through the dotfiles against local bare remotes."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from functools import cache
from itertools import product
from json import dumps
from pathlib import Path
from typing import override

from bounded_launch import LAUNCH_TIMEOUT, ROOT, BoundedTestCase, write_executable
from test_jj_lock_shim import real_binary, real_jj

# Every spelling of the guarded repository's URL the scanner guards.
LEGION_URLS = (
    *(f"{scheme}{owner}/legion{suffix}" for scheme, owner, suffix in
      product(("https://github.com/", "git@github.com:", "ssh://git@github.com/", "ssh://git@ssh.github.com:443/"),
              ("cybermonklabs", "sjawhar"), ("", ".git"))),
    "https://x-access-token:fixture@github.com/cybermonklabs/legion.git",
    "https://fixture@github.com/cybermonklabs/legion",
    "git@github.com:CyberMonkLabs/Legion.GIT",
    "https://github.com/cybermonklabs/legion/",
    "https://github.com/sjawhar/legion.git/",
    "ssh://github.com/cybermonklabs/legion.git",
    "ssh://fixture@github.com:22/sjawhar/legion",
    "ssh://ssh.github.com/sjawhar/legion.git",
    "git://github.com/cybermonklabs/legion.git",
    "http://github.com/sjawhar/legion",
    "HTTPS://GITHUB.COM:443/sjawhar/Legion/",
)


@cache
def tool_path() -> str:
    return os.pathsep.join([str(ROOT / "shims"), str(real_binary("git").parent),
                            str(real_jj().parent), str(real_binary("gitleaks").parent), os.defpath])


def pushes(log: Path) -> list[list[str]]:
    """The calls the git of PrivateNamesPushTest.use_git_reporting logged whose subcommand is `push`: the first
    argument that is neither a global option nor the separate value of one (-c, -C, --git-dir and the rest). The log
    must exist: the shim's version probe writes it on every push."""
    calls: list[list[str]] = []
    for line in log.read_text(encoding="utf-8").splitlines():
        words = line.split("\x1f")[:-1]
        k = 0
        while k < len(words) and words[k].startswith("-"):
            k += 2 if words[k] in ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env",
                                   "--attr-source", "--shallow-file") else 1
        if words[k:k + 1] == ["push"]:
            calls.append(words)
    return calls


class PrivateNamesPushTest(BoundedTestCase):
    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    remote: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    repo: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    rules: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        (self.home / ".dotfiles").symlink_to(ROOT, target_is_directory=True)
        (self.home / ".gitconfig").symlink_to(ROOT / ".gitconfig")
        jj_config = self.root / "jj.toml"
        _ = jj_config.write_text('[user]\nname = "Fixture"\nemail = "fixture@example.com"\n', encoding="utf-8")
        self.env = {
            "PATH": tool_path(),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.com",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.com",
            "JJ_CONFIG": str(jj_config),
            # The check is off by default (scripts/leak-check.sh, dispatch://INFRA-3905). These
            # cases are about what it does when it runs, so each names it on; its off cases are in
            # test_leak_check_off.py.
            "DOTFILES_LEAK_CHECK": "on",
        }
        self.remote = self.root / "github.com" / "cybermonklabs" / "legion.git"
        self.repo = self.root / "work"
        _ = self.ok(
            "bash", "-ec",
            'git init -q --bare "$1"\n'
            + 'git clone -q "$1" "$2"\n'
            + 'git -C "$2" remote set-url origin https://github.com/cybermonklabs/legion.git\n'
            + 'git -C "$2" remote set-url --push origin "$1"',
            "init-push-fixture", str(self.remote), str(self.repo),
        )
        self.rules = self.xdg / "gitleaks" / "private-names.toml"

    def run_command(self, *args: str, timeout: float = LAUNCH_TIMEOUT) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            list(args), cwd=self.repo if self.repo.exists() else self.root, env=self.env, text=True, timeout=timeout
        )
        return result

    def ok(self, *args: str) -> str:
        result = self.run_command(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def install_rules(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text('[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\n', encoding="utf-8")

    def commit(self, text: str, *, amend: bool = False) -> str:
        _ = (self.repo / "note").write_text(text + "\n", encoding="utf-8")
        return self.ok(
            "bash", "-ec",
            'git add note\n'
            + 'git -c commit.gpgSign=false commit -qm "Add note" "$@"\n'
            + 'git rev-parse HEAD',
            "commit-push-fixture", *(["--amend"] if amend else []),
        )

    def assert_remote_tip(self, commit: str, name: str = "main") -> None:
        self.assertEqual(self.ok("git", f"--git-dir={self.remote}", "rev-parse", f"refs/heads/{name}"), commit)

    def assert_remote_absent(self, name: str = "main") -> None:
        result = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", f"refs/heads/{name}")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))

    def test_the_registered_hook_guards_all_legion_url_forms(self) -> None:
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())
        # Probe the registered hook directly so no URL opens a network connection.
        _ = self.ok(
            "bash", "-ec",
            'rules=$1; shift\n'
            + 'for url in "$@"; do\n'
            + '    if output=$(git hook run pre-push -- origin "$url" 2>&1) ||\n'
            + '        [[ "$output" != *"no rules file at $rules"* ]]; then\n'
            + '        printf "Expected the missing-rules refusal for %s, got:\\n%s\\n" "$url" "$output" >&2\n'
            + '        exit 1\n'
            + '    fi\n'
            + 'done',
            "guarded-urls", str(self.rules), *LEGION_URLS,
        )

    def use_git_reporting(self, version: str) -> tuple[Path, Path]:
        """Put first past shims/ on PATH a git whose `--version` prints VERSION and which hands every other call to the
        real git, logging each call's arguments on a line, each ended by a unit separator. Returns that git and its
        log."""
        log = self.root / "reported-git.log"
        git = write_executable(
            self.root / "reported-git" / "git",
            '#!/bin/sh\n'
            + '{ for argument in "$@"; do printf "%s\\037" "$argument"; done; echo; } >> "$REPORTED_GIT_LOG"\n'
            + 'if [ "$1" = --version ]; then printf "%s\\n" "$REPORTED_GIT_VERSION"; exit 0; fi\n'
            + f'exec {shlex.quote(str(real_binary("git")))} "$@"\n',
        )
        self.env.update(REPORTED_GIT_LOG=str(log), REPORTED_GIT_VERSION=version,
                        PATH=os.pathsep.join([str(ROOT / "shims"), str(git.parent), *tool_path().split(os.pathsep)[1:]]))
        return git, log

    @staticmethod
    def old_git_refusal(git: Path, release: str | None) -> str:
        """The line shims/git refuses a push with when GIT, of RELEASE (None: it did not say), cannot run the check."""
        why = (f"git {release} at {git} is older than 2.54.0" if release is not None else
               f"the git at {git} does not say its release, so it may be older than 2.54.0")
        return (f"git shim: refusing this push, which may go to Legion: {why}, the first release that runs the "
                f"private-names check. Nothing was sent. To fix it, run: bash {ROOT}/installers/git.sh")

    def test_a_git_older_than_2_54_refuses_each_legion_url_before_git_pushes(self) -> None:
        _ = self.commit("clean")
        git, log = self.use_git_reporting("git version 2.53.0")
        refusal = self.old_git_refusal(git, "2.53.0")
        _ = self.ok(
            "bash", "-ec",
            'expected=$1; shift\n'
            + 'for url in "$@"; do\n'
            + '    git remote set-url --push origin "$url"\n'
            + '    for repository in origin "$url"; do\n'
            + '        output=$(git push "$repository" main 2>&1) && status=0 || status=$?\n'
            + '        if [[ $status != 1 || "$output" != "$expected" ]]; then\n'
            + '            printf "Expected exit 1 and the old-git refusal for git push %s (push URL %s), got %s:\\n%s\\n" \\\n'
            + '                "$repository" "$url" "$status" "$output" >&2\n'
            + '            exit 1\n'
            + '        fi\n'
            + '    done\n'
            + 'done',
            "old-git-legion-urls", refusal, str(self.remote), *LEGION_URLS,
        )
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))
        # Git pushes to origin by default, and to the one remote when there is no origin and nothing else names one.
        refused = self.run_command("git", "push")
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", refusal + "\n"))
        _ = self.ok("git", "remote", "rename", "origin", "publish")
        _ = self.run_command("git", "config", "--unset-all", "branch.main.remote")
        self.assertEqual(self.run_command("git", "config", "--get", "branch.main.remote").returncode, 1)
        refused = self.run_command("git", "push", "--all")
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", refusal + "\n"))
        # Beside a second remote, the branch's remote decides, also when a tag has the branch's name.
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "remote", "add", "other", str(other))
        _ = self.ok("git", "config", "branch.main.remote", "publish")
        _ = self.ok("git", "update-ref", "refs/tags/main", "HEAD")
        refused = self.run_command("git", "push")
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", refusal + "\n"))
        # remote.pushDefault outranks the branch's remote, so each refusal below comes from what the push names.
        _ = self.ok("git", "config", "remote.pushDefault", "other")
        _ = self.ok("git", "config", f"url.{self.remote}.pushInsteadOf", "upstream-alias")
        for arguments in (("push", "--repo=publish"), ("push", "--repo", "publish"),
                          ("push", "--no-verify", "--verify", "publish"), ("push", "--no-verify", "publish", "main", "--verify"),
                          ("push", "--no-verify", "--no-no-verify", "publish", "main"), ("push", "--no-verify", "--no-n", "publish"),
                          ("push", "upstream-alias", "main"),
                          # A remote of `-c` alone, which git remote get-url does not know; its push URL counts.
                          ("-c", f"remote.lg.url={self.remote}", "push", "lg", "main"),
                          ("-c", f"remote.lg.url={other}", "-c", f"remote.lg.pushurl={self.remote}", "push", "lg", "main"),
                          # An empty pushInsteadOf is a prefix of every URL.
                          ("-c", f"url.{self.remote}.pushInsteadOf=", "push", str(other), "main")):
            with self.subTest(arguments=arguments):
                refused = self.run_command("git", *arguments)
                self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", refusal + "\n"))
        # An agent's push, and one the SSH rule makes an agent's, get the one line too.
        for marker in ("AGENT_SHIM_AGENT", "1"), ("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22"):
            with self.subTest(marker=marker):
                self.env[marker[0]] = marker[1]
                refused = self.run_command("git", "push", "publish", "main")
                del self.env[marker[0]]
                self.assertEqual((refused.returncode, refused.stderr), (1, refusal + "\n"))
        self.assert_remote_absent()
        self.assertEqual(pushes(log), [])
        # A request for help pushes nothing, so it reaches git.
        for arguments in (("-h", "publish"), ("-uh", "publish"), ("publish", "-h")):
            with self.subTest(arguments=arguments):
                help_request = self.run_command("git", "push", *arguments)
                self.assertIn("usage: git push", help_request.stdout + help_request.stderr)
                self.assertNotIn("git shim:", help_request.stdout + help_request.stderr)
        # The hook may name another event after pre-push.
        _ = self.ok("git", "config", "--add", "hook.private-names.event", "pre-merge-commit")
        refused = self.run_command("git", "push", "publish", "main")
        self.assertEqual((refused.returncode, refused.stderr), (1, refusal + "\n"))
        # A last empty event unregisters the hook, so nothing is refused (git, which has no hook either, pushes);
        # pre-push named again after it registers the hook again.
        _ = self.ok("git", "config", "--add", "hook.private-names.event", "")
        _ = self.ok("git", "push", "publish", "refs/heads/main:refs/heads/main")
        self.assert_remote_tip(self.ok("git", "rev-parse", "HEAD"))
        _ = self.ok("git", "config", "--add", "hook.private-names.event", "pre-push")
        refused = self.run_command("git", "push", "publish", "main:refs/heads/again")
        self.assertEqual((refused.returncode, refused.stderr), (1, refusal + "\n"))
        self.assert_remote_absent("again")

    def test_the_old_git_floor_is_release_2_54_0(self) -> None:
        _ = self.commit("clean")
        git, _ = self.use_git_reporting("")
        for version, release in (("git version 2.43.0", "2.43.0"), ("git version 2.53.1", "2.53.1"),
                                 ("git version 2.9.5", "2.9.5"), ("git version 2.47.1.windows.1", "2.47.1.windows.1"),
                                 ("not a git version", None), ("git version 2.54garbage", None),
                                 ("git version 2.54.0-rc0", "2.54.0-rc0"), ("git version 2.54.0.rc2", "2.54.0.rc2"),
                                 ("git version 2.54.0", ""), ("git version 2.54.1.rc0", ""), ("git version 2.55.0.rc0", ""),
                                 ("git version 2.56.1", ""), ("git version 3.0.0", "")):
            with self.subTest(version=version):
                self.env["REPORTED_GIT_VERSION"] = version
                refused = self.run_command("git", "push", "origin", "main")
                self.assertEqual(refused.returncode, 1, refused.stderr)
                if release == "":
                    # The real git ran the push and the registered check, which finds no rules here.
                    self.assertNotIn("git shim:", refused.stderr)
                    self.assertIn(f"no rules file at {self.rules}", refused.stderr)
                else:
                    self.assertEqual(refused.stderr, self.old_git_refusal(git, release) + "\n")
        self.assert_remote_absent()

    def test_a_git_older_than_2_54_pushes_to_another_remote_and_with_no_verify(self) -> None:
        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "remote", "add", "other", str(other))
        _, log = self.use_git_reporting("git version 2.43.0")
        _ = self.ok("git", "push", "other", "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)
        self.assertEqual(len(pushes(log)), 1, log.read_text(encoding="utf-8"))
        _ = self.ok("git", "config", "remote.pushDefault", "other")
        tip = self.commit("clean again", amend=True)
        _ = self.ok("git", "push", "--force")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)
        # A name that looks like Legion's but that url.<base>.insteadOf sends elsewhere.
        _ = self.ok("git", "config", f"url.{other}.insteadOf", "legion-lookalike")
        _ = self.ok("git", "push", "legion-lookalike", "main:refs/heads/lookalike")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/lookalike"), tip)
        # A remote of `-c` alone whose fetch URL is Legion's and whose push URL is not.
        _ = self.ok("git", "-c", f"remote.lg.url={self.remote}", "-c", f"remote.lg.pushurl={other}",
                    "push", "lg", "main:refs/heads/crossed")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/crossed"), tip)
        # The longest pushInsteadOf prefix wins over an empty one that would send the push to Legion.
        _ = self.ok("git", "-c", f"url.{self.remote}.pushInsteadOf=", "-c", f"url.{other}.pushInsteadOf=up",
                    "push", "up", "main:refs/heads/longest")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/longest"), tip)
        # Of a `-c` remote's two URLs, only the one pushInsteadOf rewrites is a push URL.
        _ = self.ok("git", "-c", f"url.{other}.pushInsteadOf=mixed-alias", "-c", "remote.lg.url=mixed-alias",
                    "-c", f"remote.lg.url={self.remote}", "push", "lg", "main:refs/heads/mixed")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/mixed"), tip)
        self.assert_remote_absent("mixed")
        self.assert_remote_absent()
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        self.assert_remote_tip(tip)
        _ = self.commit("clean once more", amend=True)
        _ = self.ok("git", "push", "origin", "--no-verify", "--force", "main")
        self.assert_remote_tip(self.ok("git", "rev-parse", "HEAD"))

    def test_jj_with_a_git_older_than_2_54_refuses_legion_and_pushes_elsewhere(self) -> None:
        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "remote", "add", "other", str(other))
        _ = self.ok("jj", "git", "init", "--colocate")
        git, log = self.use_git_reporting("git version 2.43.0")
        refused = self.run_command("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertEqual(refused.stderr.count(self.old_git_refusal(git, "2.43.0")), 1, refused.stderr)
        self.assert_remote_absent()
        # A push jj starts that is not its own is a plain push.
        refused = self.run_command("jj", "util", "exec", "--", "git", "push", "origin", "main")
        self.assertEqual((refused.returncode, refused.stderr), (1, self.old_git_refusal(git, "2.43.0") + "\n"))
        self.assertEqual(pushes(log), [])

        _ = self.ok("jj", "git", "push", "--remote", "other", "--bookmark", "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)
        self.assertEqual(len(pushes(log)), 1, log.read_text(encoding="utf-8"))

    def test_unreadable_rules_diagnostic_does_not_echo_url_credentials(self) -> None:
        refused = self.run_command(
            "git", "hook", "run", "pre-push", "--", "origin",
            "https://fixture-user:fixture-password@gitHub.com/cybermonklabs/legion.git",
        )
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(str(self.rules), refused.stderr)
        self.assertNotIn("fixture-password", refused.stderr)

    def test_push_to_a_different_local_path_succeeds_without_rules(self) -> None:
        self.remote = self.root / "mirror" / "legion.git"
        _ = self.ok("git", "init", "--bare", str(self.remote))
        _ = self.ok("git", "remote", "set-url", "origin", str(self.remote))
        _ = self.ok("git", "config", "--unset", "remote.origin.pushurl")
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())
        tip = self.commit("clean")
        _ = self.ok("git", "push", "origin", "main")
        self.assert_remote_tip(tip)

    def test_registered_hook_does_not_scan_another_push_url(self) -> None:
        for url in ("https://notgithub.com/cybermonklabs/legion.git",
                    "https://example.invalid/github.com/cybermonklabs/legion.git",
                    "https://github.com/cybermonklabs/legion-fork.git"):
            with self.subTest(url=url):
                _ = self.ok("git", "hook", "run", "pre-push", "--", "origin", url)
        guarded = self.run_command("git", "hook", "run", "pre-push", "--", "origin", str(self.remote))
        self.assertNotEqual(guarded.returncode, 0, guarded.stdout)
        self.assertIn(str(self.rules), guarded.stderr)

    def test_git_push_by_url_does_not_trust_commits_from_another_remote(self) -> None:
        self.install_rules()
        tip = self.commit("zebracorn-fixture")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "remote", "add", "other", str(other))
        _ = self.ok("git", "push", "other", "main")
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/other/main"), tip)

        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        refused = self.run_command("git", "push", str(self.remote), "main", "main:refs/heads/another")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()
        self.assert_remote_absent("another")
        # Only the destination's live tips can show a finding is public; the other remote proves nothing.
        self.assertNotIn("already public", refused.stderr)
        self.assertEqual(self.wide_remote_queries(trace.read_text(encoding="utf-8")), 1)

    def test_a_push_by_url_exempts_a_finding_already_on_the_destination(self) -> None:
        self.install_rules()
        public = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        child = self.commit("clean child")
        pushed = self.run_command("git", "push", str(self.remote), "HEAD:refs/heads/child")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn(f"finding in {public} is already public on refs/heads/main", pushed.stderr)
        self.assert_remote_tip(child, "child")

    def test_a_push_by_url_narrows_a_large_range_with_live_tips(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        self.append_wide_history("main", 40)
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "topic", "main")
        tip = self.commit("new work")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        pushed = self.run_command("git", "push", str(self.remote), "topic")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assert_remote_tip(tip, "topic")
        events = trace.read_text(encoding="utf-8")
        self.assertEqual(self.wide_remote_queries(events), 1)
        self.assertEqual(self.patch_scan_commits(events), {tip})

    def destination_moves_ahead(self) -> str:
        """Another clone adds one commit to the destination's main, which this clone never sees."""
        other = self.root / "other"
        return self.ok(
            "bash", "-ec",
            'git clone -q "$1" "$2"\ncd "$2"\nprintf "other\\n" > other\ngit add other\n'
            + 'git -c commit.gpgSign=false commit -qm "Someone else"\ngit push -q --no-verify origin HEAD:main\n'
            + 'git rev-parse HEAD',
            "destination-ahead", str(self.remote), str(other),
        )

    def fetched_objects(self, events: str) -> int:
        """The objects the destination packed for the hook's fetch of a live tip."""
        lines = events.splitlines()
        sid = re.compile(r'"sid":"([^"]+)"')
        fetches = [match.group(1) for line in lines
                   if '"event":"start"' in line and '"fetch"' in line and '"--filter=tree:0"' in line
                   and (match := sid.search(line))]
        self.assertEqual(len(fetches), 1, "the hook did not fetch one live tip")
        wrote = re.compile(r'"sid":"' + re.escape(fetches[0]) + r'/[^"]*".*"key":"write_pack_file/wrote","value":"(\d+)"')
        written = [int(match.group(1)) for line in lines if (match := wrote.search(line))]
        self.assertEqual(len(written), 1, written)
        return written[0]

    def behind_the_live_default_branch(self) -> str:
        """41 public commits with a finding in the oldest, a destination main one commit ahead, and a
        new branch of one clean commit; returns its tip."""
        _ = self.ok("git", f"--git-dir={self.remote}", "config", "uploadpack.allowFilter", "true")
        _ = self.commit("zebracorn-fixture")
        self.append_wide_history("main", 40)
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        ahead = self.destination_moves_ahead()
        held = self.run_command("git", "cat-file", "-e", ahead)
        self.assertNotEqual(held.returncode, 0, "this clone holds the destination's newer main")
        _ = self.ok("git", "switch", "-qc", "topic", "main")
        return self.commit("clean work")

    def test_a_clone_behind_the_live_default_branch_fetches_its_tip_and_narrows(self) -> None:
        self.install_rules()
        tip = self.behind_the_live_default_branch()
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        pushed = self.run_command("git", "push", "origin", "topic")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assert_remote_tip(tip, "topic")
        events = trace.read_text(encoding="utf-8")
        self.assertEqual(self.patch_scan_commits(events), {tip})
        # The fetch reads the destination main's history and nothing else: one object per commit, no trees or blobs.
        history = int(self.ok("git", f"--git-dir={self.remote}", "rev-list", "--count", "main"))
        self.assertEqual(history, 42)
        self.assertEqual(self.fetched_objects(events), history)

    def test_a_failed_fetch_of_the_live_default_branch_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.behind_the_live_default_branch()
        ahead = self.ok("git", f"--git-dir={self.remote}", "rev-parse", "main")
        # The destination can list its branches but cannot send the newer commit.
        loose = self.remote / "objects" / ahead[:2] / ahead[2:]
        self.assertTrue(loose.is_file(), loose)
        loose.chmod(0)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn(f"could not fetch the live tip of refs/heads/main from {self.remote}", refused.stderr)
        self.assertIn("run `git fetch` of the default branch, then push again", refused.stderr)
        self.assertNotIn("is already public", refused.stderr)
        self.assert_remote_absent("topic")

    def test_several_findings_below_live_tips_take_one_walk(self) -> None:
        self.install_rules()
        findings: list[str] = []
        for n in range(3):
            findings.append(self.commit(f"zebracorn-fixture {n}"))
            _ = self.commit(f"public change {n}")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "topic")
        tip = self.commit("clean child")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        pushed = self.run_command("git", "push", "origin", "topic")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assert_remote_tip(tip, "topic")
        for commit in findings:
            self.assertIn(f"finding in {commit} is already public in the history of a live branch", pushed.stderr)
        # The finding check's walks; round thirteen ran one `rev-list --stdin -n 1` per finding.
        walk = re.compile(r'"event":"start".*,"rev-list","--stdin"(,"-n","1")?\]')
        walks = [line for line in trace.read_text(encoding="utf-8").splitlines() if walk.search(line)]
        self.assertEqual(len(walks), 1, walks)

    def test_an_unrelated_tag_in_the_live_lookup_does_not_refuse_a_clean_push(self) -> None:
        self.install_rules()
        public = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        # The lookup's branch pattern also matches this tag.
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/tags/refs/heads/unrelated", public)
        child = self.commit("clean child")
        for form, destination in (("remote", "origin"), ("url", str(self.remote))):
            with self.subTest(form=form):
                pushed = self.run_command("git", "push", destination, f"HEAD:refs/heads/child-{form}")
                self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
                self.assertIn(f"finding in {public} is already public on refs/heads/main", pushed.stderr)
                self.assert_remote_tip(child, f"child-{form}")

    def test_a_rewind_between_the_lookup_and_the_fetch_cannot_prove_a_finding_public(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", f"--git-dir={self.remote}", "config", "uploadpack.allowFilter", "true")
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        _ = self.destination_moves_ahead()
        _ = self.ok("git", "switch", "-qc", "topic")
        _ = self.commit("clean child")
        # The destination rewinds main to the public base after the hook's lookup and before its fetch.
        timeout = write_executable(
            self.root / "bin" / "timeout",
            '#!/bin/sh\n'
            + 'case " $* " in\n'
            + '  *" git fetch "*) git --git-dir="$REWIND_GIT_DIR" update-ref refs/heads/main "$REWIND_TO" || exit 70\n'
            + '                   : > "$REWIND_USED" ;;\n'
            + 'esac\n'
            + f'exec {shlex.quote(str(real_binary("timeout")))} "$@"\n',
        )
        used = self.tmpdir / "rewind-used"
        self.env.update(PATH=f"{timeout.parent}{os.pathsep}{self.env['PATH']}", REWIND_GIT_DIR=str(self.remote),
                        REWIND_TO=base, REWIND_USED=str(used))
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertTrue(used.is_file(), "the hook did not fetch")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("is already public", refused.stderr)
        self.assert_remote_absent("topic")

    def test_a_head_that_names_a_tag_keeps_the_branch_evidence(self) -> None:
        self.install_rules()
        public = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        # `git symbolic-ref` refuses to point HEAD outside refs/heads/, so write it directly.
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/tags/head-target", public)
        _ = (self.remote / "HEAD").write_text("ref: refs/tags/head-target\n", encoding="utf-8")
        child = self.commit("clean child")
        for form, destination in (("remote", "origin"), ("url", str(self.remote))):
            with self.subTest(form=form):
                pushed = self.run_command("git", "push", destination, f"HEAD:refs/heads/child-{form}")
                self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
                self.assertIn(f"finding in {public} is already public on refs/heads/main", pushed.stderr)
                self.assert_remote_tip(child, f"child-{form}")

    def test_a_detached_head_fetches_nothing(self) -> None:
        self.install_rules()
        public = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        # The destination's HEAD names no branch, only a commit this clone does not hold.
        detached = self.ok("bash", "-ec", 'tree=$(git --git-dir="$1" rev-parse "$2^{tree}")\n'
                           + 'git --git-dir="$1" commit-tree "$tree" -p "$2" -m "Detached"', "detached-head",
                           str(self.remote), public)
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "--no-deref", "HEAD", detached)
        self.assertNotEqual(self.run_command("git", "cat-file", "-e", detached).returncode, 0)
        child = self.commit("clean child")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        pushed = self.run_command("git", "push", "origin", "HEAD:refs/heads/child")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn(f"finding in {public} is already public on refs/heads/main", pushed.stderr)
        self.assert_remote_tip(child, "child")
        fetches = [line for line in trace.read_text(encoding="utf-8").splitlines()
                   if '"event":"start"' in line and '"fetch"' in line and '"--filter=tree:0"' in line]
        self.assertEqual(fetches, [])

    def test_a_failed_fetch_refuses_a_small_push_with_a_finding(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", f"--git-dir={self.remote}", "config", "uploadpack.allowFilter", "true")
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        ahead = self.destination_moves_ahead()
        _ = self.ok("git", "switch", "-qc", "topic")
        _ = self.commit("clean child")
        self.assertEqual(self.ok("git", "rev-list", "--count", "topic"), "3")
        # The destination can list its branches but cannot send the newer commit.
        loose = self.remote / "objects" / ahead[:2] / ahead[2:]
        self.assertTrue(loose.is_file(), loose)
        loose.chmod(0)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn(f"could not fetch the live tip of refs/heads/main from {self.remote}", refused.stderr)
        self.assertIn("run `git fetch` of the default branch, then push again", refused.stderr)
        self.assertNotIn("is already public", refused.stderr)
        self.assert_remote_absent("topic")

    def test_a_name_after_an_allowlisted_line_is_refused(self) -> None:
        # The allowlisted line ends with the name, so the rule's trailing boundary takes the newline
        # that a name at the start of the next line needs as its leading boundary. Gitleaks drops
        # the allowlisted match, and without an empty line between the two it never finds the next.
        self.rules.parent.mkdir()
        _ = self.rules.write_text(
            '[[rules]]\nid = "fixture-boundary"\nregex = \'[^[:alnum:]]zebracorn-fixture[^[:alnum:]]\'\n'
            + '[[rules.allowlists]]\nregexTarget = "line"\nregexes = ['
            + r"'^\n?Reviewed-by: Fixture Person of zebracorn-fixture$'"
            + "]\n",
            encoding="utf-8",
        )
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        identity = "Reviewed-by: Fixture Person of zebracorn-fixture\n"
        annotation = self.tmpdir / "annotation"
        for n, (case, text, refused) in enumerate((("combined", identity + "zebracorn-fixture line\n", True),
                                                   ("identity", identity, False),
                                                   ("name", "zebracorn-fixture line\n", True))):
            with self.subTest(case=case):
                tag = f"adjacent-{n}"
                _ = annotation.write_text(text, encoding="utf-8")
                _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "--cleanup=verbatim", "-F", str(annotation),
                            tag, base)
                pushed = self.run_command("git", "push", "origin", f"refs/tags/{tag}")
                stored = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", f"refs/tags/{tag}")
                if refused:
                    self.assertNotEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
                    self.assertIn("fixture-boundary", pushed.stdout + pushed.stderr)
                    self.assertEqual(stored.returncode, 2, stored.stderr)
                else:
                    self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
                    self.assertEqual(stored.returncode, 0, stored.stderr)

    def test_a_name_that_starts_an_edited_line_is_refused(self) -> None:
        # `gitleaks git` scans a hunk's added lines as a fragment that starts at the changed line's first
        # byte, with no newline before it, so a rule that needs a character before the name must allow `^`.
        self.rules.parent.mkdir()
        _ = self.rules.write_text(
            '[[rules]]\nid = "fixture-line-start"\nregex = \'(^|[^[:alnum:]])zebracorn-fixture\'\n',
            encoding="utf-8",
        )
        notes = self.repo / "notes"
        _ = notes.write_text("first line\nsecond line\nthird line\n", encoding="utf-8")
        _ = self.ok("git", "add", "notes")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-qm", "Add notes")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "line-start")
        _ = notes.write_text("first line\nzebracorn-fixture line\nthird line\n", encoding="utf-8")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-qam", "Edit the second line")
        self.assertEqual(self.ok("git", "diff", "--unified=0", "HEAD^", "HEAD").splitlines()[-2:],
                         ["-second line", "+zebracorn-fixture line"])
        refused = self.run_command("git", "push", "origin", "line-start")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-line-start", refused.stdout + refused.stderr)
        self.assert_remote_absent("line-start")

    def test_a_private_name_on_an_empty_directory_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        side = self.ok("bash", "-ec", 'git switch -qc side\nprintf "side\\n" > side\ngit add side\n'
                       + 'git -c commit.gpgSign=false commit -qm "Side change"\ngit rev-parse HEAD', "side-commit")
        # A tree entry for an empty directory, made with plumbing: it has no file, so no patch line shows it.
        make = ('empty=$(git mktree < /dev/null)\n'
                + 'tree=$({ git ls-tree "$1"; printf "040000 tree %s\\tzebracorn-fixture\\n" "$empty"; } | git mktree)\n'
                + 'shift\ncommit=$(git commit-tree "$tree" -m "Add a directory" "$@")\n'
                + 'git update-ref "refs/heads/$BRANCH" "$commit"\nprintf "%s\\n" "$commit"')
        for case, parents in (("plain", ["-p", base]), ("merge", ["-p", base, "-p", side])):
            with self.subTest(case=case):
                branch = f"empty-dir-{case}"
                self.env["BRANCH"] = branch
                _ = self.ok("bash", "-ec", make, "empty-directory", side if case == "merge" else base, *parents)
                del self.env["BRANCH"]
                refused = self.run_command("git", "push", "origin", branch)
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                self.assert_remote_absent(branch)

    def test_a_private_name_in_an_annotated_tag_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("public content")
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-m", "zebracorn-fixture", "v1")
        refused = self.run_command("git", "push", "origin", "refs/tags/v1")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/v1")
        self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_a_private_name_in_a_nested_tag_annotation_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("public content")
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-m", "zebracorn-fixture", "inner")
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-m", "public annotation", "outer", "inner")
        refused = self.run_command("git", "push", "origin", "refs/tags/outer")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/outer")
        self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_a_tag_on_a_blob_or_a_tree_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        blob = self.ok("bash", "-ec", 'printf "zebracorn-fixture\\n" | git hash-object -w --stdin', "blob-fixture")
        tree = self.ok("bash", "-ec", 'printf "100644 blob %s\\tcanary\\n" "$1" | git mktree', "tree-fixture", blob)
        # Lightweight tags name the object itself; the annotated one names it through a tag object.
        _ = self.ok("git", "update-ref", "refs/tags/light-blob", blob)
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-m", "Public annotation", "annotated-blob", blob)
        _ = self.ok("git", "update-ref", "refs/tags/light-tree", tree)
        for tag, kind in (("light-blob", "blob"), ("annotated-blob", "blob"), ("light-tree", "tree")):
            with self.subTest(tag=tag):
                refused = self.run_command("git", "push", "origin", f"refs/tags/{tag}")
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn(f"refs/tags/{tag} points to a {kind}, not a commit", refused.stderr)
                absent = self.run_command("git", f"--git-dir={self.remote}", "cat-file", "-e", blob)
                self.assertNotEqual(absent.returncode, 0, "the canary blob reached the remote")

    def test_a_private_name_in_a_commit_or_tag_header_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        commit = 'git -c commit.gpgSign=false commit -q --allow-empty -m "Clean message"'
        cases = {
            "author": ("refs/heads/header-author",
                       commit + ' --author="zebracorn-fixture <author@example.com>"'),
            "committer": ("refs/heads/header-committer",
                          "GIT_COMMITTER_EMAIL=zebracorn-fixture@example.com " + commit),
            "encoding": ("refs/heads/header-encoding",
                         commit.replace("git -c", "git -c i18n.commitEncoding=zebracorn-fixture -c", 1)),
            # A merge of a signed tag copies the tag, annotation included, into a mergetag header.
            "mergetag": ("refs/heads/header-mergetag",
                         'key="$TMPDIR/header-tag-key"\n'
                         + 'ssh-keygen -q -t ed25519 -N "" -f "$key"\n'
                         + 'git switch -qc header-side\n'
                         + 'git -c commit.gpgSign=false commit -q --allow-empty -m "Side change"\n'
                         + 'git -c gpg.format=ssh -c "user.signingkey=$key" tag -s -m "zebracorn-fixture" header-signed\n'
                         + 'git switch -q header-mergetag\n'
                         + 'git -c commit.gpgSign=false merge -q --no-ff -m "Clean merge" header-signed\n'
                         + 'git tag -d header-signed > /dev/null'),
            "tag name": ("refs/tags/clean-name",
                         'printf "object %s\\ntype commit\\ntag zebracorn-fixture\\n%s\\n\\nClean annotation\\n" \\\n'
                         + '    "$(git rev-parse HEAD)" "tagger Fixture <fixture@example.com> 1700000000 +0000" |\n'
                         + '    git mktag | xargs git update-ref refs/tags/clean-name'),
            "tagger": ("refs/tags/tagger-tag",
                       'GIT_COMMITTER_NAME=zebracorn-fixture'
                       + ' git -c tag.gpgSign=false tag -a -m "Clean annotation" tagger-tag'),
        }
        for field, (ref, command) in cases.items():
            with self.subTest(field=field):
                _ = self.ok("git", "switch", "-qC", f"header-{field.replace(' ', '-')}", base)
                _ = self.ok("bash", "-ec", command, f"header-{field}")
                refused = self.run_command("git", "push", "origin", f"{ref}:{ref}")
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", ref)
                self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_signed_commits_tags_and_merges_with_clean_text_push_with_their_signatures_scanned(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok(
            "bash", "-ec",
            'key="$TMPDIR/signing-key"\n'
            + 'ssh-keygen -q -t ed25519 -N "" -f "$key"\n'
            + 'sign() { git -c gpg.format=ssh -c "user.signingkey=$key" "$@"; }\n'
            + 'git switch -qc signed-side\n'
            + 'sign -c commit.gpgSign=true commit -q --allow-empty -m "Signed side"\n'
            + 'sign -c tag.gpgSign=false tag -s -m "Signed annotation" signed-tag\n'
            + 'git switch -q main\n'
            + 'sign -c commit.gpgSign=true merge -q --no-ff -m "Signed merge" signed-tag',
            "signed-history",
        )
        self.intercept_scan_command("gitleaks", '''
if [ "$1" = stdin ]; then
    input=$(mktemp "$TMPDIR/metadata-input.XXXXXX") || exit 70
    cat > "$input" || exit 70
    exec "$real" "$@" < "$input"
fi
''')
        _ = self.ok("git", "push", "origin", "main", "refs/tags/signed-tag")
        inputs = "".join(path.read_text(encoding="utf-8") for path in self.tmpdir.glob("metadata-input.*"))
        # Whole objects reach Gitleaks: the tag with its annotation and signature, the merge's
        # mergetag header with the same, and each commit's own signature header. Every line is
        # followed by an empty line.
        for kept in ("\ntag signed-tag\ntagger ", "\n\nSigned annotation\n-----BEGIN SSH SIGNATURE-----\n",
                     "\nmergetag object ", "\n \n Signed annotation\n -----BEGIN SSH SIGNATURE-----\n",
                     "\ngpgsig -----BEGIN SSH SIGNATURE-----\n", "\nauthor "):
            self.assertIn(kept.replace("\n", "\n\n"), inputs)

    def test_signature_like_annotation_lines_do_not_hide_a_private_name(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        # Ordinary annotations: a line that starts like a commit's signature header, and signature
        # openers with no closing line, at the start of a line and indented.
        annotations = {
            "gpgsig line": "Release notes\ngpgsig zebracorn-fixture\n",
            "opener": "Release notes\n-----BEGIN PGP SIGNATURE-----\nzebracorn-fixture\n",
            "indented opener": "Release notes\n -----BEGIN PGP SIGNATURE-----\nzebracorn-fixture\n",
        }
        annotation_file = self.tmpdir / "annotation"
        for n, (shape, annotation) in enumerate(annotations.items()):
            with self.subTest(shape=shape):
                _ = annotation_file.write_text(annotation, encoding="utf-8")
                tag = f"annotated-{n}"
                _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-F", str(annotation_file), tag, base)
                self.assertIn(annotation, self.ok("git", "cat-file", "tag", tag) + "\n")
                refused = self.run_command("git", "push", "origin", f"refs/tags/{tag}")
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", f"refs/tags/{tag}")
                self.assertEqual(absent.returncode, 2, absent.stderr)
        # The opener inside a signed tag, which a merge copies into its mergetag header.
        with self.subTest(shape="mergetag"):
            _ = annotation_file.write_text(annotations["opener"], encoding="utf-8")
            _ = self.ok(
                "bash", "-ec",
                'key="$TMPDIR/annotation-key"\n'
                + 'ssh-keygen -q -t ed25519 -N "" -f "$key"\n'
                + 'git switch -qc notes-side "$1"\n'
                + 'git -c commit.gpgSign=false commit -q --allow-empty -m "Side change"\n'
                + 'git -c gpg.format=ssh -c "user.signingkey=$key" tag -s -F "$2" signed-notes\n'
                + 'git switch -qc notes-merge "$1"\n'
                + 'git -c commit.gpgSign=false merge -q --no-ff -m "Clean merge" signed-notes\n'
                + 'git tag -d signed-notes > /dev/null',
                "signed-notes", base, str(annotation_file),
            )
            self.assertIn("\n -----BEGIN PGP SIGNATURE-----\n zebracorn-fixture\n",
                          self.ok("git", "cat-file", "commit", "notes-merge"))
            refused = self.run_command("git", "push", "origin", "notes-merge")
            self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
            self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
            self.assert_remote_absent("notes-merge")

    def capture_metadata_input(self) -> Path:
        """Copy each metadata input the hook gives `gitleaks stdin` to the returned path, the last one, and to a
        metadata-run.<n> file of its own, numbered in order. With FIXTURE_PROBE=yes the copy is all that happens,
        and the scan fails."""
        self.intercept_scan_command("gitleaks", '''
if [ "$1" = stdin ]; then
    cat > "$TMPDIR/metadata-input" || exit 70
    n=$(find "$TMPDIR" -maxdepth 1 -name 'metadata-run.*' | wc -l) || exit 70
    cp "$TMPDIR/metadata-input" "$TMPDIR/metadata-run.$(printf %06d "$n")" || exit 70
    [ "$FIXTURE_PROBE" != yes ] || exit 70
    exec "$real" "$@" < "$TMPDIR/metadata-input"
fi
''')
        return self.tmpdir / "metadata-input"

    def metadata_runs(self) -> list[bytes]:
        runs = [path.read_bytes() for path in sorted(self.tmpdir.glob("metadata-run.*"))]
        self.assertTrue(runs, "the hook gave gitleaks no metadata input")
        for run in runs:
            # The lead-in fills Gitleaks' first 100,000-byte read; the second read must take the rest whole,
            # with room to spare: at most a newline and 75,000 bytes of lines.
            self.assertEqual(run[:100_000], b"\n" * 100_000)
            self.assertLessEqual(len(run) - 100_000, 75_001)
        return runs

    @staticmethod
    def padding(length: int) -> str:
        """A message of exactly LENGTH bytes in lines of at most 99 bytes. Commit it with --cleanup=verbatim."""
        full, rest = divmod(length, 99)
        return ("p" * 98 + "\n") * full + ("p" * (rest - 1) + "\n" if rest else "")

    def test_a_finding_in_a_later_run_is_attributed_to_its_own_commit(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        message = self.tmpdir / "message"
        # A public parent whose 99,000-byte message fills the first run and more.
        _ = message.write_text(self.padding(99_000), encoding="utf-8")
        parent = self.ok("bash", "-ec", 'git -c commit.gpgSign=false commit -q --allow-empty --cleanup=verbatim -F "$1"\n'
                         + 'git rev-parse HEAD', "long-parent", str(message))
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "topic")
        # The child's only finding is its author line, in a later run than the parent's lines.
        child = self.ok("bash", "-ec", 'git -c commit.gpgSign=false commit -q --allow-empty -m "Clean message" '
                        + '--author="zebracorn-fixture <author@example.com>"\ngit rev-parse HEAD', "author-child")
        _ = self.capture_metadata_input()
        refused = self.run_command("git", "push", "origin", "topic")
        runs = self.metadata_runs()
        holder = [n for n, run in enumerate(runs) if b"author zebracorn-fixture" in run]
        self.assertEqual(len(holder), 1)
        self.assertGreater(holder[0], 0)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn(f"finding in {parent}", refused.stderr)
        self.assertNotIn(f"finding in {child} is already public", refused.stderr)
        self.assert_remote_absent("topic")

    def test_a_name_that_opens_a_later_run_keeps_the_character_before_it(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text('[[rules]]\nid = "fixture-boundary"\nregex = \'[^[:alnum:]]zebracorn-fixture\'\n',
                                  encoding="utf-8")
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        captured = self.capture_metadata_input()
        message = self.tmpdir / "message"
        # An empty top-level file: its name appears in no patch line, only as a path line of the metadata.
        make = ('git switch -qC topic "$1"\n: > zebracorn-fixture\ngit add zebracorn-fixture\n'
                + 'GIT_AUTHOR_DATE="1700000000 +0000" GIT_COMMITTER_DATE="1700000000 +0000" '
                + 'git -c commit.gpgSign=false commit -q --cleanup=verbatim -F "$2"')
        _ = message.write_text("p" * 1_000 + "\n", encoding="utf-8")
        _ = self.ok("bash", "-ec", make, "run-opening-name", base, str(message))
        self.env["FIXTURE_PROBE"] = "yes"
        _ = self.run_command("git", "push", "origin", "topic")
        del self.env["FIXTURE_PROBE"]
        data = captured.read_bytes()
        body = data.lstrip(b"\n")
        before = body.index(b"\nzebracorn-fixture\n") + 1
        # The path line opens the second run when the run's lines before it, with the empty lines between
        # them, leave less than its 18 bytes and one empty line of the 75,000. The message is one line, so each
        # byte of it adds two: one in the message, one in the raw commit object.
        target = 74_990 + (74_990 - before) % 2
        _ = message.write_text("p" * (1_000 + (target - before) // 2) + "\n", encoding="utf-8")
        _ = self.ok("bash", "-ec", make, "run-opening-name", base, str(message))
        for path in self.tmpdir.glob("metadata-run.*"):
            path.unlink()
        refused = self.run_command("git", "push", "origin", "topic")
        runs = self.metadata_runs()
        self.assertTrue(any(run.lstrip(b"\n").startswith(b"zebracorn-fixture\n") for run in runs[1:]),
                        [run.lstrip(b"\n")[:40] for run in runs])
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-boundary", refused.stdout + refused.stderr)
        self.assert_remote_absent("topic")

    def raw_tag(self, name: str) -> bytes:
        result: subprocess.CompletedProcess[bytes] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=False returns bytes.
            ["git", "cat-file", "tag", name], cwd=self.repo, env=self.env, text=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_a_tag_reaches_gitleaks_byte_for_byte(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text('[[rules]]\nid = "fixture-word"\nregex = \'\\bzebracorn-fixture\\b\'\n', encoding="utf-8")
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        # A NUL byte just before the name, and empty lines at the end: a Bash variable drops both.
        # The hook passes every line as it is.
        annotation = self.tmpdir / "annotation"
        _ = annotation.write_bytes(b"Release notes x\0zebracorn-fixture end\n\n\n")
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "--cleanup=verbatim", "-F", str(annotation), "verbatim", base)
        raw = self.raw_tag("verbatim")
        self.assertTrue(raw.endswith(b"\n\nRelease notes x\0zebracorn-fixture end\n\n\n"), raw)
        captured = self.capture_metadata_input()
        refused = self.run_command("git", "push", "origin", "refs/tags/verbatim")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-word", refused.stdout + refused.stderr)
        # Each line reaches gitleaks with an empty line after it.
        self.assertIn(raw.replace(b"\n", b"\n\n"), captured.read_bytes())
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/verbatim")
        self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_a_name_at_the_old_look_ahead_end_is_read_whole(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.capture_metadata_input()
        annotation = self.tmpdir / "annotation"
        make_tag = 'GIT_COMMITTER_DATE="1700000000 +0000" git -c tag.gpgSign=false tag -f -F "$1" look-ahead "$2"'
        _ = annotation.write_text("probe\n", encoding="utf-8")
        _ = self.ok("bash", "-ec", make_tag, "look-ahead-tag", str(annotation), base)
        header = self.raw_tag("look-ahead").index(b"\n\nprobe\n") + 2
        # A pushed tag starts the metadata. After the 100,000-byte lead-in in one stream, this name would
        # start at byte 224,992, where Gitleaks cuts at the end of its 25,000-byte look-ahead (the next test).
        start = 124_992
        pad = start - header
        _ = annotation.write_text(("p" * 98 + "\n") * (pad // 99) + "p" * (pad % 99) + "zebracorn-fixture\n"
                                  + ("r" * 98 + "\n") * 300, encoding="utf-8")
        _ = self.ok("bash", "-ec", make_tag, "look-ahead-tag", str(annotation), base)
        self.assertEqual(self.raw_tag("look-ahead").find(b"zebracorn-fixture"), start)
        refused = self.run_command("git", "push", "origin", "refs/tags/look-ahead")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        runs = self.metadata_runs()
        self.assertGreater(len(runs), 1)
        self.assertEqual(sum(run.count(b"zebracorn-fixture") for run in runs), 1)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/look-ahead")
        self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_gitleaks_misses_a_name_at_its_look_ahead_end(self) -> None:
        # Why the hook never lets Gitleaks cut its input: one stream with no empty line, the lead-in, then
        # 99-byte lines. Gitleaks reads to byte 200,000, looks 25,000 bytes further for an empty line, finds
        # none and cuts there. A name across byte 225,000 is missed; one before it is found.
        rules = self.tmpdir / "look-ahead.toml"
        _ = rules.write_text('[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\n', encoding="utf-8")
        for start, found in ((224_970, True), (224_992, False)):
            with self.subTest(start=start):
                body = start - 100_000
                data = (b"\n" * 100_000 + (b"p" * 99 + b"\n") * (body // 100) + b"q" * (body % 100)
                        + b"zebracorn-fixture" + (b"r" * 99 + b"\n") * 400)
                self.assertEqual(data.index(b"zebracorn-fixture"), start)
                stream = self.tmpdir / f"stream-{start}"
                _ = stream.write_bytes(data)
                result = self.run_command("bash", "-ec", 'exec gitleaks stdin --no-banner --no-color --log-level=error '
                                          + '--config="$1" --exit-code=42 < "$2"', "cut-stream", str(rules), str(stream))
                self.assertEqual(result.returncode, 42 if found else 0, result.stdout + result.stderr)

    def test_a_tag_line_of_75000_bytes_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        annotation = self.tmpdir / "annotation"
        _ = annotation.write_text("Release notes\n" + "a" * 75_000 + "\n", encoding="utf-8")
        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-F", str(annotation), "long-line", base)
        refused = self.run_command("git", "push", "origin", "refs/tags/long-line")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("a tag that refs/tags/long-line points through has a line of more than 74999 bytes",
                      refused.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/long-line")
        self.assertEqual(absent.returncode, 2, absent.stderr)

    def test_a_metadata_line_longer_than_gitleaks_can_keep_whole_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.capture_metadata_input()
        message = self.tmpdir / "message"
        # 30,000 bytes of short lines and one 74,999-byte line pass, and Gitleaks reads a name at the end of
        # such a line; a 75,000-byte line is refused, and never reaches Gitleaks.
        cases = (("short", ("a" * 99 + "\n") * 300), ("74999", "a" * 74_999 + "\n"),
                 ("named", "c" * 74_982 + "zebracorn-fixture\n"), ("75000", "b" * 75_000 + "\n"))
        for case, text in cases:
            with self.subTest(case=case):
                for path in self.tmpdir.glob("metadata-run.*"):
                    path.unlink()
                _ = message.write_text(text, encoding="utf-8")
                tip = self.ok("bash", "-ec",
                              'git switch -qC "$1" "$2"\ngit -c commit.gpgSign=false commit -q --allow-empty -F "$3"\n'
                              + 'git rev-parse HEAD', "long-message", f"long-{case}", base, str(message))
                pushed = self.run_command("git", "push", "origin", f"long-{case}")
                longest = max(len(line) for run in self.metadata_runs() for line in run.split(b"\n"))
                self.assertLessEqual(longest, 74_999)
                if case == "75000":
                    self.assertNotEqual(pushed.returncode, 0, pushed.stderr)
                    self.assertIn(f"commit {tip} has a line of more than 74999 bytes", pushed.stderr)
                    self.assert_remote_absent(f"long-{case}")
                elif case == "named":
                    self.assertNotEqual(pushed.returncode, 0, pushed.stderr)
                    self.assertIn("fixture-private-name", pushed.stdout + pushed.stderr)
                    self.assertNotIn("has a line of more than", pushed.stderr)
                    self.assert_remote_absent(f"long-{case}")
                else:
                    self.assertEqual(pushed.returncode, 0, pushed.stderr)
                    self.assert_remote_tip(tip, f"long-{case}")

    def test_a_long_line_in_a_public_commit_does_not_refuse_its_children(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        message = self.tmpdir / "message"
        commit = 'git switch -qC "$1" "$2"\ngit -c commit.gpgSign=false commit -q --allow-empty -F "$3"\ngit rev-parse HEAD'
        _ = message.write_text("a" * 75_000 + "\n", encoding="utf-8")
        public = self.ok("bash", "-ec", commit, "long-commit", "published", base, str(message))
        _ = self.ok("git", "push", "--no-verify", "origin", "published")
        _ = self.ok("git", "switch", "-qc", "child")
        child = self.commit("clean child")
        pushed = self.run_command("git", "push", "origin", "child")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn(f"finding in {public} is already public on refs/heads/published", pushed.stderr)
        self.assert_remote_tip(child, "child")
        # The same kind of commit, not yet public, is refused.
        _ = message.write_text("b" * 75_000 + "\n", encoding="utf-8")
        private = self.ok("bash", "-ec", commit, "long-commit", "unpublished", base, str(message))
        refused = self.run_command("git", "push", "origin", "unpublished")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn(f"commit {private} has a line of more than 74999 bytes", refused.stderr)
        self.assert_remote_absent("unpublished")

    def test_a_gitleaks_version_other_than_8_30_1_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("clean change")
        self.intercept_scan_command("gitleaks", 'if [ "$1" = version ]; then echo 8.31.0; exit 0; fi')
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("needs Gitleaks 8.30.1 and found 8.31.0", refused.stderr)
        self.assertIn("install gitleaks 8.30.1, then push again.", refused.stderr)
        self.assertNotIn("mise.toml", refused.stderr)
        self.assert_remote_tip(base)

    def test_a_merge_of_a_long_signed_tag_with_paragraphs_pushes(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        annotation = self.tmpdir / "annotation"
        paragraph = ("p" * 98 + "\n") * 132
        _ = annotation.write_text(paragraph + "\n" + paragraph, encoding="utf-8")
        _ = self.ok(
            "bash", "-ec",
            'key="$TMPDIR/long-tag-key"\n'
            + 'ssh-keygen -q -t ed25519 -N "" -f "$key"\n'
            + 'git switch -qc long-side "$1"\n'
            + 'git -c commit.gpgSign=false commit -q --allow-empty -m "Side change"\n'
            + 'git -c gpg.format=ssh -c "user.signingkey=$key" tag -s -F "$2" long-signed\n'
            + 'git switch -qc long-merge "$1"\n'
            + 'git -c commit.gpgSign=false merge -q --no-ff -m "Merge a long signed tag" long-signed\n'
            + 'git tag -d long-signed > /dev/null',
            "long-signed-tag", base, str(annotation),
        )
        # The merge copies the tag into its mergetag header and indents every line, the empty one too:
        # two paragraphs of 13,068 bytes, separated by a line holding one space.
        self.assertIn("\n \n p", self.ok("git", "cat-file", "commit", "long-merge"))
        pushed = self.run_command("git", "push", "origin", "long-merge")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assert_remote_tip(self.ok("git", "rev-parse", "long-merge"), "long-merge")

    def test_global_git_settings_do_not_change_the_patch_scan(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        config = self.xdg / "git" / "config"
        config.parent.mkdir()
        # log.showRoot=false hides a root commit's patch. core.bigFileThreshold=1 makes every file big,
        # which git diffs as binary unless told otherwise.
        for section, key, value in (("log", "showRoot", "false"), ("core", "bigFileThreshold", "1")):
            with self.subTest(setting=f"{section}.{key}"):
                branch = f"root-{key.lower()}"
                _ = config.write_text(f"[{section}]\n\t{key} = {value}\n", encoding="utf-8")
                _ = self.ok("bash", "-ec",
                            'git switch -q --orphan "$1"\nprintf "zebracorn-fixture\\n" > note\ngit add note\n'
                            + 'git -c commit.gpgSign=false commit -qm "Start over"', "root-commit", branch)
                refused = self.run_command("git", "push", "origin", branch)
                config.unlink()
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                self.assert_remote_absent(branch)

    def test_a_local_tracking_ref_never_excludes_a_commit_on_its_own(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        # pruned: the destination had the branch, then deleted it and collected its objects; the
        # tracking ref stays. forged: a tracking ref for the pushed branch. default: a tracking ref for
        # the default branch. Each names a commit the destination does not have.
        for size, case in product(("small", "wide"), ("pruned", "forged", "default")):
            with self.subTest(case=case, size=size):
                branch = f"{case}-{size}"
                tracking = "refs/remotes/origin/main" if case == "default" else f"refs/remotes/origin/{branch}"
                _ = self.ok("git", "switch", "-qC", branch, base)
                planted = self.commit(f"zebracorn-fixture {case} {size}")
                if case == "pruned":
                    _ = self.ok("git", "push", "--no-verify", "origin", branch)
                    _ = self.ok("bash", "-ec",
                                'git --git-dir="$1" update-ref -d "refs/heads/$2"\n'
                                + 'git --git-dir="$1" reflog expire --expire=now --all\n'
                                + 'git --git-dir="$1" gc -q --prune=now', "prune-remote", str(self.remote), branch)
                else:
                    _ = self.ok("git", "update-ref", tracking, planted)
                self.assertEqual(self.ok("git", "rev-parse", tracking), planted)
                gone = self.run_command("git", f"--git-dir={self.remote}", "cat-file", "-e", planted)
                self.assertNotEqual(gone.returncode, 0, gone.stdout)
                if size == "wide":
                    self.append_wide_history(branch, 40)
                refused = self.run_command("git", "push", "origin", branch)
                if case == "default":
                    _ = self.ok("git", "update-ref", tracking, base)
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                self.assertIn(planted, refused.stdout + refused.stderr)
                self.assert_remote_absent(branch)

    def test_an_allowlisted_identity_pushes_but_its_address_elsewhere_is_refused(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text(
            '[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\n'
            + '[[rules.allowlists]]\nregexTarget = "line"\nregexes = ['
            + r"'^\n? ?(?:author|committer|tagger) Fixture Person <person@zebracorn-fixture\.example> [0-9]+ [+-][0-9]{4}$'"
            + "]\n",
            encoding="utf-8",
        )
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        address = "person@zebracorn-fixture.example"
        person = [f"GIT_{role}_{field}={value}" for role in ("AUTHOR", "COMMITTER")
                  for field, value in (("NAME", "Fixture Person"), ("EMAIL", address))]
        with self.subTest(case="identity"):
            tip = self.ok("env", *person, "bash", "-ec",
                          'git switch -qc by-person "$1"\nprintf "clean\\n" > note\ngit add note\n'
                          + 'git -c commit.gpgSign=false commit -qm "Clean change"\n'
                          + 'git -c tag.gpgSign=false tag -a -m "Clean annotation" person-tag\ngit rev-parse HEAD',
                          "person-commit", base)
            pushed = self.run_command("git", "push", "origin", "by-person", "refs/tags/person-tag")
            self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
            self.assert_remote_tip(tip, "by-person")
        for case, script in (
            ("message", 'git -c commit.gpgSign=false commit -q --allow-empty -m "Write to $1"'),
            ("file", 'printf "%s\\n" "$1" > contact\ngit add contact\ngit -c commit.gpgSign=false commit -qm "Add contact"'),
            ("trailer", 'git -c commit.gpgSign=false commit -q --allow-empty -m "Clean subject" -m "Co-authored-by: Fixture Person <$1>"'),
        ):
            with self.subTest(case=case):
                branch = f"address-in-{case}"
                _ = self.ok("bash", "-ec", f'git switch -qC "$2" "$3"\n{script}', "address-commit", address, branch, base)
                refused = self.run_command("git", "push", "origin", branch)
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                self.assert_remote_absent(branch)

    def test_a_file_type_signature_in_pushed_text_does_not_hide_a_name(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        captured = self.capture_metadata_input()
        message = self.tmpdir / "message"

        def commit_on(branch: str, text: str) -> None:
            _ = message.write_text(text, encoding="utf-8")
            _ = self.ok("bash", "-ec", 'git switch -qC "$1" "$2"\ngit -c commit.gpgSign=false commit -q --allow-empty -F "$3"',
                        "type-commit", branch, base, str(message))

        # Where the commit message starts in the metadata input. Branch names are all 13 bytes long.
        commit_on("sniff-probe00", "Probe\n")
        self.env["FIXTURE_PROBE"] = "yes"
        _ = self.run_command("git", "push", "origin", "sniff-probe00")
        del self.env["FIXTURE_PROBE"]
        start = captured.read_bytes().find(b"Probe\n")
        self.assertGreaterEqual(start, 0)
        # Gitleaks takes "ustar" at byte 257 for a tar header and skips the whole input. Put the signature
        # there when pushed text can reach that byte; "ketchup" is the control.
        pad = max(256 - start, 0)
        for n, word in enumerate(("ketchup", "mustard"), start=1):
            with self.subTest(word=word):
                branch = f"sniff-probe{n:02d}"
                commit_on(branch, "P" * pad + f"{word}\n\nzebracorn-fixture\n")
                refused = self.run_command("git", "push", "origin", branch)
                self.assertEqual(captured.read_bytes().find(word.encode()), start + pad)
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
                self.assert_remote_absent(branch)

    def test_a_name_past_125000_bytes_of_one_added_line_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        # Minified files are one long line. `gitleaks git` reads each added hunk whole.
        _ = (self.repo / "bundle.min.js").write_text("p" * 124_992 + "zebracorn-fixture" + "p" * 5_000 + "\n",
                                                     encoding="utf-8")
        _ = self.ok("git", "add", "bundle.min.js")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-qm", "Add a bundle")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_tip(base)

    def test_a_local_replace_ref_cannot_hide_the_pushed_history(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        planted = self.commit("zebracorn-fixture")
        tip = self.commit("public tip")
        replacement = self.ok("git", "commit-tree", "HEAD^{tree}", "-p", base, "-m", "Alternate history")
        _ = self.ok("git", "replace", tip, replacement)
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stderr)
        self.assertIn(planted, refused.stderr)
        self.assert_remote_tip(base)

    def test_only_findings_in_commits_known_to_the_destination_are_exempt(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "prior")
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "-m", "zebracorn-fixture")
        public = self.ok("git", "rev-parse", "HEAD")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")

        reused = self.run_command("git", "push", "origin", "HEAD:refs/heads/reuse")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("already public on refs/heads/prior", reused.stderr)
        self.assert_remote_tip(public, "reuse")

        named = self.run_command("git", "push", "origin", "HEAD:refs/heads/zebracorn-fixture")
        self.assertNotEqual(named.returncode, 0, named.stdout + named.stderr)
        self.assertIn("fixture-private-name", named.stdout + named.stderr)
        self.assert_remote_absent("zebracorn-fixture")

        _ = self.ok("git", "-c", "tag.gpgSign=false", "tag", "-a", "-m", "zebracorn-fixture", "tagged")
        tagged = self.run_command("git", "push", "origin", "refs/tags/tagged")
        self.assertNotEqual(tagged.returncode, 0, tagged.stdout + tagged.stderr)
        self.assertIn("fixture-private-name", tagged.stdout + tagged.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/tags/tagged")
        self.assertEqual(absent.returncode, 2, absent.stderr)

        # Once the destination has dropped both branches, nothing shows the commit is public.
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/prior")
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/reuse")
        refused = self.run_command("git", "push", "origin", "HEAD:refs/heads/unproven")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent("unproven")

    def test_an_exempt_metadata_finding_does_not_hide_a_match_across_commits(self) -> None:
        self.install_rules()
        _ = self.rules.write_text(
            '[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\n'
            + '[[rules]]\nid = "fixture-crosses-commits"\n'
            + "regex = 'cross-new\\s+zebracorn-fixture cross-old|cross-old\\s+cross-new'\n",
            encoding="utf-8",
        )
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "prior")
        _ = self.commit("public change")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "-m",
                    "zebracorn-fixture cross-old")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")
        _ = self.ok("git", "switch", "-qc", "mixed")
        _ = self.commit("clean change")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "-m", "cross-new")
        refused = self.run_command("git", "push", "origin", "mixed")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-crosses-commits", refused.stdout + refused.stderr)
        self.assertIn("already public on refs/heads/prior", refused.stderr)
        self.assert_remote_absent("mixed")

    def test_a_fabricated_tracking_tip_does_not_exempt_a_finding(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main", "main:refs/heads/scratch")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "update-ref", "refs/remotes/origin/scratch", planted)
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("already public on", refused.stderr)
        self.assert_remote_tip(base)
        self.assert_remote_tip(base, "scratch")

    def test_a_stale_tracking_tip_does_not_exempt_a_finding_after_a_remote_rewrite(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "prior")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/heads/prior", base, planted)
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/origin/prior"), planted)
        self.assert_remote_tip(base, "prior")
        refused = self.run_command("git", "push", "origin", "HEAD:refs/heads/stale")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("already public on", refused.stderr)
        self.assert_remote_absent("stale")

    def test_a_finding_is_exempt_when_any_live_branch_reaches_it(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("public change")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "-m", "zebracorn-fixture")
        planted = self.ok("git", "rev-parse", "HEAD")
        _ = self.ok("git", "push", "--no-verify", "origin", "HEAD:refs/heads/aa-stale", "HEAD:refs/heads/zz-current")
        remote_only = self.ok("git", f"--git-dir={self.remote}", "-c", "commit.gpgSign=false",
                              "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Remote-only rewrite")
        absent = self.run_command("git", "--no-lazy-fetch", "cat-file", "-e", remote_only)
        self.assertNotEqual(absent.returncode, 0, absent.stdout)
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/heads/aa-stale", remote_only, planted)
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/origin/aa-stale"), planted)
        self.assert_remote_tip(remote_only, "aa-stale")

        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        reused = self.run_command("git", "push", "origin", "HEAD:refs/heads/reused")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("already public on refs/heads/zz-current", reused.stderr)
        self.assert_remote_tip(planted, "reused")
        events = trace.read_text(encoding="utf-8")
        # A new branch of two commits: both are scanned, and the finding is shown to be public.
        self.assertEqual(self.patch_scan_commits(events), {base, planted})
        self.assertEqual(self.wide_remote_queries(events), 1, "the finding needs one live lookup")

        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/reused")
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/heads/zz-current", remote_only, planted)
        refused = self.run_command("git", "push", "origin", "HEAD:refs/heads/unproven")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("already public on", refused.stderr)
        self.assert_remote_absent("unproven")

    def test_a_finding_refuses_the_push_when_its_live_tips_cannot_be_saved(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        mktemp = write_executable(
            self.root / "bin" / "mktemp",
            "#!/bin/sh\n"
            + f'scratch=$({shlex.quote(str(real_binary("mktemp")))} "$@") || exit\n'
            + 'case "$scratch" in\n'
            + '    "$TMPDIR"/private-names.*) mkdir "$scratch/live-refs" || exit ;;\n'
            + 'esac\n'
            + 'printf "%s\\n" "$scratch"\n',
        )
        self.env["PATH"] = f"{mktemp.parent}{os.pathsep}{self.env['PATH']}"

        refused = self.run_command("git", "push", "origin", "main")
        output = refused.stdout + refused.stderr
        self.assertIn("fixture-private-name", output)
        self.assertIn("live-refs", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_tip(base)

    def intercept_scan_command(self, name: str, body: str) -> None:
        wrapper = write_executable(
            self.root / "bin" / name,
            f"#!/bin/sh\nreal={shlex.quote(str(real_binary(name)))}\n{body}\nexec \"$real\" \"$@\"\n",
        )
        if not self.env["PATH"].startswith(f"{wrapper.parent}{os.pathsep}"):
            self.env["PATH"] = f"{wrapper.parent}{os.pathsep}{self.env['PATH']}"

    def test_a_patch_report_read_error_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        self.intercept_scan_command("gitleaks", '''
if [ "$1" = git ]; then
    "$real" "$@"; status=$?
    [ "$status" = 42 ] || exit "$status"
    for report in "$TMPDIR"/private-names.*/findings; do
        [ -s "$report" ] || exit 70
        rm "$report" && mkdir "$report" || exit 70
    done
    exit "$status"
fi
''')
        refused = self.run_command("git", "push", "origin", "main")
        output = refused.stdout + refused.stderr
        self.assertIn("fixture-private-name", output)
        self.assertIn("Is a directory", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_tip(base)

    def test_a_patch_report_without_a_complete_row_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        self.intercept_scan_command("gitleaks", '''
if [ "$1" = git ]; then
    "$real" "$@"; status=$?
    [ "$status" = 42 ] || exit "$status"
    for report in "$TMPDIR"/private-names.*/findings; do
        cp "$report" "$TMPDIR/report-full" || exit 70
        case $FIXTURE_REPORT in
            partial) head -c -1 "$TMPDIR/report-full" > "$report" || exit 70 ;;
            empty) : > "$report" || exit 70 ;;
        esac
        cp "$report" "$TMPDIR/report-sent" || exit 70
    done
    exit "$status"
fi
''')
        # A last row without its newline, and a finding exit with no row at all.
        for case in ("partial", "empty"):
            with self.subTest(report=case):
                self.env["FIXTURE_REPORT"] = case
                refused = self.run_command("git", "push", "origin", f"HEAD:refs/heads/report-{case}")
                full = (self.tmpdir / "report-full").read_text(encoding="utf-8")
                self.assertRegex(full, r"\A[0-9a-f]{40}\n\Z")
                sent = (self.tmpdir / "report-sent").read_text(encoding="utf-8")
                self.assertEqual(sent, full[:-1] if case == "partial" else "")
                self.assertNotEqual(refused.returncode, 0, refused.stderr)
                self.assertIn("could not classify the patch findings", refused.stderr)
                self.assert_remote_absent(f"report-{case}")

    def test_a_metadata_read_error_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        self.env["FIXTURE_CLEAN"] = base
        self.use_hook_environment('''
env() {
    if [[ " $* " == *" $FIXTURE_MATCH "* ]]; then
        command env "$@" <<< "$FIXTURE_CLEAN" || return
        cat "$TMPDIR"
    else
        command env "$@"
    fi
}
''')
        for kind, match in (("messages", "--format=tformat:%H%x00%B"), ("paths", "diff-tree --stdin --root -c --always")):
            with self.subTest(kind=kind):
                _ = self.ok("git", "switch", "-qc", f"metadata-{kind}", base)
                if kind == "messages":
                    _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty",
                                "-m", "zebracorn-fixture")
                else:
                    _ = (self.repo / "zebracorn-fixture").write_text("public content\n", encoding="utf-8")
                    _ = self.ok("git", "add", "zebracorn-fixture")
                    _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-qm", "Add a file")
                self.env["FIXTURE_MATCH"] = match
                refused = self.run_command("git", "push", "origin", f"metadata-{kind}")
                output = refused.stdout + refused.stderr
                self.assertNotEqual(refused.returncode, 0, output)
                self.assertIn("Is a directory", output)
                self.assertIn("could not read metadata", output)
                self.assert_remote_absent(f"metadata-{kind}")

    def test_a_path_list_without_its_last_terminator_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = (self.repo / "zebracorn-fixture").write_text("public content\n", encoding="utf-8")
        _ = self.ok("git", "add", "zebracorn-fixture")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-qm", "Add a file")
        self.use_hook_environment('''
env() {
    if [[ " $* " == *" diff-tree --stdin --root -c --always "* ]]; then
        # Hand the scan Git's path list without the NUL that ends its last path.
        command env "$@" > "$TMPDIR/paths-full" || return
        head -c -1 "$TMPDIR/paths-full" > "$TMPDIR/paths-sent" || return
        cat "$TMPDIR/paths-sent"
    else
        command env "$@"
    fi
}
''')
        refused = self.run_command("git", "push", "origin", "main")
        full = (self.tmpdir / "paths-full").read_bytes()
        self.assertTrue(full.endswith(b"\0zebracorn-fixture\0"), full)
        self.assertEqual((self.tmpdir / "paths-sent").read_bytes(), full[:-1])
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIn("could not read metadata", refused.stderr)
        self.assert_remote_tip(base)

    def planted_merge(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        _ = self.ok("git", "switch", "-qc", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "Topic")
        _ = self.ok("git", "switch", "main")
        _ = self.commit("clean main")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit", "main")
        _ = self.commit("zebracorn-fixture", amend=True)
        control = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertIn("fixture-private-name", control.stdout + control.stderr)

    def use_hook_environment(self, script: str) -> None:
        env_file = self.root / "fault-env"
        _ = env_file.write_text(
            f'if [[ ${{0##*/}} == private-names-pre-push ]]; then\n{script}\nfi\n', encoding="utf-8",
        )
        self.env["BASH_ENV"] = str(env_file)

    def test_missing_merge_paths_do_not_turn_a_merge_with_a_finding_into_an_empty_merge(self) -> None:
        self.planted_merge()
        self.use_hook_environment('''
set -T
trap 'if [[ ${FUNCNAME[0]-} == inventory_merges ]]; then
    rm "$scratch"/*.remove && : > "$TMPDIR/merge-paths-removed"
fi' RETURN
''')
        refused = self.run_command("git", "push", "origin", "topic")
        output = refused.stdout + refused.stderr
        self.assertTrue((self.tmpdir / "merge-paths-removed").is_file(), output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_absent("topic")

    def test_a_git_scan_error_with_exit_zero_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        blob = self.ok("git", "rev-parse", "HEAD:note")
        self.env["FIXTURE_BLOB"] = str(self.repo / ".git" / "objects" / blob[:2] / blob[2:])
        self.use_hook_environment('''
env() {
    if [[ " $* " == *" gitleaks git "* ]]; then
        mv "$FIXTURE_BLOB" "$TMPDIR/held-blob" || return
        command env "$@"; local status=$?
        mv "$TMPDIR/held-blob" "$FIXTURE_BLOB" || return
        builtin printf '%s\\n' "$status" > "$TMPDIR/gitleaks-git-status" || return
        return "$status"
    fi
    command env "$@"
}
''')
        refused = self.run_command("git", "push", "origin", "main")
        output = refused.stdout + refused.stderr
        self.assertRegex(output, f"ERR .*{blob}")
        # Gitleaks exits 0 here, so only the hook's diagnostic check can refuse.
        self.assertEqual((self.tmpdir / "gitleaks-git-status").read_text(encoding="utf-8"), "0\n", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_tip(base)

    def test_a_gitleaks_stdin_read_error_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "zebracorn-fixture")
        self.use_hook_environment('''
gitleaks() {
    if [[ $1 == stdin ]]; then
        local status=0
        command gitleaks "$@" < "$TMPDIR" || status=$?
        builtin printf '%s\\n' "$status" > "$TMPDIR/gitleaks-stdin-status" || return
        return "$status"
    else
        command gitleaks "$@"
    fi
}
''')
        refused = self.run_command("git", "push", "origin", "main")
        output = refused.stdout + refused.stderr
        self.assertRegex(output, r"ERR .*could not read file")
        # Gitleaks exits 0 here, so only the hook's diagnostic check can refuse.
        self.assertEqual((self.tmpdir / "gitleaks-stdin-status").read_text(encoding="utf-8"), "0\n", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_tip(base)

    def test_a_replacement_ref_input_read_error_refuses_the_push(self) -> None:
        self.planted_merge()
        self.use_hook_environment('''
printf() {
    builtin printf "$@" || return
    if [[ $1 == 'update refs/replace/'* ]]; then
        rm "$scratch/replacements" && mkdir "$scratch/replacements" || return
        : > "$TMPDIR/replacements-unreadable"
    fi
}
''')
        refused = self.run_command("git", "push", "origin", "topic")
        output = refused.stdout + refused.stderr
        self.assertTrue((self.tmpdir / "replacements-unreadable").is_file(), output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_absent("topic")

    def test_a_selected_merge_cannot_be_dropped_by_an_input_read_error(self) -> None:
        self.planted_merge()
        self.use_hook_environment('''
git() {
    if [[ " $* " == *' diff-tree --stdin -c --always '* ]]; then
        # Return only commit headers, then fail reading the rest of the diff.
        command git "$@" -- fixture-path-that-does-not-exist || return
        cat "$TMPDIR"
    else
        command git "$@"
    fi
}
''')
        refused = self.run_command("git", "push", "origin", "topic")
        output = refused.stdout + refused.stderr
        self.assertIn("Is a directory", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_absent("topic")

    def test_a_failed_merge_header_read_does_not_reuse_the_previous_path(self) -> None:
        self.planted_merge()
        _ = (self.repo / "aaa").write_text("clean first path\n", encoding="utf-8")
        _ = self.ok("git", "add", "aaa")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "--no-edit")
        self.use_hook_environment('''
field_reads=0
read() {
    if [[ $* == '-r -a fields' ]] && ((++field_reads == 2)); then
        local old_limit status=0 padding
        old_limit=$(ulimit -Sf) || return
        builtin printf -v padding '%65537s' ''
        trap '' XFSZ
        ulimit -Sf 1 || return
        builtin read "$@" <<< "$padding" || status=$?
        ulimit -Sf "$old_limit" || return
        trap - XFSZ
        builtin printf '%s\\n' "$status" > "$TMPDIR/header-read-status"
        return "$status"
    fi
    builtin read "$@"
}
''')
        refused = self.run_command("git", "push", "origin", "topic")
        output = refused.stdout + refused.stderr
        self.assertEqual((self.tmpdir / "header-read-status").read_text(encoding="utf-8"), "1\n", output)
        self.assertNotEqual(refused.returncode, 0, output)
        self.assert_remote_absent("topic")

    def test_a_shallow_boundary_lookup_error_does_not_drop_the_root_patch(self) -> None:
        self.install_rules()
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "Shallow boundary")
        tip = self.ok("git", "rev-parse", "HEAD")
        _ = self.ok("git", "push", "--no-verify", "origin", "HEAD:refs/heads/preloaded")
        # The destination drops the branch again, so no live tip shows the shallow commit is public.
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/preloaded")
        _ = self.ok("git", "update-ref", "-d", "refs/remotes/origin/preloaded")
        _ = (self.repo / ".git" / "shallow").write_text(f"{tip}\n", encoding="utf-8")
        control = self.run_command("git", "push", "origin", "HEAD:refs/heads/replay")
        self.assertNotEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertIn("fixture-private-name", control.stdout + control.stderr)
        (self.tmpdir / "unreadable-shallow").symlink_to("unreadable-shallow")
        self.use_hook_environment('''
git() {
    if [[ $* == 'rev-parse --path-format=absolute --git-path shallow' ]]; then
        printf '%s\\n' "$TMPDIR/unreadable-shallow/shallow"
    else
        command git "$@"
    fi
}
''')
        refused = self.run_command("git", "push", "origin", "HEAD:refs/heads/replay")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assert_remote_absent("replay")

    def test_a_missing_remote_head_target_does_not_refuse_a_clean_push(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/untracked")
        tip = self.commit("clean change")
        pushed = self.run_command("git", "push", "origin", "HEAD:refs/heads/topic")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertNotIn("reference does not exist", pushed.stderr)
        self.assert_remote_tip(tip, "topic")
        # The same missing target, reached through a second symbolic ref.
        _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/link")
        _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/link", "refs/remotes/origin/untracked")
        tip = self.commit("second clean change")
        pushed = self.run_command("git", "push", "origin", "HEAD:refs/heads/linked")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertNotIn("reference does not exist", pushed.stderr)
        self.assert_remote_tip(tip, "linked")

    def test_a_broken_default_ref_does_not_affect_a_clean_push(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/broken")
        _ = (self.repo / ".git" / "refs" / "remotes" / "origin" / "broken").write_text(
            "not an object name\n", encoding="utf-8",
        )
        _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/link", "refs/remotes/origin/broken")
        tip = self.commit("clean change")
        # The hook never reads the local default ref: HEAD names the broken ref directly, then through a link.
        for target in ("broken", "link"):
            with self.subTest(target=target):
                _ = self.ok("git", "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{target}")
                result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                    [str(ROOT / "scripts" / "private-names-pre-push"), "origin", str(self.remote)],
                    cwd=self.repo, env=self.env, input=f"HEAD {tip} refs/heads/topic {'0' * 40}\n", text=True,
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_an_unreadable_push_update_list_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        self.use_hook_environment('''
# Drain Git's valid input first so the transport cannot refuse on SIGPIPE.
command cat > /dev/null || exit
exec < "$TMPDIR"
''')
        refused = self.run_command("git", "push", "origin", "main")
        self.assertIn("Is a directory", refused.stderr)
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assert_remote_tip(base)

    def test_an_unterminated_last_push_update_refuses_the_push(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        self.use_hook_environment('''
# Git ends each update with a newline. Hand the hook its input without the last one.
updates=$(command cat) || exit
builtin printf '%s' "$updates" > "$TMPDIR/updates" || exit
exec < "$TMPDIR/updates"
''')
        refused = self.run_command("git", "push", "origin", "main")
        updates = (self.tmpdir / "updates").read_text(encoding="utf-8")
        self.assertTrue(updates and not updates.endswith("\n"), updates)
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIn(f"the last push update for {self.remote} has no line end", refused.stderr)
        self.assert_remote_tip(base)

    def test_a_read_error_inside_a_scan_loop_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("zebracorn-fixture")
        self.use_hook_environment('''
read() {
    local caller
    for caller in "${FUNCNAME[@]:1}" "${@: -1}"; do
        if [[ $caller == "$FIXTURE_READ_TARGET" ]]; then
            # Let the producer finish, so that only this read fails.
            command cat > /dev/null || return
            : > "$TMPDIR/read-error-$FIXTURE_READ_TARGET"
            builtin read "$@" < "$TMPDIR"
            return
        fi
    done
    builtin read "$@"
}
''')
        # The update list, the commit list (whose rows end in the name _) and the patch report.
        for n, (target, message) in enumerate((("update", "could not read the push updates"),
                                                ("_", "could not read the commits"),
                                                ("classify_patch_findings", "could not classify the patch findings"))):
            with self.subTest(target=target):
                self.env["FIXTURE_READ_TARGET"] = target
                refused = self.run_command("git", "push", "origin", f"HEAD:refs/heads/read-error-{n}")
                self.assertTrue((self.tmpdir / f"read-error-{target}").is_file(), refused.stderr)
                self.assertIn("read error: 0: Is a directory", refused.stderr)
                self.assertNotEqual(refused.returncode, 0, refused.stderr)
                self.assertIn(message, refused.stderr)
                self.assert_remote_absent(f"read-error-{n}")

    def test_a_read_error_after_an_end_record_refuses_with_a_diagnostic(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("clean change")
        self.use_hook_environment('''
read() {
    if [[ ${@: -1} == next_record_rest ]]; then
        : > "$TMPDIR/read-after-end-failed"
        builtin read "$@" < "$TMPDIR"
        return
    fi
    builtin read "$@"
}
''')
        refused = self.run_command("git", "push", "origin", "main")
        self.assertTrue((self.tmpdir / "read-after-end-failed").is_file(), refused.stderr)
        self.assertIn("read error: 0: Is a directory", refused.stderr)
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIn("a read failed after the end of a stream", refused.stderr)
        self.assertNotIn("unbound variable", refused.stderr)
        self.assert_remote_tip(base)

    def test_a_read_error_in_the_update_loop_says_nothing_was_sent(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.commit("clean change")
        self.use_hook_environment('''
# Hold git's update list open for three seconds, and make the update loop's first read fail after
# one second, once the hook has saved the list. The hook must still say that nothing was sent.
exec < <(command cat; sleep 3)
read() {
    if [[ ${@: -1} == update ]]; then
        sleep 1
        : > "$TMPDIR/update-read-failed"
        builtin read "$@" < "$TMPDIR"
        return
    fi
    builtin read "$@"
}
''')
        refused = self.run_command("git", "push", "origin", "main")
        self.assertTrue((self.tmpdir / "update-read-failed").is_file(), refused.stderr)
        self.assertIn("read error: 0: Is a directory", refused.stderr)
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIn(f"could not read the push updates for {self.remote}, so nothing was sent", refused.stderr)
        self.assert_remote_tip(base)

    def test_git_refuses_private_content_and_pushes_clean_content_with_local_hook(self) -> None:
        self.install_rules()
        _ = write_executable(self.repo / ".git" / "hooks" / "pre-push", "#!/bin/sh\necho 'local pre-push ran' >&2\n")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

        tip = self.commit("clean", amend=True)
        pushed = self.run_command("git", "push", "origin", "main")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIn("local pre-push ran", pushed.stderr)
        self.assert_remote_tip(tip)

    def test_hook_uses_the_installed_config_tree_when_dotfiles_dir_is_stale(self) -> None:
        self.env["DOTFILES_DIR"] = str(self.root / "missing-dotfiles")
        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "push", str(other), "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)

        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(f"no rules file at {self.rules}", refused.stderr)
        self.assert_remote_absent()

    def assert_unavailable_installed_hook_is_scoped(self, *, non_executable: bool) -> None:
        home_dotfiles = self.home / ".dotfiles"
        home_dotfiles.unlink()
        home_dotfiles.mkdir()
        (home_dotfiles / "private-names.gitconfig").symlink_to(ROOT / "private-names.gitconfig")
        hook = home_dotfiles / "scripts" / "private-names-hook"
        if non_executable:
            hook.parent.mkdir()
            _ = hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o644)
            (hook.parent / "private-names-pre-push").symlink_to(ROOT / "scripts" / "private-names-pre-push")
            self.remote = self.remote.rename(self.remote.with_name("LEGION.GIT"))
            _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))

        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "push", str(other), "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(f"cannot execute {hook}", refused.stderr)
        self.assert_remote_absent()

    def test_missing_hook_only_refuses_a_legion_candidate(self) -> None:
        self.assert_unavailable_installed_hook_is_scoped(non_executable=False)

    def test_non_executable_hook_only_refuses_a_legion_candidate(self) -> None:
        self.assert_unavailable_installed_hook_is_scoped(non_executable=True)

    def test_git_refuses_a_line_added_by_a_merge_but_accepts_the_clean_merge(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        _ = self.ok("git", "switch", "-c", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Topic change")
        _ = self.ok("git", "switch", "main")
        _ = self.commit("clean change on main")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit", "main")
        clean_merge = self.ok("git", "rev-parse", "HEAD")
        _ = self.commit("zebracorn-fixture", amend=True)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent("topic")

        _ = self.ok("git", "push", "origin", f"{clean_merge}:refs/heads/topic")
        self.assert_remote_tip(clean_merge, "topic")

    def test_a_path_qualified_rule_refuses_a_merge_and_reports_its_real_commit(self) -> None:
        self.install_rules()
        _ = self.rules.write_text(
            '[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\npath = "^note$"\n',
            encoding="utf-8",
        )
        _ = self.commit("base")
        _ = self.ok(
            "bash", "-ec",
            'git switch -qc topic\n'
            + 'git -c commit.gpgSign=false commit -qm "Start topic" --allow-empty\n'
            + 'git switch -q main\n'
            + 'printf "public content\\n" > public\n'
            + 'git add public\n'
            + 'git -c commit.gpgSign=false commit -qm "Change main"\n'
            + 'git push -q origin main topic\n'
            + 'git switch -q topic\n'
            + 'git -c commit.gpgSign=false merge -q --no-edit main',
            "path-qualified-merge",
        )
        old = self.ok("git", "rev-parse", "refs/remotes/origin/topic")
        planted = self.commit("zebracorn-fixture", amend=True)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stderr)
        self.assertIn(planted, refused.stderr)
        self.assert_remote_tip(old, "topic")

    def test_git_pushes_a_clean_merge_with_annotated_tag_metadata(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        tagged = self.ok(
            "bash", "-ec",
            'key="$TMPDIR/tag-signing-key"\n'
            + 'ssh-keygen -q -t ed25519 -N "" -f "$key"\n'
            + '{ printf "fixture@example.com "; cat "$key.pub"; } > "$TMPDIR/allowed-tag-signers"\n'
            + 'git switch -qc topic\n'
            + 'git -c commit.gpgSign=false commit -qm "Start topic" --allow-empty\n'
            + 'git switch -q main\n'
            + 'printf "public content\\n" > public\n'
            + 'git add public\n'
            + 'git -c commit.gpgSign=false commit -qm "Change main"\n'
            + 'git -c gpg.format=ssh -c "user.signingkey=$key" tag -s -m "Signed incoming release" fixture-tag\n'
            + 'git push -q origin main topic\n'
            + 'git switch -q topic\n'
            + 'git -c commit.gpgSign=false -c gpg.format=ssh -c "gpg.ssh.allowedSignersFile=$TMPDIR/allowed-tag-signers"'
            + ' merge -q --no-edit --no-ff fixture-tag\n'
            + 'git rev-parse HEAD',
            "annotated-tag-merge",
        )
        self.assertIn("\nmergetag object ", self.ok("git", "cat-file", "commit", tagged))
        _ = self.ok("git", "push", "origin", f"{tagged}:refs/heads/topic")
        self.assert_remote_tip(tagged, "topic")

    def test_a_selected_merge_path_refuses_a_private_name_from_the_public_second_parent(self) -> None:
        self.install_rules()
        middle = "\n".join(f"unchanged line {i}" for i in range(8))
        _ = self.commit(f"first\n{middle}\nlast")
        _ = self.ok("git", "switch", "-qc", "topic")
        topic = self.commit(f"topic first\n{middle}\nlast")
        _ = self.ok("git", "switch", "-q", "main")
        main = self.commit(f"first\n{middle}\nzebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main", "topic")
        self.assert_remote_tip(main)
        _ = self.ok("git", "switch", "-q", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit", "main")
        self.assertEqual(self.ok("git", "diff-tree", "-c", "--no-commit-id", "-r", "--name-only", "HEAD"), "note")
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_tip(topic, "topic")

    def test_a_large_merge_scans_only_its_added_lines_without_remerging_in_git_log(self) -> None:
        self.install_rules()
        _ = self.commit("zebracorn-fixture")
        _ = self.ok(
            "bash", "-ec",
            'git switch -qc topic\n'
            + 'git -c commit.gpgSign=false commit -qm "Start topic" --allow-empty\n'
            + 'git switch -q main\n'
            + 'mkdir bulk\n'
            + 'for ((i = 0; i < 4325; i++)); do printf "public line\\n" > "bulk/f$i"; done\n'
            + 'git add bulk\n'
            + 'git -c commit.gpgSign=false commit -qm "Change main"\n'
            + 'git push --no-verify -q origin main topic\n'
            + 'git switch -q topic\n'
            + 'git -c commit.gpgSign=false merge -q --no-edit main',
            "large-merge",
        )
        self.assertEqual(len(self.ok("git", "diff", "--name-only", "HEAD^1", "HEAD^2").splitlines()), 4325)
        clean = self.commit("replace a public line", amend=True)
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        _ = self.ok("git", "push", "origin", "HEAD:refs/heads/large")
        self.assert_remote_tip(clean, "large")
        events = trace.read_text(encoding="utf-8")
        self.assertFalse('"--remerge-diff"' in events, "git log rebuilt the merge to scan its patch")
        self.assertFalse('"merge-tree"' in events, "the scanner rebuilt a merge it only needed to compare")

    def test_five_merges_in_a_cold_clone_fetch_only_the_one_resolved_path(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        tip, resolved, first_parent = self.ok(
            "bash", "-ec",
            'commit() { git add . && git -c commit.gpgSign=false commit -qm "$1"; }\n'
            + 'git switch -qc topic\n'
            + 'printf "topic version\\n" > note; commit topic\n'
            + 'git switch -q main\n'
            + 'mkdir bulk\n'
            + 'for ((i = 1; i <= 5; i++)); do\n'
            + '    for ((j = 0; j < 32; j++)); do printf "main %s %s\\n" "$i" "$j" > "bulk/$i-$j"; done\n'
            + '    if ((i == 5)); then printf "main version\\n" > note; fi\n'
            + '    commit "Main change $i"\n'
            + 'done\n'
            + 'git push -q origin main topic\n'
            + 'git switch -qc five topic\n'
            + 'for i in 4 3 2 1; do git -c commit.gpgSign=false merge --no-edit --no-ff "main~$i" > /dev/null; done\n'
            + 'if git -c commit.gpgSign=false merge --no-edit main > /dev/null 2>&1; then exit 1; fi\n'
            + '[[ $(git diff --name-only --diff-filter=U) == note ]]\n'
            + 'printf "resolved version\\n" > note; commit "Resolve note"\n'
            + 'git rev-parse HEAD HEAD:note HEAD^1:note',
            "five-merges",
        ).splitlines()
        self.assertEqual(self.ok("git", "rev-list", "--count", "--merges", "five", "^topic", "^main"), "5")
        self.partial_clone("--no-checkout")
        self.assert_blob_absent(resolved)
        self.assert_blob_absent(first_parent)
        trace = self.tmpdir / "packets"
        self.env["GIT_TRACE_PACKET"] = str(trace)
        old = self.ok("git", "rev-parse", "refs/remotes/guarded/main")
        # As the topic commit's patch, the note's base version.
        base_note = self.ok("git", "rev-parse", "refs/remotes/guarded/topic^:note")
        # Trace the hook, not the pack negotiation and generation that `git push` runs after it. As a push
        # to main, git's update line names main's tip, which excludes main's own five commits; the topic
        # commit is in the range.
        scanned = self.scan_partial_tip(tip, destination="refs/heads/main", old_tip=old)
        self.assertEqual(scanned.returncode, 0, scanned.stderr)
        packets = trace.read_text(encoding="utf-8").splitlines()
        wants = {line.split()[-1] for line in packets if "fetch> want " in line}
        self.assertEqual(wants, {resolved, first_parent, base_note})
        self.assertEqual(sum("fetch> command=fetch" in line for line in packets), 1)
        del self.env["GIT_TRACE_PACKET"]
        _ = self.ok("git", "push", "guarded", "origin/five:refs/heads/topic")
        self.assert_remote_tip(tip, "topic")

    def merge_with_published_side_history(self) -> str:
        _ = self.commit("base")
        _ = self.ok(
            "bash", "-o", "pipefail", "-ec",
            'base=$(git rev-parse HEAD)\n'
            + '{ for ((i = 0; i < 33; i++)); do\n'
            + '    printf "commit refs/heads/side\\ncommitter Fixture <fixture@example.com> now\\ndata 0\\n\\n"\n'
            + '    if ((i == 0)); then printf "from %s\\n" "$base"; fi\n'
            + '    printf "\\n"\n'
            + 'done; } | git fast-import --date-format=now --quiet\n'
            + 'git push -q --no-verify origin main side\n'
            + 'git switch -qc topic main\n'
            + 'git -c commit.gpgSign=false merge -q --no-ff --no-edit side',
            "published-side-history",
        )
        self.assertEqual(self.ok("git", "rev-list", "--count", "origin/side", "^origin/main"), "33")
        return self.commit("clean merge resolution", amend=True)

    def patch_scan_commits(self, events: str) -> set[str]:
        scans = [line for line in events.splitlines() if '"event":"start"' in line
                 and ',"log","-p",' in line and '"--no-walk"' in line]
        self.assertTrue(scans, "the hook did not run a patch scan")
        return {field for line in scans for field in line.split('"') if re.fullmatch(r"[0-9a-f]{40}", field)}

    def test_a_wide_range_excludes_a_published_side_branch_but_still_refuses_new_content(self) -> None:
        self.install_rules()
        merge = self.merge_with_published_side_history()
        planted = self.commit("zebracorn-fixture")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertIn(planted, refused.stdout + refused.stderr)
        self.assert_remote_absent("topic")
        self.assertEqual(self.patch_scan_commits(trace.read_text(encoding="utf-8")), {merge, planted})

    def test_a_wide_range_excludes_live_history_without_its_tracking_ref(self) -> None:
        self.install_rules()
        merge = self.merge_with_published_side_history()
        _ = self.ok("git", "update-ref", "-d", "refs/remotes/origin/side")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        _ = self.ok("git", "push", "origin", "topic")
        self.assert_remote_tip(merge, "topic")
        events = trace.read_text(encoding="utf-8")
        # The destination's live side branch is held here, so its history is excluded without a tracking ref.
        self.assertEqual(self.patch_scan_commits(events), {merge})
        self.assertEqual(self.wide_remote_queries(events), 1)

    def wide_remote_queries(self, events: str) -> int:
        query = f',"ls-remote","--symref",{dumps(str(self.remote))},"HEAD","refs/heads/*"'
        return sum('"event":"start"' in line and query in line for line in events.splitlines())

    def append_wide_history(self, branch: str, commits: int) -> None:
        _ = self.ok(
            "bash", "-o", "pipefail", "-ec",
            'base=$(git rev-parse HEAD)\n'
            + '{ for ((i = 0; i < $2; i++)); do\n'
            + '    printf "commit refs/heads/%s\\ncommitter Fixture <fixture@example.com> now\\ndata 0\\n\\n" "$1"\n'
            + '    if ((i == 0)); then printf "from %s\\n" "$base"; fi\n'
            + '    printf "\\n"\n'
            + 'done; } | git fast-import --date-format=now --quiet',
            "append-wide-history", branch, str(commits),
        )

    def test_a_push_with_ten_thousand_commits_reaches_narrowing_promptly(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        self.append_wide_history("side", 9_999)
        _ = self.ok("git", "push", "--no-verify", "origin", "main", "side")
        _ = self.ok("git", "switch", "-qc", "topic", "side")
        tip = self.commit("new work")
        self.assertEqual(self.ok("git", "rev-list", "--count", "topic", "^origin/main"), "10000")
        trace = self.tmpdir / "git-trace.json"
        # Use a UTF-8 locale, where Bash's old full-list substitution was slow.
        self.env.update(GIT_TRACE2_EVENT=str(trace), LC_ALL="C.UTF-8")
        # The destination already holds the side branch, so only one commit needs scanning.
        # Allow 30 seconds for the entire local push, including the hook and pack transfer.
        result = self.run_command("git", "push", "origin", "topic", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_remote_tip(tip, "topic")
        events = trace.read_text(encoding="utf-8")
        self.assertEqual(self.wide_remote_queries(events), 1)
        self.assertEqual(self.patch_scan_commits(events), {tip})

    def test_a_tracking_push_queries_live_refs_starting_at_thirty_three_commits(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        for commits, queries in ((32, 0), (33, 1)):
            with self.subTest(commits=commits):
                branch = f"push-{commits}"
                # The destination already has the branch, so git's update line names its tip.
                _ = self.ok("git", "push", "--no-verify", "origin", f"main:refs/heads/{branch}")
                self.append_wide_history(branch, commits)
                self.assertEqual(self.ok("git", "rev-list", "--count", branch, "^origin/main"), str(commits))
                trace = self.tmpdir / f"git-trace-{commits}.json"
                self.env["GIT_TRACE2_EVENT"] = str(trace)
                _ = self.ok("git", "push", "origin", branch)
                self.assert_remote_tip(self.ok("git", "rev-parse", branch), branch)
                events = trace.read_text(encoding="utf-8")
                self.assertTrue(self.patch_scan_commits(events))
                self.assertEqual(self.wide_remote_queries(events), queries)

    def assert_a_wide_push_still_refuses(self, branch: str, commits: int, planted: str) -> None:
        self.append_wide_history(branch, commits)
        self.assertEqual(self.ok("git", "rev-list", "--count", branch, "^main"), str(commits + 1))
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        refused = self.run_command("git", "push", "origin", branch)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertIn(planted, refused.stdout + refused.stderr)
        self.assert_remote_absent(branch)
        events = trace.read_text(encoding="utf-8")
        self.assertIn(planted, self.patch_scan_commits(events))
        self.assertEqual(self.wide_remote_queries(events), 1)
        queries = f',"ls-remote","--symref",{dumps(str(self.remote))},'
        live_queries = [line for line in events.splitlines() if '"event":"start"' in line and queries in line]
        self.assertEqual(len(live_queries), 1, "the findings check must reuse the wide walk's live tips")

    def test_a_wide_range_does_not_exclude_a_stale_rewritten_branch(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "prior")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")
        _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "refs/heads/prior", base, planted)
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/origin/prior"), planted)
        self.assert_remote_tip(base, "prior")
        self.assert_a_wide_push_still_refuses("wide-stale", 41, planted)

    def test_a_wide_range_does_not_exclude_a_fabricated_tracking_ref(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "local-only")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "update-ref", "refs/remotes/origin/forged", planted)
        self.assert_remote_absent("forged")
        self.assert_a_wide_push_still_refuses("wide-forged", 44, planted)

    def test_a_wide_range_uses_the_live_tip_instead_of_a_fabricated_tip_for_a_real_branch(self) -> None:
        self.install_rules()
        base = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main", "main:refs/heads/scratch")
        _ = self.ok("git", "switch", "-qc", "local-only")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "update-ref", "refs/remotes/origin/scratch", planted, base)
        self.assert_remote_tip(base, "scratch")
        self.assert_a_wide_push_still_refuses("wide-forged-tip", 40, planted)

    def test_a_wide_range_excludes_an_advanced_live_tip_already_present_locally(self) -> None:
        self.install_rules()
        _ = self.commit("public base")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "-qc", "prior")
        planted = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")
        advanced = self.commit("public change")
        _ = self.ok("git", "push", "--no-verify", "origin", "prior")
        # Keep the object the push transferred, but simulate a tracker that has not caught up.
        _ = self.ok("git", "update-ref", "refs/remotes/origin/prior", planted, advanced)
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/origin/prior"), planted)
        self.assert_remote_tip(advanced, "prior")
        self.append_wide_history("wide-public", 40)
        expected = set(self.ok("git", "rev-list", "wide-public", f"^{advanced}").splitlines())
        self.assertEqual(len(expected), 40)
        self.assertEqual(self.ok("git", "rev-list", "--count", "wide-public", "^main"), "42")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        _ = self.ok("git", "push", "origin", "wide-public")
        self.assert_remote_tip(self.ok("git", "rev-parse", "wide-public"), "wide-public")
        events = trace.read_text(encoding="utf-8")
        self.assertEqual(self.patch_scan_commits(events), expected)
        self.assertEqual(self.wide_remote_queries(events), 1)

    def test_a_failed_live_lookup_refuses_a_wide_push_without_scanning(self) -> None:
        self.install_rules()
        _ = self.merge_with_published_side_history()
        planted = self.commit("zebracorn-fixture")
        self.assertGreaterEqual(int(self.ok("git", "rev-list", "--count", "topic")), 33)
        # The live lookup fails as GitHub's anonymous reads sometimes do, with a 401, or times out.
        _ = write_executable(
            self.root / "bin" / "timeout",
            '#!/bin/sh\n'
            + 'case " $* " in\n'
            + '  *" git ls-remote "*) : > "$LOOKUP_USED"\n'
            + '    if [ "$LOOKUP_FAILURE" = refused ]; then\n'
            + '      echo "remote: Invalid username or token." >&2\n'
            + '      echo "fatal: Authentication failed" >&2\n'
            + '      exit 128\n'
            + '    fi\n'
            + '    exit 124 ;;\n'
            + 'esac\n'
            + f'exec {shlex.quote(str(real_binary("timeout")))} "$@"\n',
        )
        scans = self.tmpdir / "gitleaks-scans"
        self.intercept_scan_command("gitleaks", f'[ "$1" = version ] || printf "%s\\n" "$1" >> {shlex.quote(str(scans))}')
        for failure in ("refused", "timed-out"):
            with self.subTest(failure=failure):
                used = self.tmpdir / f"lookup-{failure}"
                trace = self.tmpdir / f"lookup-{failure}-trace.json"
                scans.unlink(missing_ok=True)
                self.env.update(LOOKUP_FAILURE=failure, LOOKUP_USED=str(used), GIT_TRACE2_EVENT=str(trace))
                refused = self.run_command("git", "push", "origin", "topic")
                output = refused.stdout + refused.stderr
                self.assertNotEqual(refused.returncode, 0, output)
                self.assertIn(f"could not read the live branches of {self.remote}: git ls-remote {self.remote} failed.",
                              refused.stderr)
                self.assertIn("would send 33 or more commits", refused.stderr)
                self.assertIn("Try the push again.", refused.stderr)
                self.assert_remote_absent("topic")
                self.assertTrue(used.is_file(), "the hook did not make the live lookup")
                # Refused before any scan: gitleaks never ran, and git never listed a patch.
                self.assertFalse(scans.exists(), scans.read_text(encoding="utf-8") if scans.exists() else "")
                self.assertNotIn("fixture-private-name", output)
                self.assertNotIn(planted, output)
                patch_scans = [line for line in trace.read_text(encoding="utf-8").splitlines()
                               if '"event":"start"' in line and ',"log","-p",' in line]
                self.assertEqual(patch_scans, [])
        # Control: a small push with the same failing lookup is still scanned, and its finding, which
        # nothing can prove public, refuses it.
        _ = self.ok("git", "switch", "-qc", "small", "origin/main")
        small = self.commit("zebracorn-fixture small")
        self.assertEqual(self.ok("git", "rev-list", "--count", "small", "^origin/main"), "1")
        scans.unlink(missing_ok=True)
        self.env.update(LOOKUP_FAILURE="refused", LOOKUP_USED=str(self.tmpdir / "lookup-small"))
        refused = self.run_command("git", "push", "origin", "small")
        output = refused.stdout + refused.stderr
        self.assertNotEqual(refused.returncode, 0, output)
        self.assertTrue(scans.exists(), "the small push was not scanned")
        self.assertIn("fixture-private-name", output)
        self.assertIn(small, output)
        self.assertIn(f"could not verify that the findings were already public at {self.remote}", refused.stderr)
        self.assertNotIn("would send 33 or more commits", refused.stderr)
        self.assert_remote_absent("small")

    def test_a_timed_out_wide_walk_cannot_hide_a_new_commit(self) -> None:
        self.install_rules()
        merge = self.merge_with_published_side_history()
        planted = self.commit("zebracorn-fixture")
        everything = set(self.ok("git", "rev-list", "topic").splitlines())
        self.assertIn(planted, everything)
        # The live lookup succeeds, but the walk that narrows the range times out with a short answer.
        timeout = write_executable(
            self.root / "bin" / "timeout",
            '#!/bin/sh\n'
            + 'case " $* " in\n'
            + '  *" git rev-list "*) : > "$WIDE_TIMEOUT_USED"; printf "%s\\n" "$INCOMPLETE_RANGE"; exit 124 ;;\n'
            + 'esac\n'
            + f'exec {shlex.quote(str(real_binary("timeout")))} "$@"\n',
        )
        used = self.tmpdir / "rev-list-timeout-used"
        trace = self.tmpdir / "rev-list-trace.json"
        self.env.update(INCOMPLETE_RANGE=merge, PATH=f"{timeout.parent}{os.pathsep}{self.env['PATH']}",
                        WIDE_TIMEOUT_USED=str(used), GIT_TRACE2_EVENT=str(trace))
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent("topic")
        self.assertTrue(used.is_file(), "the wide walk did not reach rev-list")
        # A walk that did not finish narrows nothing: the original range is scanned whole.
        self.assertEqual(self.patch_scan_commits(trace.read_text(encoding="utf-8")), everything)

    def test_a_push_does_not_walk_thousands_of_other_remote_tracking_refs(self) -> None:
        self.install_rules()
        main = self.commit("zebracorn-fixture")
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        _ = self.ok(
            "bash", "-o", "pipefail", "-ec",
            'for ((i = 0; i < 4000; i++)); do printf "update refs/remotes/origin/other-%d %s\\n" "$i" "$1"; done'
            + ' | git update-ref --stdin',
            "many-tracking-refs", main,
        )
        _ = self.ok("git", "switch", "-qc", "topic")
        tip = self.commit("clean change")
        trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(trace)
        _ = self.ok("git", "push", "origin", "topic")
        self.assert_remote_tip(tip, "topic")
        events = trace.read_text(encoding="utf-8")
        # The small range needs no narrowing, but main's finding needs the destination's live tips: one
        # lookup of all its branches, with no pattern per tracking ref and no walk over tracking refs.
        live = [line for line in events.splitlines() if '"event":"start"' in line and ',"ls-remote",' in line
                and dumps(str(self.remote)) in line]
        self.assertEqual(len(live), 1, live)
        self.assertEqual(self.wide_remote_queries(events), 1)
        self.assertFalse(any('"event":"start"' in line and ',"for-each-ref",' in line and "refs/remotes" in line
                             for line in events.splitlines()))
        self.assertEqual(self.patch_scan_commits(events), {main, tip})

    def test_git_refuses_private_content_added_to_an_octopus_merge(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        clean = self.ok(
            "bash", "-ec",
            'commit() { git -c commit.gpgSign=false commit -qm "$1"; }\n'
            + 'for branch in a b c; do\n'
            + '    git switch -qc "$branch" main\n'
            + '    printf "public %s\\n" "$branch" > "$branch"\n'
            + '    git add "$branch"\n'
            + '    commit "$branch"\n'
            + 'done\n'
            + 'git push -q origin a b c\n'
            + 'git switch -qc octopus a\n'
            + 'git -c commit.gpgSign=false merge -q --no-edit b c > /dev/null\n'
            + 'git rev-parse HEAD',
            "octopus-merge",
        )
        self.assertEqual(len(self.ok("git", "rev-list", "--parents", "-1", clean).split()), 4)
        for name, path in (("modified", "note"), ("added", "new-file")):
            _ = self.ok("git", "switch", "-qc", name, clean)
            with (self.repo / path).open("a", encoding="utf-8") as file:
                _ = file.write("zebracorn-fixture\n")
            _ = self.ok("git", "add", path)
            _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "-q", "--amend", "--no-edit")
            # The same tree with two parents is already scanned by --remerge-diff.
            control = self.ok("git", "commit-tree", "HEAD^{tree}", "-p", "a", "-p", "b", "-m", "Two parents")
            refused = self.run_command("git", "push", "origin", f"{control}:refs/heads/control")
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("fixture-private-name", refused.stderr)
            self.assert_remote_absent("control")

        self.partial_clone("--no-checkout", known=("a", "b", "c"))
        for branch in ("modified", "added"):
            with self.subTest(branch=branch):
                refused = self.run_command("git", "push", "guarded", f"origin/{branch}:refs/heads/{branch}")
                self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                self.assertIn("fixture-private-name", refused.stderr)
                self.assert_remote_absent(branch)
        _ = self.ok("git", "push", "guarded", f"{clean}:refs/heads/clean")
        self.assert_remote_tip(clean, "clean")

    def partial_conflicted_merge(self, resolution: str, *, one_sided: bool = False) -> str:
        # Populate many loose-object cache shards so remerge writes into a shard Git has
        # already checked while prefetching the three input trees (Git 2.56's stale cache bug).
        def write_conflicts(side: str) -> None:
            for i in range(50):
                _ = (self.repo / f"conflict-{i}").write_text(f"{side} {i}\n", encoding="utf-8")
            _ = self.ok("git", "add", "-A")

        self.install_rules()
        write_conflicts("base")
        if one_sided:
            _ = (self.repo / "public").write_text("base public line\n", encoding="utf-8")
            _ = self.ok("git", "add", "public")
        _ = self.commit("base version")
        _ = self.ok("git", "switch", "-c", "topic")
        write_conflicts("topic")
        topic = self.commit("topic version")
        _ = self.ok("git", "switch", "main")
        write_conflicts("main")
        if one_sided:
            _ = (self.repo / "public").write_text("main's public change\n", encoding="utf-8")
            _ = self.ok("git", "add", "public")
        main = self.commit("main version")
        missing_blob = self.ok("git", "rev-parse", "HEAD:note")
        _ = self.ok("git", "push", "origin", "main", "topic")
        self.assert_remote_tip(main)
        self.assert_remote_tip(topic, "topic")

        _ = self.ok("git", "switch", "-c", "merge-probe", "topic")
        merge = self.run_command("git", "merge", "--no-commit", "main")
        self.assertEqual(merge.returncode, 1, merge.stdout + merge.stderr)
        write_conflicts("resolved")
        merge_tip = self.commit(resolution)

        self.partial_clone("--no-checkout")
        self.assert_blob_absent(missing_blob)
        return merge_tip

    def test_push_with_a_conflict_resolution_from_a_blobless_clone(self) -> None:
        tip = self.partial_conflicted_merge("clean resolution", one_sided=True)
        untouched = self.ok("git", "rev-parse", "origin/main:public")
        self.assert_blob_absent(untouched)
        trace_path = self.tmpdir / "packets"
        self.env["GIT_TRACE_PACKET"] = str(trace_path)
        _ = self.ok("git", "push", "guarded", "merge-probe:main")
        # Committed blobs must be fetched, but every request must be for a real blob.
        wants = self.ok(
            "bash", "-o", "pipefail", "-ec",
            'awk \'/fetch> want / { print $NF }\' "$1" | sort -u | '
            + 'git --git-dir="$2" cat-file --batch-check="%(objecttype)"',
            "check-promisor-wants", str(trace_path), str(self.root / "promisor.git"),
        ).splitlines()
        self.assertTrue(wants, trace_path.read_text(encoding="utf-8"))
        self.assertEqual(set(wants), {"blob"})
        self.assert_remote_tip(tip)
        self.assert_blob_absent(untouched)

    def test_push_from_a_blobless_clone_refuses_a_private_name_only_in_the_resolution(self) -> None:
        _ = self.partial_conflicted_merge("zebracorn-fixture")
        refused = self.run_command("git", "push", "guarded", "merge-probe")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stderr)
        self.assert_remote_absent("merge-probe")

    def test_failed_batch_fetch_of_a_merge_blob_refuses_the_push(self) -> None:
        _ = self.partial_conflicted_merge("clean resolution")
        _ = self.ok("git", "remote", "set-url", "origin", (self.root / "unreachable.git").as_uri())

        # Both parents are already held by the destination. Isolate the failure in merge prep.
        old = self.ok("git", "rev-parse", "refs/remotes/guarded/topic")
        refused = self.run_command("git", "push", "guarded", "merge-probe:topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("unreachable.git", refused.stderr)
        self.assertIn("could not prepare the scan for refs/heads/merge-probe", refused.stderr)
        self.assertIn("the error above stopped the scan", refused.stderr)
        self.assertIn("nothing was sent", refused.stderr)
        self.assert_remote_tip(old, "topic")

    def test_a_missing_parent_refuses_without_fetching_history(self) -> None:
        self.install_rules()
        parent = self.commit("public base")
        tip = self.commit("public child")
        self.partial_clone("--no-checkout", "--depth=1", known=())
        # Expose the missing parent instead of telling Git to treat the child as a shallow root.
        (self.repo / ".git" / "shallow").unlink()
        missing = self.run_command("git", "--no-lazy-fetch", "cat-file", "-e", parent)
        self.assertNotEqual(missing.returncode, 0, missing.stdout)
        trace = self.tmpdir / "packets"
        self.env["GIT_TRACE_PACKET"] = str(trace)
        git_trace = self.tmpdir / "git-trace.json"
        self.env["GIT_TRACE2_EVENT"] = str(git_trace)
        self.env["GIT_TRACE2_ENV_VARS"] = "GIT_NO_LAZY_FETCH"
        refused = self.scan_partial_tip(tip)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("could not list the commits", refused.stderr)
        self.assertFalse(trace.exists() and "fetch> want " in trace.read_text(encoding="utf-8"))
        events = git_trace.read_text(encoding="utf-8").splitlines()
        walks = [event.split('"sid":"', 1)[1].split('"', 1)[0] for event in events
                 if '"event":"start"' in event and ',"rev-list",' in event]
        self.assertEqual(len(walks), 1)
        self.assertTrue(any(f'"sid":"{walks[0]}"' in event and
                            '"param":"GIT_NO_LAZY_FETCH","value":"1"' in event for event in events),
                        "the history walk can request missing commits from the promisor")
        self.assert_remote_absent("probe")

    def test_a_missing_tree_refuses_without_fetching_trees(self) -> None:
        self.install_rules()
        tip = self.commit("public content")
        tree = self.ok("git", "rev-parse", "HEAD^{tree}")
        self.partial_clone("--no-checkout", known=(), filter_spec="tree:0")
        missing = self.run_command("git", "--no-lazy-fetch", "cat-file", "-e", tree)
        self.assertNotEqual(missing.returncode, 0, missing.stdout)
        trace = self.tmpdir / "packets"
        self.env["GIT_TRACE_PACKET"] = str(trace)
        refused = self.scan_partial_tip(tip)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("could not prepare the scan", refused.stderr)
        self.assertFalse(trace.exists() and "fetch> want " in trace.read_text(encoding="utf-8"))
        self.assert_remote_absent("probe")

    def scan_partial_tip(
        self, tip: str, *, destination: str = "refs/heads/probe", old_tip: str = "0" * 40,
    ) -> subprocess.CompletedProcess[str]:
        return self.run_command(
            "bash", "-o", "pipefail", "-ec",
            'printf "HEAD %s %s %s\\n" "$1" "$2" "$3" | '
            + '"$HOME/.dotfiles/scripts/private-names-pre-push" guarded "$4"',
            "scan-partial-tip", tip, destination, old_tip, str(self.remote),
        )

    def assert_blob_absent(self, blob: str) -> None:
        unreadable = self.run_command("git", "--no-lazy-fetch", "cat-file", "-e", blob)
        self.assertNotEqual(unreadable.returncode, 0, f"{blob} is already here")

    def commit_conflicting_histories(self) -> None:
        """Publish two branches that conflict on the first line of the same 64 files."""
        _ = self.ok(
            "bash", "-ec",
            'write() { for ((i = 0; i < 64; i++)); do printf "%s %d\\nline two\\n" "$1" "$i" > "f$i"; done; }\n'
            + 'commit() { git add . && git -c commit.gpgSign=false commit -qm "$1"; }\n'
            + 'write base; commit base\n'
            + 'git switch -qc topic; write topic; commit topic\n'
            + 'git switch -q main; write main; commit main',
            "conflicting-histories",
        )
        _ = self.ok("git", "push", "origin", "main", "topic")

    def resolve_merge(self, branch: str, other: str, first_line: str) -> str:
        """Merge `other` into a new `branch` from topic, resolving each conflict; f0's first line is `first_line`."""
        _ = self.ok("git", "switch", "-qc", branch, "topic")
        merge = self.run_command("git", "merge", "--no-edit", other)
        self.assertEqual(merge.returncode, 1, merge.stdout + merge.stderr)
        return self.ok(
            "bash", "-ec",
            'for ((i = 0; i < 64; i++)); do printf "resolved %d\\nline two\\n" "$i" > "f$i"; done\n'
            + 'printf "%s\\nline two\\n" "$1" > f0\n'
            + 'git -c commit.gpgSign=false commit -qam "Merge main into topic"\n'
            + 'git rev-parse HEAD',
            "resolve-conflicts", first_line,
        )

    def partial_clone(
        self, *checkout: str, known: tuple[str, ...] = ("main", "topic"), filter_spec: str = "blob:none",
    ) -> None:
        """Make self.repo a partial clone whose guarded remote holds the `known` branches."""
        promisor = self.root / "promisor.git"
        _ = self.ok("git", "clone", "-q", "--bare", str(self.repo), str(promisor))
        _ = self.ok("git", f"--git-dir={promisor}", "config", "uploadpack.allowFilter", "true")
        partial = self.root / "partial"
        _ = self.ok("git", "clone", "-q", f"--filter={filter_spec}", *checkout, promisor.as_uri(), str(partial))
        self.repo = partial
        self.assertEqual(self.ok("git", "config", "--get", "remote.origin.partialclonefilter"), filter_spec)
        self.assertEqual(self.ok("git", "config", "--get", "remote.origin.promisor"), "true")
        _ = self.ok("git", "remote", "add", "guarded", "https://github.com/cybermonklabs/legion.git")
        _ = self.ok("git", "remote", "set-url", "--push", "guarded", str(self.remote))
        for branch in known:
            _ = self.ok("git", "update-ref", f"refs/remotes/guarded/{branch}", f"refs/remotes/origin/{branch}")

    def test_a_conflict_resolution_made_in_a_partial_clone_pushes(self) -> None:
        self.install_rules()
        self.commit_conflicting_histories()
        self.partial_clone("--branch=topic")
        merge = self.resolve_merge("resolved", "origin/main", "resolved by hand")
        pushed = self.run_command("git", "push", "guarded", "resolved")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertNotIn("not our ref", pushed.stderr)
        self.assert_remote_tip(merge, "resolved")

    def test_a_private_name_in_a_partial_clone_conflict_resolution_is_refused_as_a_finding(self) -> None:
        self.install_rules()
        self.commit_conflicting_histories()
        self.partial_clone("--branch=topic")
        _ = self.resolve_merge("resolved", "origin/main", "zebracorn-fixture")
        refused = self.run_command("git", "push", "guarded", "resolved")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertIn("the finding above names a private name", refused.stderr)
        self.assertNotIn("not our ref", refused.stderr)
        self.assertNotIn("the error above", refused.stderr)
        self.assert_remote_absent("resolved")

    def test_a_partial_clone_fetches_the_files_a_merge_it_lacks_changes_and_scans_them(self) -> None:
        self.install_rules()
        self.commit_conflicting_histories()
        clean = self.resolve_merge("clean-merge", "main", "resolved by hand")
        private = self.resolve_merge("private-merge", "main", "zebracorn-fixture")
        self.partial_clone("--no-checkout")
        for blob in (f"{clean}:f0", f"{clean}:f1", "origin/main:f1"):
            self.assert_blob_absent(blob)

        pushed = self.run_command("git", "push", "guarded", "origin/clean-merge:refs/heads/resolved")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assert_remote_tip(clean, "resolved")
        refused = self.run_command("git", "push", "guarded", f"{private}:refs/heads/private")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("the error above", refused.stderr)
        self.assert_remote_absent("private")

    def test_a_criss_cross_merge_a_partial_clone_lacks_is_fetched_and_scanned(self) -> None:
        """The merge has two bases, but the scan only needs blobs from the result and first parent."""
        self.install_rules()
        _ = self.ok(
            "bash", "-ec",
            'write() { for ((i = 0; i < 64; i++)); do printf "%s %d\\n%s\\n" "$1" "$i" "$2" > "f$i"; done; }\n'
            + 'commit() { git add . && git -c commit.gpgSign=false commit -qm "$1"; }\n'
            + 'merge() {\n'
            + '    if git -c commit.gpgSign=false merge -q --no-edit "$1" > /dev/null 2>&1; then\n'
            + '        echo "merging $1 did not conflict" >&2\n'
            + '        exit 1\n'
            + '    fi\n'
            + '}\n'
            + 'write "line one" "line two"; commit base\n'
            + 'git switch -qc a; write a "line two"; commit a\n'
            + 'git switch -qc b main; write b "line two"; commit b\n'
            + 'git switch -qc a2 a; merge b; write ab "line two"; commit "Merge b into a"\n'
            + 'git switch -qc b2 b; merge a; write ba "line two"; commit "Merge a into b"\n'
            + 'git switch -q a2; write ab "a3 line two"; commit a3\n'
            + 'git switch -q b2; write b3 "line two"; commit b3\n'
            + 'git push -q origin a2 b2\n'
            + 'for resolution in clean private; do\n'
            + '    git switch -qc "$resolution" a2; merge b2; write resolved "a3 line two"\n'
            + '    if [ "$resolution" = private ]; then printf "zebracorn-fixture\\na3 line two\\n" > f0; fi\n'
            + '    commit "Merge b2 into a2"\n'
            + 'done',
            "criss-cross-histories",
        )
        self.assertEqual(len(self.ok("git", "merge-base", "--all", "a2", "b2").splitlines()), 2)
        clean, private = self.ok("git", "rev-parse", "clean", "private").splitlines()
        self.partial_clone("--no-checkout", known=("a2", "b2"))
        self.assert_blob_absent(f"{clean}:f1")

        pushed = self.run_command("git", "push", "guarded", f"{clean}:refs/heads/resolved")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assert_remote_tip(clean, "resolved")
        refused = self.run_command("git", "push", "guarded", f"{private}:refs/heads/private")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assertNotIn("the error above", refused.stderr)
        self.assert_remote_absent("private")

    def test_an_object_git_cannot_read_refuses_the_push(self) -> None:
        self.install_rules()
        _ = self.commit("clean")
        blob = self.ok("git", "rev-parse", "HEAD:note")
        (self.repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertRegex(refused.stderr, f"ERR .*{blob}")
        self.assertIn("the error above stopped the scan", refused.stderr)
        self.assert_remote_absent()

    def test_gitleaks_allow_on_a_private_line_does_not_exempt_it(self) -> None:
        self.install_rules()
        _ = self.commit("zebracorn-fixture # gitleaks:allow")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_binary_diff_attributes_do_not_hide_private_content(self) -> None:
        self.install_rules()
        _ = (self.repo / ".gitattributes").write_text("* -diff\n", encoding="utf-8")
        _ = self.ok("git", "add", ".gitattributes")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_forced_git_color_does_not_hide_private_content(self) -> None:
        self.install_rules()
        _ = self.ok("git", "config", "color.ui", "always")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_unparsable_rules_refuse_a_clean_push(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text("[[rules]\n", encoding="utf-8")
        _ = self.commit("clean")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertRegex(refused.stderr, r"(?i)(config|toml)")
        self.assert_remote_absent()

    def test_jj_refuses_private_content_and_pushes_a_clean_bookmark(self) -> None:
        self.remote = self.remote.rename(self.remote.with_name("Legion.GIT"))
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))
        self.install_rules()
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("jj", "git", "init", "--colocate")
        push = ("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        refused = self.run_command(*push)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assert_remote_absent()

        _ = self.ok("jj", "new", "root()")
        _ = (self.repo / "note").write_text("clean\n", encoding="utf-8")
        _ = self.ok("jj", "commit", "-m", "Add clean note")
        _ = self.ok("jj", "bookmark", "set", "main", "--allow-backwards", "-r", "@-")
        tip = self.ok("jj", "log", "--no-graph", "-r", "main", "-T", "commit_id")
        _ = self.ok(*push)
        self.assert_remote_tip(tip)

    def test_missing_rules_refuse_the_push_but_explicit_git_no_verify_is_unchanged(self) -> None:
        tip = self.commit("clean")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(str(self.rules), refused.stderr)
        self.assertIn(f"install -D -m 0644 <the deployment's private-names rules file> \"{self.rules}\"",
                      refused.stderr)
        self.assert_remote_absent()
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        self.assert_remote_tip(tip)

    def test_jj_keeps_hooks_off_for_another_destination_in_a_legion_clone(self) -> None:
        tip = self.commit("clean")
        _ = self.ok("git", "remote", "rename", "origin", "legion")
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())

        self.remote = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(self.remote))
        _ = self.ok("git", "remote", "add", "origin", "https://github.com/cybermonklabs/legion.git")
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))
        local_hooks = self.root / "hooks"
        _ = write_executable(local_hooks / "pre-push", "#!/bin/sh\necho 'local hook refused this push' >&2\nexit 1\n")
        self.env["FIXTURE_HOOKS"] = str(local_hooks)
        wrapper = write_executable(
            self.root / "git-with-hooks",
            '#!/bin/sh\nexec "$HOME/.dotfiles/shims/git" -c "core.hooksPath=$FIXTURE_HOOKS" "$@"\n',
        )
        refused = self.run_command(str(wrapper), "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("local hook refused this push", refused.stderr)
        self.assert_remote_absent()
        _ = self.ok("git", "config", "hook.reject.event", "pre-push")
        _ = self.ok("git", "config", "hook.reject.command", "false")
        self.assertIn("reject", self.ok("git", "hook", "list", "pre-push").splitlines())
        _ = self.ok("jj", "git", "init", "--colocate")
        _ = self.ok("jj", "--config", f"git.executable-path={dumps(str(wrapper))}",
                    "git", "push", "--remote", "origin", "--bookmark", "main")
        self.assert_remote_tip(tip)
