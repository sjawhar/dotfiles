#!/usr/bin/env python3
"""Every `bq query` an agent session runs carries the label session:<session id>, whichever launcher started it.

BigQuery's job list then says which session ran a query. shims/bq adds the label: scripts/agent-session (every host
launcher) and session_env in scripts/agentbox (every box) both put shims/ first on PATH, and omp's session-env
extension exports OMP_SESSION_ID when the session starts. The label is not a line in ~/.bigqueryrc, because bq exits 1
on a label key given twice, in the file and on the command line, and the sessions of a dev box share one home.

Technique: a stand-in for the real bq prints the arguments it gets, each ended by a NUL. Each case runs once per
launcher. agent-session launches a stand-in agent that runs bq; session_env is sourced from scripts/agentbox, and bq
runs in the environment its `-e` arguments give, as test_agent_session_gcloud_file_logging.py reads them.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
USER = "agent-session-bq-label-test-user"
SID = "01a263d1-951d-7632-a688-6e6699db75bf"
OLD_SID = "01a1f00d-0000-7000-8000-00000000a001"
LABEL = f"--label=session:{SID}"
SQL = "select 1"
SESSION_VARIABLES = ("OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "DISPATCH_SESSION_ID", "BIGQUERYRC")
REAL_BQ = 'for arg in "$@"; do printf "%s\\0" "$arg"; done'


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class Launcher:
    """The cases; each subclass runs them in the environment of one launcher."""

    class Cases(unittest.TestCase):
        root: Path
        home: Path

        def setUp(self) -> None:
            self.root = Path(tempfile.mkdtemp(prefix="agent-session-bq-label-"))
            self.addCleanup(shutil.rmtree, self.root)
            self.home = self.root / "home"
            self.home.mkdir()

        def run_in_session(self, command: str) -> subprocess.CompletedProcess[str]:
            raise NotImplementedError

        def bq(self, *args: str, **session: str) -> list[str]:
            """The arguments the real bq gets when a session with the variables SESSION runs `bq ARGS`. The shim itself
            prints nothing."""
            exports = "".join(f"export {name}={shlex.quote(value)}; " for name, value in session.items())
            result = self.run_in_session(f"unset {' '.join(SESSION_VARIABLES)}; {exports}bq {shlex.join(args)}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("shims/bq", result.stderr)
            return result.stdout.split("\0")[:-1]

        def rc(self, text: str) -> Path:
            path = self.home / ".bigqueryrc"
            path.write_text(text, encoding="utf-8")
            return path

        def test_a_query_in_a_fresh_home_gets_the_label_and_no_file_is_written(self) -> None:
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, SQL])
            self.assertFalse((self.home / ".bigqueryrc").exists())

        def test_flags_before_the_command_keep_their_place(self) -> None:
            before = ["--project_id", "theorem-app-spend", "--format=json", "--quiet"]
            self.assertEqual(self.bq(*before, "query", "--nouse_legacy_sql", SQL, OMP_SESSION_ID=SID),
                             [*before, "query", LABEL, "--nouse_legacy_sql", SQL])

        def test_a_file_with_other_flags_and_a_query_section_is_left_as_it_is(self) -> None:
            text = "--project_id=example\n[query]\n--use_legacy_sql=false\n--label=team:x\n[ls]\n--label=session:not-query\n"
            path = self.rc(text)
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, SQL])
            self.assertEqual(path.read_text(encoding="utf-8"), text)

        def test_a_session_label_in_the_file_gets_no_second_one(self) -> None:
            text = f"[query]\n--label=session:{OLD_SID}\n"
            path = self.rc(text)
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", SQL])
            self.assertEqual(path.read_text(encoding="utf-8"), text)

        def test_the_file_bq_reads_is_the_file_checked(self) -> None:
            named = self.root / "named-bigqueryrc"
            named.write_text("[query]\nlabel = session:mine\n", encoding="utf-8")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID, BIGQUERYRC=str(named)), ["query", SQL])
            flag = f"--bigqueryrc={named}"
            self.assertEqual(self.bq(flag, "query", SQL, OMP_SESSION_ID=SID), [flag, "query", SQL])

        def test_an_empty_bigqueryrc_flag_leaves_the_variables_file(self) -> None:
            named = self.root / "named-bigqueryrc"
            for flag in (["--bigqueryrc="], ["--bigqueryrc", ""]):
                with self.subTest(flag=flag):
                    named.write_text("[query]\n--label=session:mine\n", encoding="utf-8")
                    self.assertEqual(self.bq(*flag, "query", SQL, OMP_SESSION_ID=SID, BIGQUERYRC=str(named)),
                                     [*flag, "query", SQL])
                    named.write_text("[query]\n--label=team:x\n", encoding="utf-8")
                    self.assertEqual(self.bq(*flag, "query", SQL, OMP_SESSION_ID=SID, BIGQUERYRC=str(named)),
                                     [*flag, "query", LABEL, SQL])

        def test_a_bigqueryrc_flag_after_query_does_not_change_the_file_checked(self) -> None:
            """bq has read the file's [query] section by the time it parses the flags after `query`."""
            named = self.root / "named-bigqueryrc"
            for flag in ([f"--bigqueryrc={named}"], ["--bigqueryrc", str(named)]):
                with self.subTest(flag=flag):
                    named.write_text("[query]\n--label=session:mine\n", encoding="utf-8")
                    self.rc("[query]\n--label=team:x\n")
                    self.assertEqual(self.bq("query", *flag, SQL, OMP_SESSION_ID=SID), ["query", LABEL, *flag, SQL])
                    named.write_text("", encoding="utf-8")
                    self.rc(f"[query]\n--label=session:{OLD_SID}\n")
                    self.assertEqual(self.bq("query", *flag, SQL, OMP_SESSION_ID=SID), ["query", *flag, SQL])

        def test_the_last_label_line_of_the_file_counts_as_in_bq(self) -> None:
            session, team = f"--label=session:{OLD_SID}", "--label=team:x"
            self.rc(f"[query]\n{session}\n{team}\n")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, SQL])
            self.rc(f"[query]\n{team}\n{session}\n")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", SQL])

        def test_a_last_line_with_no_newline_is_read(self) -> None:
            self.rc(f"[query]\n--label=session:{OLD_SID}")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", SQL])

        def test_a_key_that_starts_with_session_is_another_label(self) -> None:
            self.assertEqual(self.bq("query", "--label=session_id:x", SQL, OMP_SESSION_ID=SID),
                             ["query", LABEL, "--label=session_id:x", SQL])
            self.rc("[query]\n--label=session_id:x\n")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, SQL])

        def test_a_file_that_cannot_be_read_is_passed_over_in_silence(self) -> None:
            """bq() fails a case in which the shim prints an error."""
            unreadable = self.root / "unreadable"
            unreadable.write_text("[query]\n--label=team:x\n", encoding="utf-8")
            unreadable.chmod(0)
            for path in (self.root / "missing", self.root, unreadable):
                with self.subTest(path=path.name):
                    self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID, BIGQUERYRC=str(path)),
                                     ["query", LABEL, SQL])

        def test_with_no_home_and_no_file_named_nothing_is_added(self) -> None:
            """bq then reads the account's own home, which the shim does not look up."""
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID, HOME=""), ["query", SQL])
            named = self.root / "named-bigqueryrc"
            named.write_text("", encoding="utf-8")
            self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID, HOME="", BIGQUERYRC=str(named)),
                             ["query", LABEL, SQL])

        def test_a_flagfile_gets_no_label(self) -> None:
            """The file may set a session label, and bq exits 1 on a second one."""
            for args in (["--flagfile=flags", "query", SQL], ["--flagfile", "flags", "query", SQL],
                         ["query", "--flagfile=flags", SQL], ["query", SQL, "--flagfile", "flags"]):
                with self.subTest(args=args):
                    self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID), args)

        def test_the_value_of_a_flag_before_the_command_is_not_the_command(self) -> None:
            for flag, value in (("-v", "1"), ("--verbosity", "1"), ("--stderrthreshold", "info"), ("--log_dir", "logs"),
                                ("--logger_levels", "a:INFO"), ("--profile_file", "profile"), ("--undefok", "other")):
                with self.subTest(flag=flag):
                    self.assertEqual(self.bq(flag, value, "query", SQL, OMP_SESSION_ID=SID),
                                     [flag, value, "query", LABEL, SQL])

        def test_every_argument_reaches_bq_as_it_was_given(self) -> None:
            """This checks only that the shim passes the arguments on unchanged. bq itself refuses the last case, SQL that
            starts with `--`, with or without the shim."""
            for rest in (["--", SQL], ["""select "a", 'it''s', `b`, $HOME, \\"""], ["select 1,\n  2\n"], ["*"],
                         ["select * from d.t where x like '[ab]?'"], [""], ["", SQL, ""],
                         ["--", "--label=session:note\nselect 1"]):
                with self.subTest(rest=rest):
                    self.assertEqual(self.bq("query", *rest, OMP_SESSION_ID=SID), ["query", LABEL, *rest])
                    self.assertEqual(self.bq("query", *rest), ["query", *rest])
                    self.assertEqual(self.bq("ls", *rest, OMP_SESSION_ID=SID), ["ls", *rest])

        def test_a_session_label_on_the_command_line_gets_no_second_one(self) -> None:
            for given in (["--label=session:mine"], ["--label", "session:mine"], ["-label=session:mine"]):
                for args in (["query", *given, SQL], ["query", SQL, *given]):
                    with self.subTest(args=args):
                        self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID), args)

        def test_another_label_on_the_command_line_is_kept_beside_it(self) -> None:
            self.assertEqual(self.bq("query", "--label=team:x", SQL, OMP_SESSION_ID=SID),
                             ["query", LABEL, "--label=team:x", SQL])

        def test_a_missing_or_invalid_id_adds_nothing(self) -> None:
            self.assertEqual(self.bq("query", SQL), ["query", SQL])
            for sid in ("", "Upper-Case", "has space", "a:b", "x" * 64):
                with self.subTest(sid=sid):
                    self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=sid), ["query", SQL])

        def test_other_harnesses_ids_are_used_when_omp_has_none(self) -> None:
            for name in ("CLAUDE_CODE_SESSION_ID", "DISPATCH_SESSION_ID"):
                with self.subTest(name=name):
                    self.assertEqual(self.bq("query", SQL, **{name: SID}), ["query", LABEL, SQL])

        def test_other_commands_are_untouched(self) -> None:
            for args in (["ls", "query"], ["show", "--format=json", "d.query"], ["--project_id", "query", "ls"],
                         ["--quiet", "ls", "query"], ["version"], []):
                with self.subTest(args=args):
                    self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID), args)


