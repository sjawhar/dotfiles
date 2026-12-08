#!/usr/bin/env python3
"""shims/jj's own reading of `jj git push` and of jj's aliases, against the real jj and git, in a scratch colocated
repository whose remotes are local bare repositories. GIT_ALLOW_PROTOCOL allows only local transports, so nothing
leaves the machine.

In an agent session the shim refuses `jj git push --deleted`, also through an alias or jj's ui.default-command, and
runs the push jj plans only after every remote's plan passed the branch-name check (scripts/person-branch-guard,
test_person_branch_guard.py). For everyone it resolves an alias as jj does, from the invocation context, before -R, in
either form jj takes (a list, or a table whose `definition` is the list), an alias that replaces one of jj's default
aliases included: up to 8 levels for an agent and 64 for a person, whose cycle gets jj's own error. With no command it
reads ui.default-command as jj does, from the same context, and inserts it only where jj runs it. Where jj cannot read
its config, the caller gets jj's own error and status, and nothing runs. An alias or default command the shim's decoder
cannot read, a name with no alias the shim can see once the whole alias listing did not decode, and an alias past the
cap, are refused before anything runs, for both. Every other command runs as jj runs it. Each push runs with jj's git
set to /usr/bin/git, past shims/git, so a refusal here is shims/jj's alone.
"""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable
from test_jj_lock_shim import real_jj

SHIMS = Path(__file__).resolve().parents[1]
# Every git call is recorded, then goes to /usr/bin/git unchanged.
RECORD_GIT = '#!/bin/bash\nprintf \'%s\\n\' "$*" >> "@CALLS@"\nexec /usr/bin/git "$@"\n'
# A jj whose `config list` fails with an error of its own (FAILED_READ, status 2), as a jj that cannot read its config
# does; every other call goes to the real jj. shims/jj reads both the aliases and ui.default-command with `config list`,
# so the stub fails both reads.
FAILED_READ = "stub: config list failed"
FAILING_ALIAS_READ = ('#!/bin/bash\nprevious=""\nfor arg in "$@"; do\n'
                      ' if [[ "$previous" == config && "$arg" == list ]]; then echo "@ERROR@" >&2; exit 2; fi\n'
                      ' previous="$arg"\ndone\nexec "@REAL@" "$@"\n')


