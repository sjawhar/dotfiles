#!/usr/bin/env python3
"""Every `bq query` an agent session runs carries the label session:<session id> and a cap on the bytes it may bill,
whichever launcher started it.

BigQuery's job list then says which session ran a query. shims/bq adds the label: scripts/agent-session (every host
launcher) and session_env in scripts/agentbox (every box) both put shims/ first on PATH, and omp's session-env
extension exports OMP_SESSION_ID when the session starts. The label is not a line in ~/.bigqueryrc, because bq exits 1
on a label key given twice, in the file and on the command line, and the sessions of a dev box share one home.

The cap is --maximum_bytes_billed=50000000000, unless the command, a --flagfile or the bigqueryrc file sets one. When a
query with the shim's cap exits 1, the shim names the flag on stderr, since bq's message for a refused query does not.

Technique: a stand-in for the real bq prints the arguments it gets, each ended by a NUL. The cases run through
agent-session, which launches a stand-in agent that runs bq. One more shows that a box's session reaches the shim:
session_env is sourced from scripts/agentbox, and bq runs in the environment its `-e` arguments give, as
test_agent_session_gcloud_file_logging.py reads them.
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
LABEL = f"--label=session:{SID}"
CAP = "--maximum_bytes_billed=50000000000"
SQL = "select 1"
SESSION_VARIABLES = ("OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "DISPATCH_SESSION_ID")
REAL_BQ = 'for arg in "$@"; do printf "%s\\0" "$arg"; done'


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class BqLabelCase(unittest.TestCase):
    """How a case runs bq in a session; each subclass gives the environment of one launcher."""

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


class AgentSessionBqLabel(BqLabelCase):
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

    def test_a_query_in_a_fresh_home_gets_the_label_and_no_file_is_written(self) -> None:
        self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, CAP, SQL])
        self.assertFalse((self.home / ".bigqueryrc").exists())

    def test_flags_before_the_command_keep_their_place(self) -> None:
        before = ["--project_id", "theorem-app-spend", "--format=json", "--quiet"]
        self.assertEqual(self.bq(*before, "query", "--nouse_legacy_sql", SQL, OMP_SESSION_ID=SID),
                         [*before, "query", LABEL, CAP, "--nouse_legacy_sql", SQL])

    def test_a_key_that_starts_with_session_is_another_label(self) -> None:
        self.assertEqual(self.bq("query", "--label=session_id:x", SQL, OMP_SESSION_ID=SID),
                         ["query", LABEL, CAP, "--label=session_id:x", SQL])

    def test_the_value_of_a_flag_before_the_command_is_not_the_command(self) -> None:
        for flag, value in (("-v", "1"), ("--verbosity", "1"), ("--stderrthreshold", "info"), ("--log_dir", "logs"),
                            ("--logger_levels", "a:INFO"), ("--profile_file", "profile"), ("--undefok", "other")):
            with self.subTest(flag=flag):
                self.assertEqual(self.bq(flag, value, "query", SQL, OMP_SESSION_ID=SID),
                                 [flag, value, "query", LABEL, CAP, SQL])

    def test_every_argument_reaches_bq_as_it_was_given(self) -> None:
        """This checks only that the shim passes the arguments on unchanged. bq itself refuses the last case, SQL that
        starts with `--`, with or without the shim."""
        for rest in (["--", SQL], ["""select "a", 'it''s', `b`, $HOME, \\"""], ["select 1,\n  2\n"], ["*"],
                     ["select * from d.t where x like '[ab]?'"], [""], ["", SQL, ""],
                     ["--", "--label=session:note\nselect 1"]):
            with self.subTest(rest=rest):
                self.assertEqual(self.bq("query", *rest, OMP_SESSION_ID=SID), ["query", LABEL, CAP, *rest])
                self.assertEqual(self.bq("query", *rest), ["query", *rest])
                self.assertEqual(self.bq("ls", *rest, OMP_SESSION_ID=SID), ["ls", *rest])

    def test_a_session_label_on_the_command_line_gets_no_second_one(self) -> None:
        for given in (["--label=session:mine"], ["--label", "session:mine"], ["-label=session:mine"]):
            for args in (["query", *given, SQL], ["query", SQL, *given]):
                with self.subTest(args=args):
                    self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID), ["query", CAP, *args[1:]])

    def test_a_session_label_in_a_file_gets_no_second_one(self) -> None:
        labels, rc = self.root / "labels", self.root / "labels.rc"
        labels.write_text("--label\nsession:mine\n", encoding="utf-8")
        rc.write_text("[query]\nlabel = session:mine\n", encoding="utf-8")
        for args, env in ((["query", f"--flagfile={labels}", SQL], {}), (["query", SQL], {"BIGQUERYRC": str(rc)})):
            with self.subTest(args=args, env=env):
                self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID, **env), ["query", CAP, *args[1:]])

    def test_another_label_on_the_command_line_is_kept_beside_it(self) -> None:
        self.assertEqual(self.bq("query", "--label=team:x", SQL, OMP_SESSION_ID=SID),
                         ["query", LABEL, CAP, "--label=team:x", SQL])

    def test_a_missing_or_invalid_id_adds_nothing(self) -> None:
        self.assertEqual(self.bq("query", SQL), ["query", SQL])
        for sid in ("", "Upper-Case", "has space", "a:b", "x" * 64):
            with self.subTest(sid=sid):
                self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=sid), ["query", SQL])

    def test_other_harnesses_ids_are_used_when_omp_has_none(self) -> None:
        for name in ("CLAUDE_CODE_SESSION_ID", "DISPATCH_SESSION_ID"):
            with self.subTest(name=name):
                self.assertEqual(self.bq("query", SQL, **{name: SID}), ["query", LABEL, CAP, SQL])

    def test_other_commands_are_untouched(self) -> None:
        for args in (["ls", "query"], ["show", "--format=json", "d.query"], ["--project_id", "query", "ls"],
                     ["--quiet", "ls", "query"], ["version"], []):
            with self.subTest(args=args):
                self.assertEqual(self.bq(*args, OMP_SESSION_ID=SID), args)

    def test_the_callers_own_cap_wins(self) -> None:
        for given in (["--maximum_bytes_billed=7"], ["--maximum_bytes_billed", "7"]):
            for args in ([*given, SQL], [SQL, *given]):
                with self.subTest(args=args):
                    self.assertEqual(self.bq("query", *args, OMP_SESSION_ID=SID), ["query", LABEL, *args])

    def test_a_cap_in_the_bigqueryrc_file_wins(self) -> None:
        strict, other = self.root / "strict.rc", self.root / "other.rc"
        strict.write_text("[query]\n--maximum_bytes_billed=7\n", encoding="utf-8")
        other.write_text("--maximum_bytes_billed=7\n[query]\n# --maximum_bytes_billed=7\n", encoding="utf-8")
        for before, env, added in (([f"--bigqueryrc={strict}"], {}, []), (["--bigqueryrc", str(strict)], {}, []),
                                   ([], {"BIGQUERYRC": str(strict)}, []),
                                   ([f"--bigqueryrc={other}"], {"BIGQUERYRC": str(strict)}, [CAP])):
            with self.subTest(before=before, env=env):
                self.assertEqual(self.bq(*before, "query", SQL, OMP_SESSION_ID=SID, **env),
                                 [*before, "query", LABEL, *added, SQL])
        shutil.copy(strict, self.home / ".bigqueryrc")
        self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, SQL])

    def test_the_flag_is_named_only_when_a_query_with_the_shims_cap_exits_1(self) -> None:
        limits, nested, other = self.root / "limits", self.root / "nested", self.root / "other"
        limits.write_text("--maximum_bytes_billed=7\n", encoding="utf-8")
        nested.write_text(f"--flagfile={limits}\n", encoding="utf-8")
        other.write_text("--nouse_legacy_sql\n", encoding="utf-8")
        for given, status, added in (("", 1, 1), (f"--flagfile={other}", 1, 1), ("", 2, 0), (CAP, 1, 0),
                                     (f"--flagfile={limits}", 1, 0), (f"--flagfile {nested}", 1, 0),
                                     (f"--flagfile=<(cat {limits})", 1, 0)):
            with self.subTest(given=given, status=status):
                executable(self.bin / "bq", f"exit {status}")
                result = self.run_in_session(f"export OMP_SESSION_ID={SID}; bq query {given} 'select 1'")
                self.assertEqual(result.returncode, status)
                self.assertEqual(result.stderr.count(f"bq shim: added its default {CAP}"), added, result.stderr)

    def test_a_flagfile_is_read_as_bq_reads_it(self) -> None:
        """bq 2.1.42 takes the limit of 7 in each case."""
        executable(self.bin / "bq", f"{REAL_BQ}; exit 1")
        strict, limits, flags = self.root / "strict.rc", self.root / "limits", self.root / "flags"
        strict.write_text("[query]\n--maximum_bytes_billed=7\n", encoding="utf-8")
        limits.write_text("--maximum_bytes_billed=7\n", encoding="utf-8")
        given = f"--flagfile={flags}"
        for text, args in ((f"--bigqueryrc={strict}\r\n", [given, "query", LABEL, SQL]),
                           (f"--bigqueryrc\n\n{strict}\n", [given, "query", LABEL, SQL]),
                           (f"--bigqueryrc\n# comment\n// comment\n{strict}\n", [given, "query", LABEL, SQL]),
                           (f"--flagfile={flags}\n--flagfile={limits}\n", ["query", LABEL, given, SQL])):
            with self.subTest(text=text):
                flags.write_text(text, encoding="utf-8")
                command = shlex.join(arg for arg in args if arg != LABEL)
                result = self.run_in_session(f"export OMP_SESSION_ID={SID}; bq {command}")
                self.assertEqual((result.returncode, result.stdout.split("\0")[:-1]), (1, args), result.stderr)
                self.assertNotIn("bq shim", result.stderr)

    def test_white_space_and_a_nul_are_read_as_bq_reads_them(self) -> None:
        """bq 2.1.42 takes the limit of 7 in each case. It trims with str.strip(), but not the name in `--flagfile x`."""
        executable(self.bin / "bq", f"{REAL_BQ}; exit 1")
        pad = "".join(char for char in map(chr, range(0x3001)) if char.isspace() and char not in "\r\n")
        limit, rc, flags = "--maximum_bytes_billed=7", self.root / "strict.rc", self.root / "flags"
        plain = f"[query]\n{limit}\n"
        for rc_text, flags_text, name, before in (
                (f"[query]\n\u00a0{limit}\n", "", "flags", [f"--bigqueryrc={rc}"]),
                (f"[query]\n{pad}--maximum_bytes_billed{pad}=7\n", "", "flags", [f"--bigqueryrc={rc}"]),
                (f"{pad}[query]{pad}\n{limit}\n", "", "flags", [f"--bigqueryrc={rc}"]),
                (plain, f"--bigqueryrc={rc}{pad}\n", "flags", [f"--flagfile={flags}"]),
                (plain, f"--bigqueryrc={rc}\n", "flags ", ["--flagfile", f"{flags} "]),
                (plain, f"--bigqueryrc={rc}\n#\0\n", "flags", [f"--flagfile={flags}"])):
            with self.subTest(rc=rc_text, flags=flags_text, before=before):
                rc.write_text(rc_text, encoding="utf-8")
                flags.write_text("", encoding="utf-8")
                (self.root / name).write_text(flags_text, encoding="utf-8")
                command = shlex.join([*before, "query", SQL])
                result = self.run_in_session(f"export OMP_SESSION_ID={SID}; bq {command}")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout.split("\0")[:-1], [*before, "query", LABEL, SQL])
                self.assertNotRegex(result.stderr, "bq shim|shims/bq")

    def test_the_value_of_an_option_is_not_an_option(self) -> None:
        """bq 2.1.42 takes the limit of 7 from strict.rc in the cases without CAP, and no limit in the others."""
        strict, other, flags = self.root / "strict.rc", self.root / "other.rc", self.root / "flags"
        limits = self.root / "limits"
        strict.write_text("[query]\n--maximum_bytes_billed=7\n", encoding="utf-8")
        limits.write_text("--maximum_bytes_billed=7\n", encoding="utf-8")
        other.write_text("", encoding="utf-8")
        flags.write_text(f"--request_reason\n--bigqueryrc={other}\n", encoding="utf-8")
        limit, rc = "--maximum_bytes_billed=7", {"BIGQUERYRC": str(strict)}
        for before, after, env, added in (
                (["--request_reason", f"--bigqueryrc={other}"], [], rc, []),
                ([f"--flagfile={flags}"], [], rc, []),
                ([f"--request_reason=--bigqueryrc={other}"], [], rc, []),
                (["--request_reason", limit], [], {}, [CAP]),
                ([], ["--display_name", limit], {}, [CAP]),
                (["--undefok=maximum_bytes_billed", limit], [], {}, [CAP]),
                ([], ["--undefok", "flagfile", f"--flagfile={limits}"], {}, [CAP])):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.bq(*before, "query", *after, SQL, OMP_SESSION_ID=SID, **env),
                                 [*before, "query", LABEL, *added, *after, SQL])

    def test_a_flagfile_can_end_with_an_option_that_takes_the_next_argument(self) -> None:
        flags = self.root / "flags"
        for option, value in (("--project_id", "my-project"), ("--request_reason", "query"),
                              ("--bigqueryrc", "none.rc")):
            with self.subTest(option=option):
                flags.write_text(f"{option}\n", encoding="utf-8")
                before = [f"--flagfile={flags}", value]
                self.assertEqual(self.bq(*before, "query", SQL, OMP_SESSION_ID=SID),
                                 [*before, "query", LABEL, CAP, SQL])
                self.assertEqual(self.bq(*before, "ls", OMP_SESSION_ID=SID), [*before, "ls"])

    def test_a_query_after_a_lone_double_dash_gets_the_label_and_the_cap(self) -> None:
        for before in (["--"], ["--", "--project_id", "my-project"], ["--quiet", "--", "--"]):
            with self.subTest(before=before):
                self.assertEqual(self.bq(*before, "query", SQL, OMP_SESSION_ID=SID),
                                 [*before, "query", LABEL, CAP, SQL])

    def test_a_flagfile_that_holds_the_command_or_is_a_pipe_comes_from_the_shim(self) -> None:
        """The stand-in puts the lines of a flagfile that it gets from the shim in the place of the argument."""
        executable(self.bin / "bq", 'for arg in "$@"; do case "$arg" in --flagfile=/proc/*) while read -r line; do '
                                    '[[ -z "$line" ]] || printf "%s\\0" "$line"; done <"${arg#*=}" ;; '
                                    '*) printf "%s\\0" "$arg" ;; esac; done')
        flags, limit = self.root / "flags", "--maximum_bytes_billed=7"
        for text, command, expected in (
                ("query\n", f"bq --flagfile={flags} x", ["query", LABEL, CAP, "x"]),
                ("--quiet\n# comment\nquery\n--dry_run\nx\n", f"bq --flagfile {flags}",
                 ["--quiet", "query", LABEL, CAP, "--dry_run", "x", "--flagfile="]),
                (f"query\n{limit}\n", f"bq --flagfile={flags} x", ["query", LABEL, limit, "x"]),
                ("--project_id\n", f"bq --flagfile=<(cat {flags}) p query x",
                 ["--project_id", "p", "query", LABEL, CAP, "x"]),
                (f"{limit}\n", f"bq query --flagfile=/dev/stdin x < <(cat {flags})", ["query", LABEL, limit, "x"]),
                ("--quiet\n--flagfile=/dev/stdin\n", f"bq --flagfile={flags} x < <(echo query)",
                 ["--quiet", "query", LABEL, CAP, "x"]),
                ("--quiet\n", f"bq --flagfile=/dev/stdin ls < <(cat {flags})", ["--quiet", "ls"])):
            with self.subTest(text=text, command=command):
                flags.write_text(text, encoding="utf-8")
                result = self.run_in_session(f"export OMP_SESSION_ID={SID}; {command}")
                self.assertEqual((result.returncode, result.stdout.split("\0")[:-1]), (0, expected), result.stderr)
                self.assertNotIn("shims/bq", result.stderr)

    def test_bq_writes_to_the_callers_stdout_and_its_exit_status_is_kept(self) -> None:
        executable(self.bin / "bq", "trap '' PIPE; echo one || exit 1; sleep 0.2; echo two || exit 1")
        log = self.root / "log"
        for redirection, status in (("", 0), ("| head -n 1", 1), ("2>&1 | head -n 1", 1), (f"3>{log} >&-", 1)):
            with self.subTest(redirection=redirection):
                result = self.run_in_session(f"export OMP_SESSION_ID={SID}; set -o pipefail; bq query x {redirection}")
                self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(log.read_text(encoding="utf-8"), "")


class AgentboxBqLabel(BqLabelCase):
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

    def test_a_query_in_a_box_gets_the_label(self) -> None:
        self.assertEqual(self.bq("query", SQL, OMP_SESSION_ID=SID), ["query", LABEL, CAP, SQL])


if __name__ == "__main__":
    unittest.main()