class AgentSessionBqLabel(Launcher.Cases):
    dotfiles: Path
    bin: Path
    nvme: Path

    def setUp(self) -> None:
        super().setUp()
        self.dotfiles = self.root / "dotfiles"
        for name in ("scripts", "shims", "agent-spend"):
            (self.dotfiles / name).mkdir(parents=True)
        executable(self.dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", self.dotfiles / "scripts")
        shutil.copy(DOTFILES / "shims" / "bq", self.dotfiles / "shims")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        executable(self.bin / "bq", REAL_BQ)
        self.nvme = self.root / "nvme" / USER
        self.nvme.mkdir(parents=True)

    def run_in_session(self, command: str) -> subprocess.CompletedProcess[str]:
        agent = self.root / "omp"
        executable(agent, command)
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "USER": USER,
            "DOTFILES_DIR": str(self.dotfiles),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(self.nvme),
        }
        return subprocess.run([str(DOTFILES / "scripts" / "agent-session"), str(agent)], env=env, cwd=self.root,
                              capture_output=True, text=True, timeout=300, check=False)


class AgentboxBqLabel(Launcher.Cases):
    """The box's PATH names $DOTFILES_DIR/scripts after shims/, so the stand-in bq is put there, in a checkout made of
    links to this one."""

    box_env: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        dotfiles = self.root / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        for entry in DOTFILES.iterdir():
            if entry.name not in ("scripts", ".git"):
                (dotfiles / entry.name).symlink_to(entry)
        for entry in (DOTFILES / "scripts").iterdir():
            (dotfiles / "scripts" / entry.name).symlink_to(entry)
        executable(dotfiles / "scripts" / "bq", REAL_BQ)
        env = {**os.environ, "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"), "AGENTBOX_BOX": "",
               "AGENTBOX_HOST": "sami-devbox", "AGENTBOX_BOXES": str(self.root / "boxes"),
               "AGENTBOX_DISKS": str(self.root / "disks"), "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
               "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"), "DOTFILES_DIR": str(dotfiles)}
        body = ("NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; "
                "session_env agentbox-bqlabeltest")
        result = subprocess.run(["bash", "-c", f"source {shlex.quote(str(AGENTBOX))}\n{body}"], env=env, text=True,
                                capture_output=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.box_env = dict(line.split("=", 1) for line in result.stdout.splitlines() if line != "-e" and "=" in line)
        self.assertTrue(self.box_env["PATH"].startswith(f"{dotfiles}/shims:"), self.box_env["PATH"])

    def run_in_session(self, command: str) -> subprocess.CompletedProcess[str]:
        env = {name: self.box_env[name] for name in ("HOME", "PATH", "DOTFILES_DIR")}
        return subprocess.run(["bash", "-c", command], env=env, cwd=self.root, capture_output=True, text=True,
                              timeout=60, check=False)


if __name__ == "__main__":
    unittest.main()