class JjPushShimTest(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.real_jj = real_jj()
        self.fake = self.root / "fake"
        self.calls = self.root / "git-calls.log"
        write_executable(self.fake / "git", RECORD_GIT.replace("@CALLS@", str(self.calls)))
        jj_config = self.root / "jj.toml"
        jj_config.write_text('[user]\nname = "Fixture"\nemail = "fixture@example.com"\n\n[signing]\nbehavior = "drop"\n',
                             encoding="utf-8")
        git_config = self.root / "gitconfig"
        git_config.write_text("[user]\n\tname = Fixture\n\temail = fixture@example.com\n[init]\n\tdefaultBranch = main\n",
                              encoding="utf-8")
        # The environment, built from nothing: no marker, pin or identity of whoever runs the suite decides a case.
        # The shims first, then the recording git (shims/git's real git) and the place of a stand-in jj (shims/jj's
        # real jj, when a case writes one), then the real jj.
        self.person = {
            "PATH": os.pathsep.join([str(SHIMS), str(self.fake), str(self.real_jj.parent), "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "USER": "stub",
            "JJ_CONFIG": str(jj_config),
            "GIT_CONFIG_GLOBAL": str(git_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }
        self.agent = {**self.person, "AGENT_SHIM_AGENT": "1"}
        self.env = dict(self.agent)
        self.push_config: tuple[str, ...] = ("--config", 'git.executable-path="/usr/bin/git"')
        self.push_command: tuple[str, ...] = ("git", "push")
        self.bares: list[Path] = []
        self.origin = self.bare("origin.git")
        self.repo = self.root / "w"
        self.repo.mkdir()
        self.ok("git", "init", "--colocate")
        self.remote("origin", self.origin)

    def as_person(self) -> None:
        """No agent marker: the person's environment."""
        self.env = dict(self.person)

    def jj(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        """jj through shims/jj, in this case's environment."""
        return self.launch(["jj", *args], cwd=cwd or self.repo, env=self.env)

    def direct(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        """The real jj itself, past shims/jj, in the same environment."""
        return self.launch([str(self.real_jj), *args], cwd=cwd or self.repo, env=self.env)

    def ok(self, *args: str) -> str:
        r = self.jj(*args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def git(self, *args: str, cwd: Path | None = None) -> str:
        r = self.launch(["/usr/bin/git", *args], cwd=cwd or self.repo, env=self.person)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def bare(self, name: str) -> Path:
        path = self.root / name
        self.git("init", "-q", "--bare", str(path), cwd=self.root)
        self.bares.append(path)
        return path

    def remote(self, name: str, path: Path) -> None:
        self.ok("git", "remote", "add", name, str(path))

    def commit(self, path: str, text: str, message: str, bookmark: str | None = None) -> str:
        (self.repo / path).write_text(text + "\n", encoding="utf-8")
        self.ok("commit", "-m", message)
        self.assertIn(path, self.ok("diff", "-r", "@-", "--name-only"), "the commit did not take the file")
        if bookmark:
            self.ok("bookmark", "set", "--allow-backwards", bookmark, "-r", "@-")
            self.assertIn(bookmark, self.ok("bookmark", "list", bookmark))
        return self.ok("log", "--no-graph", "-r", "@-", "-T", "commit_id").strip()

    def push(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        """`jj git push ARGS`, or self.push_command and ARGS, through shims/jj, with jj's git set past shims/git."""
        return self.jj(*self.push_config, *self.push_command, *args, cwd=cwd)

    def received(self, commit: str) -> list[Path]:
        """The bare remotes that hold COMMIT."""
        return [bare for bare in self.bares
                if self.launch(["/usr/bin/git", "--git-dir", str(bare), "cat-file", "-e", f"{commit}^{{commit}}"],
                               env=self.person).returncode == 0]

    def tip(self, bare: Path, name: str) -> str:
        return self.git("--git-dir", str(bare), "rev-parse", f"refs/heads/{name}", cwd=self.root)

    def assert_pushed(self, r: subprocess.CompletedProcess[str], commit: str, bare: Path | None = None) -> None:
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(bare or self.origin, self.received(commit), r.stderr)

    def failing_alias_read(self) -> None:
        """shims/jj's real jj becomes FAILING_ALIAS_READ."""
        write_executable(self.fake / "jj",
                         FAILING_ALIAS_READ.replace("@ERROR@", FAILED_READ).replace("@REAL@", str(self.real_jj)))

    def assert_failed_read_unpushed(self, result: subprocess.CompletedProcess[str], commit: str) -> None:
        """RESULT is the failed read's own (FAILING_ALIAS_READ's error and status), and nothing was pushed."""
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", FAILED_READ + "\n"))
        self.assertEqual(self.received(commit), [])

    def alias_chain(self, prefix: str, levels: int, target: list[str]) -> str:
        for index in range(levels):
            self.ok("config", "set", "--repo", f"aliases.{prefix}{index}", f'["{prefix}{index + 1}"]')
        self.ok("config", "set", "--repo", f"aliases.{prefix}{levels}", "[" + ", ".join(f'"{t}"' for t in target) + "]")
        return f"{prefix}0"

    # An agent's push.

    def test_quiet_clean_push_passes(self):
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("--quiet", "-b", "clean"), commit)

    def test_a_clean_push_with_ui_quiet_set_passes(self):
        # ui.quiet hides jj's plan as --quiet does, wherever jj reads it from; the push itself stays quiet.
        quiet = self.root / "quiet.toml"
        quiet.write_text("[ui]\nquiet = true\n", encoding="utf-8")
        forms = {
            "--config ui.quiet=true": ("--config", "ui.quiet=true"),
            "--config=ui.quiet=true": ("--config=ui.quiet=true",),
            "--config-file": ("--config-file", str(quiet)),
            "the repository's config": (),
        }
        for n, (form, options) in enumerate(forms.items()):
            with self.subTest(form=form):
                commit = self.commit(f"q{n}", "clean", "clean", f"quiet-{n}")
                if not options:
                    self.ok("config", "set", "--repo", "ui.quiet", "true")
                self.push_config = ("--config", 'git.executable-path="/usr/bin/git"', *options)
                result = self.push("-b", f"quiet-{n}")
                self.assert_pushed(result, commit)
                self.assertEqual((result.stdout, result.stderr), ("", ""))

    def test_repository_equals_option_preserves_clean_push(self):
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push(f"-R={self.repo}", "-b", "clean", cwd=self.root), commit)

    def test_clean_push_alias_preserves_own_and_caller_arguments(self):
        commit = self.commit("a", "clean", "clean", "clean")
        self.ok("config", "set", "--repo", "aliases.p", '["git", "push", "--bookmark", "clean"]')
        self.push_command = ("p",)
        self.assert_pushed(self.push("--remote", "origin"), commit)

    def test_all_remote_plans_pass_before_any_remote_receives(self):
        # origin holds stub/stack, so moving it there creates nothing; `other` lacks it, so the same push would create
        # a branch named with a person token there (USER=stub). The push is refused before either remote receives it.
        self.as_person()
        first = self.commit("a", "one", "first", "stub/stack")
        self.assert_pushed(self.push("-b", "stub/stack"), first)
        other = self.bare("other.git")
        self.remote("other", other)
        self.ok("bookmark", "track", "stub/stack@other")
        second = self.commit("b", "two", "second", "stub/stack")
        self.env = dict(self.agent)
        result = self.push("--remote", "origin", "--remote", "other", "-b", "stub/stack")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"error: jj shim: this push would create the branch stub/stack on {other}, ", result.stderr)
        self.assertEqual(self.received(second), [])
        self.assertEqual(self.tip(self.origin, "stub/stack"), first)

    # The --deleted refusal.

    def test_alias_cannot_bypass_deleted_refusal(self):
        commit = self.commit("a", "clean", "clean", "clean")
        self.ok("config", "set", "--repo", "aliases.p", '["git", "push", "--deleted"]')
        self.push_command = ("p",)
        result = self.push()
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("is refused in an agent session", result.stderr)
        self.assertEqual(self.received(commit), [])

    def test_an_alias_named_like_one_of_jjs_default_aliases_cannot_bypass_deleted_refusal(self):
        # jj lets a user's alias replace its default aliases (b, ci, desc, st) and take backout, a command jj no longer
        # has, so each of those names can be a push.
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("-b", "clean"), commit)
        self.ok("bookmark", "delete", "clean")
        plain = self.push("--deleted")
        self.assertEqual(plain.returncode, 1, plain.stderr)
        self.assertIn("is refused in an agent session", plain.stderr)
        for name in ("b", "ci", "desc", "st", "backout"):
            with self.subTest(alias=name):
                self.ok("config", "set", "--repo", f"aliases.{name}", '["git", "push", "--deleted"]')
                self.push_command = (name,)
                result = self.push()
                self.assertEqual((result.returncode, result.stdout, result.stderr), (plain.returncode, plain.stdout, plain.stderr))
                self.assertEqual(self.tip(self.origin, "clean"), commit)

    def test_a_table_form_push_alias_is_refused_as_the_list_form_is(self):
        # jj also takes an alias as a table whose `definition` is the list, and ignores its `doc`.
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("-b", "clean"), commit)
        self.ok("bookmark", "delete", "clean")
        plain = self.push("--deleted")
        self.assertEqual(plain.returncode, 1, plain.stderr)
        self.assertIn("is refused in an agent session", plain.stderr)
        self.ok("config", "set", "--repo", "aliases.ci.definition", '["git", "push", "--deleted"]')
        self.ok("config", "set", "--repo", "aliases.ci.doc", '"push every deletion"')
        self.push_command = ("ci",)
        result = self.push()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (plain.returncode, plain.stdout, plain.stderr))
        self.assertEqual(self.tip(self.origin, "clean"), commit)

    def test_a_default_command_cannot_bypass_deleted_refusal(self):
        # With no command jj runs ui.default-command: with no word past the global options, and with an option first
        # that no global option names, which jj then gives to the default command. A list of literal strings is not
        # plain to the shim, so its decoder reads it.
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("-b", "clean"), commit)
        self.ok("bookmark", "delete", "clean")
        plain = self.push("--deleted")
        self.assertEqual(plain.returncode, 1, plain.stderr)
        self.assertIn("is refused in an agent session", plain.stderr)
        for default, argv in (('["git", "push", "--deleted"]', ()), ('["git", "push"]', ("--deleted",)),
                              ("['git', 'push', '--deleted']", ())):
            with self.subTest(default=default, argv=argv):
                self.ok("config", "set", "--repo", "ui.default-command", default)
                result = self.jj(*self.push_config, *argv)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (plain.returncode, plain.stdout, plain.stderr))
                self.assertEqual(self.tip(self.origin, "clean"), commit)

    def test_a_line_inside_another_alias_cannot_pass_for_a_default_alias(self):
        # jj prints a value as the config file spells it, so a table or a string over several lines can hold the line
        # of jj's own st. The shim expands a default alias without its decoder only from a listing with no such value.
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("-b", "clean"), commit)
        self.ok("bookmark", "delete", "clean")
        self.ok("config", "set", "--repo", "aliases.st", '["git", "push", "--deleted"]')
        self.push_command = ("st",)
        for spelling in ('[{\naliases.st = ["status"]\n}]', "['''\naliases.st = [\"status\"]\n''']"):
            with self.subTest(spelling=spelling):
                self.ok("config", "set", "--repo", "aliases.y", spelling)
                result = self.push()
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertEqual(self.tip(self.origin, "clean"), commit)

    def test_a_person_is_not_refused_deleted(self):
        # The --deleted refusal stays agent-only: a person's `jj git push --deleted` with nothing to delete runs.
        self.as_person()
        result = self.push("--deleted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("is refused in an agent session", result.stderr)

    # Aliases: resolved as jj resolves them, or refused.

    def test_alias_lookup_matches_invocation_context_before_repository_option(self):
        # jj takes `p` from the directory it runs in, not from the repository -R names: there a push of a bookmark
        # named with a person token, which the shim must read and refuse; in the other repository `p` is a log.
        invocation = self.repo
        self.ok("config", "set", "--repo", "aliases.p", '["git", "push", "-b", "stub/stack"]')
        other = self.root / "other"
        self.ok("git", "init", "--colocate", str(other))
        self.repo = other
        other_origin = self.bare("other-origin.git")
        self.remote("origin", other_origin)
        self.ok("config", "set", "--repo", "aliases.p", '["log"]')
        commit = self.commit("a", "one", "first", "stub/stack")
        self.push_config += ("--repository", str(other))
        self.push_command = ("p",)
        result = self.push(cwd=invocation)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"error: jj shim: this push would create the branch stub/stack on {other_origin}, ", result.stderr)
        self.assertEqual(self.received(commit), [])

    def test_a_failed_alias_read_gets_its_own_error_and_publishes_nothing(self):
        commit = self.commit("a", "clean", "clean", "clean")
        self.ok("config", "set", "--repo", "aliases.p", '["git", "push", "-b", "clean"]')
        self.failing_alias_read()
        self.push_command = ("p",)
        self.assert_failed_read_unpushed(self.push(), commit)

    def test_an_alias_the_shim_cannot_read_is_refused_for_everyone(self):
        # jj takes an empty list as an alias and expands it to nothing, so `jj x log` runs log. The shim's decoder reads
        # no alias from an empty list, and the call is refused before anything runs, an agent's or a person's.
        self.ok("config", "set", "--repo", "aliases.x", "[]")
        argv = ("x", "log", "-r", "@", "--no-graph", "-T", "commit_id")
        direct = self.direct(*argv)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertRegex(direct.stdout, "^[0-9a-f]{40}$")
        for caller, env in (("agent", self.agent), ("person", self.person)):
            with self.subTest(caller=caller):
                self.env = dict(env)
                result = self.jj(*argv)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, "", "jj shim: cannot resolve alias x. Nothing was changed.\n"))

    def test_one_alias_the_decoder_cannot_read_refuses_no_other_alias(self):
        # jj 0.46 reads TOML 1.1, whose \xHH escape Python's tomllib rejects, so with hex in the user config the shim's
        # decoder cannot read jj's listing of every alias. Each name is then read alone: jj's default st, a list alias,
        # a table alias and an alias whose name holds a space run as jj runs them, an agent's or a person's. hex, whose
        # own value the decoder cannot read, is refused, and so is nope, a name with no alias, which jj could run only
        # as an alias the shim cannot see (test_an_alias_hidden_from_the_shims_reads_is_refused).
        with Path(self.person["JJ_CONFIG"]).open("a", encoding="utf-8") as config:
            config.write('\n[aliases]\nhex = ["log", "-r", "@", "--no-graph", "-T", "commit_\\x69d"]\n')
        self.ok("config", "set", "--repo", "aliases.l", '["log", "-r", "@", "--no-graph", "-T", "commit_id"]')
        self.ok("config", "set", "--repo", "aliases.t.definition", '["log", "-r", "@", "--no-graph", "-T", "change_id"]')
        self.ok("config", "set", "--repo", "aliases.t.doc", '"the working copy\'s change"')
        self.ok("config", "set", "--repo", 'aliases."s t"', '["st"]')
        direct = self.direct("hex")
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertRegex(direct.stdout, "^[0-9a-f]{40}$")
        (self.repo / "a").write_text("a\n", encoding="utf-8")
        for caller, env in (("agent", self.agent), ("person", self.person)):
            self.env = dict(env)
            for argv in (("st",), ("l",), ("t",), ("s t",)):
                with self.subTest(caller=caller, argv=argv):
                    direct = self.direct(*argv)
                    through = self.jj(*argv)
                    self.assertEqual((through.returncode, through.stdout, through.stderr),
                                     (direct.returncode, direct.stdout, direct.stderr))
            for name in ("hex", "nope"):
                with self.subTest(caller=caller, argv=(name,)):
                    refused = self.jj(name)
                    self.assertEqual((refused.returncode, refused.stdout, refused.stderr),
                                     (1, "", f"jj shim: cannot resolve alias {name}. Nothing was changed.\n"))

    def test_an_alias_hidden_from_the_shims_reads_is_refused(self):
        # A layer scoped to `jj config` applies to the shim's `jj config list` reads and not to jj's own alias lookup.
        # Here it replaces the aliases table with a string written with TOML 1.1's \xHH escape: the shim's decoder
        # cannot read the whole listing, the read of p alone prints nothing, and jj expands p to a push of every
        # deletion. The shim refuses p before anything runs, an agent's or a person's, and the remote keeps clean.
        commit = self.commit("a", "clean", "clean", "clean")
        self.assert_pushed(self.push("-b", "clean"), commit)
        self.ok("bookmark", "delete", "clean")
        with Path(self.person["JJ_CONFIG"]).open("a", encoding="utf-8") as config:
            config.write('\n[aliases]\np = ["git", "push", "--deleted"]\n\n'
                         '[[--scope]]\n--when.commands = ["config"]\naliases = "\\x41"\n')
        self.assertEqual(self.direct("config", "list", "aliases.p").stdout, "")
        dry = self.direct(*self.push_config, "p", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("  bookmark: clean [delete from ", dry.stderr)
        self.push_command = ("p",)
        for caller, env in (("agent", self.agent), ("person", self.person)):
            with self.subTest(caller=caller):
                self.env = dict(env)
                result = self.push()
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, "", "jj shim: cannot resolve alias p. Nothing was changed.\n"))
                self.assertEqual(self.tip(self.origin, "clean"), commit)

    def test_an_agents_deep_push_alias_is_still_refused_at_the_cap(self):
        commit = self.commit("a", "clean", "clean", "b1")
        self.push_command = (self.alias_chain("p", 9, ["git", "push", "-b", "b1"]),)
        result = self.push()
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("alias expansion exceeds 8 levels", result.stderr)
        self.assertEqual(self.received(commit), [])

    # A person's alias: one past the cap (64 levels) is refused, push or not, with the whole message below and nothing
    # sent; one the shim reads within the cap runs as jj runs it, and a cycle gets jj's own error.

    def assert_person_refused_unpushed(self, result: subprocess.CompletedProcess[str], commit: str, why: str) -> None:
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", f"jj shim: {why}. Nothing was changed.\n"))
        self.assertEqual(self.received(commit), [])

    def test_a_persons_push_alias_past_64_levels_is_refused(self):
        self.as_person()
        commit = self.commit("a", "clean", "clean", "b1")
        self.push_command = (self.alias_chain("q", 66, ["git", "push", "-b", "b1"]),)
        self.assert_person_refused_unpushed(self.push(), commit, "alias expansion exceeds 64 levels")

    def test_a_persons_short_push_alias_gets_the_failed_reads_own_error(self):
        self.as_person()
        commit = self.commit("a", "clean", "clean", "b1")
        self.ok("config", "set", "--repo", "aliases.p", '["git", "push", "-b", "b1"]')
        self.failing_alias_read()
        self.push_command = ("p",)
        self.assert_failed_read_unpushed(self.push(), commit)

    def test_a_default_command_the_shim_cannot_read(self):
        # jj takes a string or a list of strings, and runs one that holds a NUL, which no argument the shim passes can
        # hold. The shim's decoder reads no such value, nor a value of another type, which jj itself rejects, and the
        # call is refused before anything runs, an agent's or a person's. A read that fails gets the read's own error
        # and status, for both, and pushes nothing.
        commit = self.commit("a", "clean", "clean", "b1")
        nul = r'["log", "-r", "@", "--no-graph", "-T", "commit_id ++ \"\u0000\""]'
        self.ok("config", "set", "--repo", "ui.default-command", nul)
        direct = self.direct(*self.push_config)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertRegex(direct.stdout, "^[0-9a-f]{40}\0$")
        for case, default in (("a NUL", nul), ("an integer", "3")):
            self.ok("config", "set", "--repo", "ui.default-command", default)
            for caller, env in (("agent", self.agent), ("person", self.person)):
                with self.subTest(case=case, caller=caller):
                    self.env = dict(env)
                    result = self.jj(*self.push_config)
                    self.assertEqual((result.returncode, result.stdout, result.stderr),
                                     (1, "", "jj shim: cannot read ui.default-command. Nothing was changed.\n"))
        self.ok("config", "set", "--repo", "ui.default-command", '["git", "push", "-b", "b1"]')
        self.failing_alias_read()
        for caller, env in (("agent", self.agent), ("person", self.person)):
            with self.subTest(case="a failed read", caller=caller):
                self.env = dict(env)
                self.assert_failed_read_unpushed(self.jj(*self.push_config), commit)

    def test_a_config_jj_cannot_read_gets_jjs_own_error(self):
        # jj stops at a config file it cannot parse and names the file and the line. The shim's own reads fail the same
        # way, of the aliases for st (one of jj's default aliases) and of ui.default-command for a bare jj, and the
        # caller gets jj's error and status, as from jj itself.
        self.ok("config", "set", "--repo", "aliases.l", '["log"]')
        path = Path(self.ok("config", "path", "--repo").strip())
        self.assertTrue(path.is_file(), path)
        with path.open("a", encoding="utf-8") as config:
            config.write("[ui\n")
        for caller, env in (("agent", self.agent), ("person", self.person)):
            self.env = dict(env)
            for argv in (("st",), ()):
                with self.subTest(caller=caller, argv=argv):
                    direct = self.direct(*argv)
                    self.assertEqual(direct.returncode, 1, direct.stderr)
                    self.assertIn("Config error: Configuration cannot be parsed as TOML document", direct.stderr)
                    self.assertIn(str(path), direct.stderr)
                    through = self.jj(*argv)
                    self.assertEqual((through.returncode, through.stdout, through.stderr),
                                     (direct.returncode, direct.stdout, direct.stderr))

    def test_a_persons_deep_non_push_alias_runs_unchanged(self):
        self.as_person()
        first = self.alias_chain("l", 9, ["log", "-r", "@", "--no-graph", "-T", "commit_id"])
        direct = self.direct(first)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        through = self.jj(first)
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_a_persons_builtin_runs_without_any_alias_work(self):
        # A builtin other than `git` is no push and needs no alias probe: it runs even where the probe fails.
        self.as_person()
        self.failing_alias_read()
        argv = ["log", "-r", "@", "--no-graph", "-T", "commit_id"]
        direct = self.direct(*argv)
        through = self.jj(*argv)
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_a_persons_cyclic_alias_gets_jjs_own_error_and_pushes_nothing(self):
        self.as_person()
        commit = self.commit("a", "clean", "clean", "b1")
        self.ok("config", "set", "--repo", "aliases.c1", '["c2", "git", "push", "-b", "b1"]')
        self.ok("config", "set", "--repo", "aliases.c2", '["c1"]')
        direct = self.direct("c1")
        self.assertNotEqual(direct.returncode, 0, direct.stderr)
        through = self.jj("c1")
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))
        self.assertNotIn("jj shim", through.stderr)
        self.assertEqual(self.received(commit), [])

    # Every other command runs as jj and git run it.

    def test_nonpush_unchanged(self):
        argv = ["log", "-r", "@", "--no-graph", "-T", "commit_id"]
        direct = self.direct(*argv)
        through = self.jj(*argv)
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_nonpush_alias_is_unchanged(self):
        self.ok("config", "set", "--repo", "aliases.l", '["log", "-r", "@", "--no-graph", "-T", "commit_id"]')
        direct = self.direct("l")
        through = self.jj("l")
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_a_default_command_runs_as_jj_runs_it(self):
        # Unset, jj runs log and prints a hint; a list is the command's words; a string is one word, here an alias. The
        # last list holds a literal string, which the shim's decoder reads.
        self.ok("config", "set", "--repo", "aliases.l", '["log", "-r", "@", "--no-graph", "-T", "commit_id"]')
        for default in (None, '["log", "-r", "@", "--no-graph", "-T", "commit_id"]', '"l"',
                        """["log", "-r", "@", "--no-graph", "-T", 'commit_id ++ "\\n"']"""):
            with self.subTest(default=default):
                if default is not None:
                    self.ok("config", "set", "--repo", "ui.default-command", default)
                direct = self.direct()
                self.assertEqual(direct.returncode, 0, direct.stderr)
                self.assertEqual("ui.default-command" in direct.stderr, default is None, direct.stderr)
                through = self.jj()
                self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))
        # jj runs no default command where its parse finds a word or a request for help or the version: a lone `-` is a
        # word, and no command jj has; a bundle of short options that starts with -h or -V asks for help or the
        # version; and so does -h, --help, -V or --version as a word of its own, whatever comes before it.
        self.ok("config", "set", "--repo", "ui.default-command", '"log"')
        for argv in (("-",), ("-hV",), ("-Vh",), ("--limit", "1", "--help")):
            with self.subTest(default="log", argv=argv):
                direct = self.direct(*argv)
                through = self.jj(*argv)
                self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_jjs_default_aliases_still_run(self):
        # st and ci are jj's default aliases of status and commit, which the shim resolves as jj does.
        (self.repo / "a").write_text("a\n", encoding="utf-8")
        through = self.jj("st")
        direct = self.direct("st")
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))
        self.assertIn("A a\n", through.stdout)
        self.ok("ci", "-m", "x")
        self.assertEqual(self.ok("log", "--no-graph", "-r", "@-", "-T", "description"), "x\n")
        self.assertEqual(self.ok("diff", "-r", "@-", "--name-only"), "a\n")

    def test_a_table_form_alias_named_like_a_default_alias_runs_as_jj_runs_it(self):
        # A table whose `definition` is the list replaces jj's default st as the list form does; jj ignores its `doc`.
        self.ok("config", "set", "--repo", "aliases.st.definition", '["log", "-r", "@", "--no-graph", "-T", "commit_id"]')
        self.ok("config", "set", "--repo", "aliases.st.doc", '"the working copy\'s commit"')
        direct = self.direct("st")
        self.assertEqual(direct.returncode, 0, direct.stderr)
        through = self.jj("st")
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))
        # With `enabled = false` jj has no alias st and runs nothing. The shim's decoder reads no alias from it, and the
        # call is refused, an agent's or a person's.
        self.ok("config", "set", "--repo", "aliases.st.enabled", "false")
        direct = self.direct("st")
        self.assertIn("unrecognized subcommand 'st'", direct.stderr)
        for caller, env in (("agent", self.agent), ("person", self.person)):
            with self.subTest(caller=caller):
                self.env = dict(env)
                disabled = self.jj("st")
                self.assertEqual((disabled.returncode, disabled.stdout, disabled.stderr),
                                 (1, "", "jj shim: cannot resolve alias st. Nothing was changed.\n"))

    def test_a_users_alias_of_a_name_jj_keeps_runs_jjs_own_command(self):
        # jj warns of a user's alias of one of its commands, or of an alias jj gives one, and runs its own command.
        for name in ("arrange", "converge", "run", "debug", "obslog", "evolution-log"):
            with self.subTest(name=name):
                self.ok("config", "set", "--repo", f"aliases.{name}", '["log", "-r", "@", "--no-graph", "-T", "commit_id"]')
                direct = self.direct(name, "--help")
                self.assertEqual(direct.returncode, 0, direct.stderr)
                through = self.jj(name, "--help")
                self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_push_help_is_unchanged_outside_repository(self):
        direct = self.direct("git", "push", "--help", cwd=self.root)
        through = self.jj("git", "push", "--help", cwd=self.root)
        self.assertEqual((through.returncode, through.stdout, through.stderr), (direct.returncode, direct.stdout, direct.stderr))

    def test_other_commands_are_untouched(self):
        self.commit("a", "clean", "clean", "b1")
        (self.repo / "untracked.txt").write_text("u\n", encoding="utf-8")
        self.calls.unlink(missing_ok=True)
        via = self.launch(["git", "status", "--porcelain"], cwd=self.repo, env=self.env)
        direct = self.launch(["/usr/bin/git", "status", "--porcelain"], cwd=self.repo, env=self.env)
        self.assertEqual((via.returncode, via.stdout, via.stderr), (direct.returncode, direct.stdout, direct.stderr))
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["status --porcelain"],
                         "git status must reach git once, unchanged")
        argv = ["log", "--no-graph", "-r", "::@", "-T", "commit_id ++ ' ' ++ description.first_line() ++ '\\n'"]
        via = self.jj(*argv)
        direct = self.direct(*argv)
        self.assertEqual((via.returncode, via.stdout), (direct.returncode, direct.stdout))


if __name__ == "__main__":
    unittest.main()
