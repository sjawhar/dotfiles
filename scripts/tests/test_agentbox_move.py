#!/usr/bin/env python3
"""`agentbox move` takes the sessions already running on this host into boxes (dispatch://INFRA-702).

`agentbox new` starts a box for a NEW session. `move` reads every live top-level omp outside a
box, works out the box each one would get, and relaunches its pane into `agentbox new <spec> --
omp --resume <id>`, waking it over Envoy. The three things that decide whether a window of about a hundred sessions
is safe are tested here:

* the SPEC a working directory gets. A move never names a repo: a clone would give the session a
  tree that is not the one it has (no uncommitted changes, no index, and none of the other 17
  sessions' work in the same checkout). `$SRC` is already bind-mounted into every box, so a
  checkout or a worktree under it needs no `--dir` beyond the working directory itself, while a
  tree outside `$SRC` needs its root and its git common dir named.
* the CLASS of each omp process: a session a move takes, a top-level omp with no tmux pane that
  only a person can decide, one already in a box, one inside a grading sandbox, and a subagent of
  another omp, which is not a session at all.
* the two refusals that stop a window going wrong: a session whose full id cannot be read (a
  prefix would resume another session) and a disk that the new box would take under its floor.

Technique, as test_agentbox_dirs.py: source `scripts/agentbox` (its source guard runs nothing)
with the host tools stubbed first on PATH, and point `AGENTBOX_PROC` at a fixture /proc tree.
"""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import re
import stat
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from envoy_cli_stub import ENVOY_CLI, NO_CREDENTIAL, NOT_MINTED, Listener, envoy_cli_env
from gcloud_stub import gcloud_env, published

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"

# agentbox sends every Envoy body on stdin (`envoy send --message-file -`), since `envoy send`
# refuses a body given as a command-line word in an agent session. The stub records the argv and,
# when the call reads stdin, the body after it, so a test reads both from one file.
ENVOY_RECORD = (
    'printf "%s\\n" "$@" >>"$STUB_ENVOY"; '
    'if [[ " $* " == *" --message-file - "* ]]; then cat >>"$STUB_ENVOY"; fi'
)


def envoy_targets(record: str) -> tuple[list[str], list[str]]:
    """The session ids `envoy send` was given, and the topics `envoy notify` was given, in a
    STUB_ENVOY record. A notice about the box goes to no topic: it is posted in #fleet-alerts."""
    sends = re.findall(r"(?m)^send\n(?:--source\nenvoy\n)?--message-file\n-\n(.+)$", record)
    topics = re.findall(r"(?m)^notify\n--message-file\n-\n(.+)$", record)
    return sends, topics


def bun_dirs() -> list[str]:
    """The directory of the bun this suite runs with, as a move finds bun on the host. Never a
    mise shims directory, which holds every tool mise pins and would shadow /usr/bin's."""
    found = shutil.which("bun")
    if found and os.path.basename(os.path.dirname(found)) == "shims":
        try:
            found = subprocess.run(["mise", "which", "bun"], capture_output=True, text=True,
                                   check=True, timeout=60).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            found = None
    return [os.path.dirname(found)] if found else []


BUN_DIRS = bun_dirs()


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def process_group_gone(proc: subprocess.Popen[str] | subprocess.Popen[bytes], timeout: float) -> bool:
    """True once no process of proc's group is alive. proc.poll() reaps the leader, since a leader
    that has died and is not reaped is still a member of its group."""
    deadline = time.monotonic() + timeout
    while True:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def process_group_listing(pgid: int) -> str:
    ps = subprocess.run(["ps", "-e", "-o", "pid=,pgid=,ppid=,etimes=,args="], capture_output=True, text=True)
    return "\n".join(line for line in ps.stdout.splitlines() if line.split()[1] == str(pgid))


# The script refuses every path under these as too broad for a box (move_dir_too_broad), so a
# fixture tree there is in no spec a test expects. Inside a box TMPDIR is outside them.
REFUSED_ROOTS = ("/tmp", "/var", "/run", "/dev", "/mnt/scratch")


def fixture_parent() -> str | None:
    temp = os.path.realpath(tempfile.gettempdir())
    if not any(temp == r or temp.startswith(r + "/") for r in REFUSED_ROOTS):
        return None
    parent = Path.home() / ".cache" / "agentbox-tests"
    parent.mkdir(parents=True, exist_ok=True)
    return str(parent)


class AgentboxMove(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir=fixture_parent())  # pyright: ignore[reportUninitializedInstanceVariable] # unittest calls setUp before each test.
        self.tmpdir = Path(self.temp_dir.name) / "tmpdir"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.tmpdir.mkdir()
        self.root = Path(self.temp_dir.name)  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.home = self.root / "home"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.home.mkdir()
        self.src = self.root / "src"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.src.mkdir()
        self.boxes = self.root / "boxes"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.boxes.mkdir(parents=True)
        self.proc = self.root / "proc"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.proc.mkdir()
        self.sessions = self.root / "sessions"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.sessions.mkdir()
        self.plan_dir = self.root / "plan"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.stubs = self.root / "bin"  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
        self.stubs.mkdir()
        # Nothing in these tests may reach a real host: every census input is a stub.
        write_stub(self.stubs, "pgrep", 'cat "$STUB_PGREP" 2>/dev/null; exit 0')
        write_stub(self.stubs, "tmux", 'cat "$STUB_TMUX" 2>/dev/null; exit 0')
        write_stub(self.stubs, "docker", 'cat "$STUB_DOCKER" 2>/dev/null; exit 0')
        write_stub(self.stubs, "envoy", f'{ENVOY_RECORD}; exit 0')
        for name in ("STUB_PGREP", "STUB_TMUX", "STUB_DOCKER", "STUB_ENVOY"):
            (self.root / name).write_text("", encoding="utf-8")
        self.env = {  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.
            # These tests run INSIDE a box themselves (every session does now), and the script
            # takes its in-box paths when it finds the box identity file. Pointed at a path that
            # does not exist, so each test exercises the host's own behaviour.
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "HOME": str(self.home),
            # bun, which reads an omp's launch flags (move_omp_flags, through agentbox-run.ts),
            # and nothing else of the caller's PATH.
            "PATH": ":".join([str(self.stubs), *BUN_DIRS, "/usr/bin", "/bin"]),
            "DOTFILES_DIR": str(DOTFILES),
            "AGENTBOX_SRC": str(self.src),
            "AGENTBOX_BOXES": str(self.boxes),
            "AGENTBOX_PROC": str(self.proc),
            "AGENTBOX_DISK": "0",
            # The device of `/` that move_to_box_only_paths compares with: one no fixture path is
            # on, so a fixture tree on the root filesystem is not read as a path of a box only.
            "AGENTBOX_ROOT_DEV": str(os.stat("/proc").st_dev),
            # The session transcripts the record reader walks, the window it reads, and where
            # `move --plan` leaves what it inferred for `move --self` to union with.
            "AGENTBOX_SESSION_ROOTS": str(self.sessions),
            "AGENTBOX_MOVE_SINCE": "2026-01-01T00:00:00Z",
            "AGENTBOX_PLAN_DIR": str(self.plan_dir),
            # The roots that hold many sessions' trees, pinned to the fixture's own home: this
            # host's TMPDIR is itself under /mnt/nvme/<user>, one of the real ones, so without
            # this the suite's answers would depend on where the temporary tree happens to be.
            "AGENTBOX_MOVE_ROOTS": ":".join(
                str(self.home / p) for p in ("Code", "Code/personal", ".worktrees", "tmp")
            ),
            # The per-session TMPDIR root (scripts/agent-session), pinned to the fixture: this
            # host's real root holds the suite's own temporary tree.
            "AGENTBOX_SESSION_TMP": str(self.root / "session-tmp"),
            # The durable disk every box binds whole, pinned to the fixture for the same reason.
            "AGENTBOX_DURABLE": str(self.root / "durable"),
            "STUB_PGREP": str(self.root / "STUB_PGREP"),
            "STUB_TMUX": str(self.root / "STUB_TMUX"),
            "STUB_DOCKER": str(self.root / "STUB_DOCKER"),
            "STUB_ENVOY": str(self.root / "STUB_ENVOY"),
            # The script's own temporary files, inside the fixture tree that tearDown removes,
            # not in this host's /tmp.
            "TMPDIR": str(self.tmpdir),
        }
        # A notice about the box goes through this checkout's scripts/fleet-alert to a stand-in gcloud,
        # which gcloud_env writes into self.root/bin: the stubs directory, already first on PATH. No
        # test may reach the real gcloud, whose default route would post in #fleet-alerts.
        self.env.update({name: value for name, value in gcloud_env(self.root).items() if name != "PATH"})

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # ── fixtures ────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def end_relauncher(proc: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
        """A move_to_run a test started, and everything it started, ended by its own process group:
        a test that fails or times out must leave nothing running on this host. The group, not the
        leader: a relauncher that has exited can leave children in it."""
        for signal_number in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, signal_number)
            except ProcessLookupError:
                return
            if process_group_gone(proc, 20):
                return
        raise AssertionError(f"still in the relauncher's group after SIGKILL:\n{process_group_listing(proc.pid)}")

    @staticmethod
    def pane_command(call: str) -> str:
        """What a respawned or new pane runs. tmux is given a FILE, never the line itself: a box
        spec with hundreds of --dir paths was "command too long" and no window opened
        (2026-11-03). The line is in that file."""
        last = call.rsplit(" ", 1)[-1]
        return Path(last).read_text(encoding="utf-8") if last.endswith(".sh") else call

    def make_proc(
        self,
        pid: int,
        *,
        comm: str = "omp",
        ppid: int = 1,
        cwd: Path | str = "/",
        session: str | None = None,
        cgroup: str = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/omp.scope",
        cmdline: str = "omp",
        writes: tuple[Path | str, ...] = (),
        reads: tuple[Path | str, ...] = (),
        environ: dict[str, str] | None = None,
        session_leader: bool = False,
    ) -> None:
        """One process in the fixture /proc: stat, comm, cmdline, cgroup, cwd and its open files.

        `writes` and `reads` are files the process holds open; each gets an fd symlink and the
        `flags:` line of /proc/<pid>/fdinfo/<fd> that says which, since only a file open for
        WRITING names a directory the session's box must be given."""
        directory = self.proc / str(pid)
        (directory / "fd").mkdir(parents=True)
        (directory / "fdinfo").mkdir(parents=True)
        # Field 4 after the state is the session id; its own pid means `setsid`-detached.
        (directory / "stat").write_text(
            f"{pid} ({comm}) S {ppid} {ppid} {pid if session_leader else 0} 0 -1 0\n", encoding="utf-8")
        (directory / "comm").write_text(comm + "\n", encoding="utf-8")
        (directory / "cmdline").write_text(cmdline.replace(" ", "\0") + "\0", encoding="utf-8")
        (directory / "cgroup").write_text(cgroup + "\n", encoding="utf-8")
        (directory / "environ").write_text("".join(f"{k}={v}\0" for k, v in (environ or {}).items()), encoding="utf-8")
        os.symlink(str(cwd), directory / "cwd")
        fd = 30
        for path, flags in [(p, "0100002") for p in writes] + [(p, "0100000") for p in reads]:
            os.symlink(str(path), directory / "fd" / str(fd))
            (directory / "fdinfo" / str(fd)).write_text(f"pos:\t0\nflags:\t{flags}\n", encoding="utf-8")
            fd += 1
        if session:
            transcript = self.home / ".omp/agent/sessions/-work" / f"2026-11-01T09:00:00Z_{session}.jsonl"
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text("", encoding="utf-8")
            os.symlink(str(transcript), directory / "fd" / "21")
            # omp holds its own transcript open for writing; ~/.omp is in the home allow-list,
            # so the inference must leave it out of every spec.
            (directory / "fdinfo" / "21").write_text("pos:\t0\nflags:\t0100002\n", encoding="utf-8")

    def set_pids(self, *pids: int) -> None:
        (self.root / "STUB_PGREP").write_text("".join(f"{pid}\n" for pid in pids), encoding="utf-8")

    def set_panes(self, panes: dict[int, tuple[str, str]]) -> None:
        (self.root / "STUB_TMUX").write_text(
            "".join(f"{pid}\t{pane}\t{at}\n" for pid, (pane, at) in panes.items()), encoding="utf-8"
        )

    def session_file(self, session: str) -> Path:
        """Where make_proc(session=...) puts the session's transcript, the path a move resumes by."""
        return self.home / ".omp/agent/sessions/-work" / f"2026-11-01T09:00:00Z_{session}.jsonl"

    def set_containers(self, containers: dict[str, str]) -> None:
        (self.root / "STUB_DOCKER").write_text(
            "".join(f"{cid} {name}\n" for cid, name in containers.items()), encoding="utf-8"
        )

    def git(self, *args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
        )

    def checkout(self, name: str, parent: Path | None = None) -> Path:
        """A git checkout with one commit, under $SRC unless another parent is given."""
        path = (parent or self.src) / name
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main", cwd=path)
        self.git("config", "user.email", "t@example.com", cwd=path)
        self.git("config", "user.name", "T", cwd=path)
        (path / "file").write_text("x\n", encoding="utf-8")
        self.git("add", "file", cwd=path)
        # The fixture moves this object store as soon as commit returns.
        self.git("-c", "maintenance.auto=false", "commit", "-qm", "one", cwd=path)
        return path

    # A run of the script under test. The cap is generous because this host carries ~100 agent
    # sessions: at load 300 a move that takes 20 s idle takes minutes, and a cap that fits an
    # idle host fails tests for the load alone (AGENTBOX_TEST_TIMEOUT to change it).
    TIMEOUT = float(os.environ.get("AGENTBOX_TEST_TIMEOUT", "900"))

    def test_a_notice_to_the_box_owner_is_posted_once_through_fleet_alert(self) -> None:
        r = self.run_bash('tell_box_owner "move-down/S1" "a notice"', {"AGENTBOX_HOST": "oldbox"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agentbox: told #fleet-alerts: a notice", r.stderr)
        [post] = published(self.root)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"], notification["summary"]),
                         ("agentbox", "agentbox/oldbox/move-down/S1", "a notice"))

    def test_a_notice_fleet_alert_could_not_post_is_said_and_fails_nothing(self) -> None:
        r = self.run_bash('tell_box_owner "move-down/S1" "a notice"; echo went-on',
                          {"AGENTBOX_HOST": "oldbox", "STUB_GCLOUD_PUBLISH_EXIT": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "went-on")
        self.assertIn("agentbox: COULD NOT POST to #fleet-alerts: fleet-alert exited 1: fleet-alert: NOT POSTED: "
                      "gcloud pubsub topics publish exited 1: ERROR: (gcloud.pubsub.topics.publish) PERMISSION_DENIED: "
                      "the stand-in refused the publish (refusal 1 on this machine, counted in ", r.stderr)
        self.assertIn("refusals.log): a notice", r.stderr)
        self.assertNotIn("told #fleet-alerts", r.stderr)
        self.assertEqual(len(published(self.root)), 1)  # the one publish gcloud refused

    def test_whatever_envoy_would_answer_a_notice_to_the_box_owner_goes_to_no_envoy_route(self) -> None:
        # The control for the old route, `envoy notify` to the box owner's role: whether the CLI
        # would take it, or say the hub kept it for a role nobody holds, nothing runs `envoy`.
        kept = ("error: Envoy at http://127.0.0.1:1 answered POST /v1/messages/publish with HTTP 202, not 200, "
                "so no session took the message: {}")
        for answer in ("exit 0", f"echo '{kept}' >&2; exit 1"):
            with self.subTest(answer=answer):
                write_stub(self.stubs, "envoy", f"{ENVOY_RECORD}; {answer}")
                r = self.run_bash('tell_box_owner "move-down/S1" "a notice"', {"AGENTBOX_HOST": "oldbox"})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual((self.root / "STUB_ENVOY").read_text(encoding="utf-8"), "")
        self.assertEqual([post["notification"]["key"] for post in published(self.root)],
                         ["agentbox/oldbox/move-down/S1"] * 2)

    def run_bash(self, script: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        with subprocess.Popen(
            ["bash", "-c", f'source "{AGENTBOX}"\n{script}'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**self.env, **(extra_env or {})}, start_new_session=True,
        ) as proc:
            try:
                out, err = proc.communicate(timeout=self.TIMEOUT)
            except subprocess.TimeoutExpired:
                # Nothing of a test outlives it: a move_to_run and its children die with it.
                self.end_relauncher(proc)
                raise
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def census(self) -> list[list[str]]:
        result = self.run_bash("move_census")
        self.assertEqual(result.returncode, 0, result.stderr)
        # A census row's fields are unit-separated: a tab is IFS whitespace, which folds two
        # separators into one and shifts every field after an empty one.
        return [line.split("\x1f") for line in result.stdout.splitlines()]

    # ── the git a move pushes with ──────────────────────────────────────────────────────────
    def test_a_move_pushes_with_the_git_past_the_dotfiles_shim(self) -> None:
        """A move's push goes to the same tree on another box over ssh, never to GitHub, and takes the first git past
        shims/git (a stub here), as shims/git's real_git does. So an agent's move skips the shim's person-branch
        refusal, which through the shim turns away a repository's one push before the hang-up, every branch in it,
        while a person-named branch still reaches the target through refs/agentbox-move."""
        write_stub(self.stubs, "git", 'exec /usr/bin/git "$@"')
        shimmed = {"PATH": ":".join([str(DOTFILES / "shims"), str(self.stubs), "/usr/bin", "/bin"])}
        result = self.run_bash("move_real_git", shimmed)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, str(self.stubs / "git")), result.stderr)
        # The control: the shim itself is the first git on that PATH, and a plain lookup finds it.
        found = self.run_bash("command -v git", shimmed)
        self.assertEqual(found.stdout.strip(), str(DOTFILES / "shims" / "git"))

    def test_record_lookup_uses_the_requested_session_not_the_callers_local(self) -> None:
        wanted = self.root / "wanted.jsonl"
        other = self.root / "other.jsonl"
        wanted.touch()
        other.touch()
        result = self.run_bash(
            f'MOVE_TRANSCRIPT[wanted]="{wanted}"\nMOVE_TRANSCRIPT[other]="{other}"\nsid=other\nmove_record_file wanted')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(wanted))

    def test_wake_checks_the_requested_sessions_move_marker(self) -> None:
        markers = self.root / "markers"
        markers.mkdir()
        _ = (markers / "wanted").write_text("from=oldbox\nto=devbox\n", encoding="utf-8")
        result = self.run_bash(
            f'MOVE_MARKER_INDEX="{markers}"\nmove_to_running() {{ echo live; }}\nsid=other\nmove_wake_landed wanted',
            {"AGENTBOX_HOST": "oldbox"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_transcript_paths_reach_both_size_gates_without_word_splitting(self) -> None:
        transcript = self.moving_session()
        self.target()
        copied = self.home / ".omp/agent/sessions/transcript copies/saved.jsonl"
        copied.parent.mkdir()
        _ = transcript.replace(copied)
        transcript.symlink_to(copied)
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        gate_args = self.root / "gate-args"
        for boxed in (False, True):
            with self.subTest(boxed=boxed):
                gate_args.unlink(missing_ok=True)
                env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
                       "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81"} if boxed else {}
                moved = self.run_bash("\n".join([
                    'gate="$(declare -f move_to_gate)"',
                    'eval "${gate/move_to_gate /move_to_gate_real }"',
                    f'move_to_gate() {{ printf "%s\\n" "$@" >"{gate_args}"; move_to_gate_real "$@"; }}',
                    f'move_own_omp() {{ echo 999999901; }}\ncd "{self.worktree}"',
                    'cmd_move_to --to devbox --accept-orphans --dry-run']), env)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn(str(copied), gate_args.read_text(encoding="utf-8").splitlines())

    # ── the spec a working directory gets ───────────────────────────────────────────────────
    def test_a_canonical_checkout_is_named_as_its_own_directory_and_nothing_else(self) -> None:
        """$SRC is in every box already, so a checkout under it needs only its own path."""
        path = self.checkout("repo1")
        result = self.run_bash(f'move_dirs "{path}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(path)])

    def test_a_subdirectory_of_a_checkout_is_named_as_itself(self) -> None:
        path = self.checkout("repo1")
        (path / "sub").mkdir()
        result = self.run_bash(f'move_dirs "{path}/sub"')
        self.assertEqual(result.stdout.split(), [f"{path}/sub"])

    def test_a_worktree_outside_src_also_names_the_checkout_that_owns_it(self) -> None:
        """A worktree's .git is a file naming a common dir in another tree; without that tree
        the box has the working files and no repository."""
        checkout = self.checkout("repo1")
        tree = self.root / "worktrees" / "feature"
        self.git("worktree", "add", "-q", "-b", "feature", str(tree), cwd=checkout)
        owner = self.checkout("repo2", parent=self.root / "elsewhere")
        outside = self.root / "elsewhere" / "wt"
        self.git("worktree", "add", "-q", "-b", "feature", str(outside), cwd=owner)
        # A worktree of a checkout under $SRC: only its own path, since $SRC carries the owner.
        result = self.run_bash(f'move_dirs "{tree}"')
        self.assertEqual(result.stdout.split(), [str(tree)])
        # A worktree of a checkout outside $SRC: its own path first, then the owning checkout.
        result = self.run_bash(f'move_dirs "{outside}"')
        self.assertEqual(result.stdout.split(), [str(outside), str(owner)])

    def test_a_directory_that_is_not_a_repository_is_named_as_itself(self) -> None:
        lane = self.root / "lane"
        (lane / "agents").mkdir(parents=True)
        result = self.run_bash(f'move_dirs "{lane}"')
        self.assertEqual(result.stdout.split(), [str(lane)])

    def test_the_working_directories_a_box_cannot_be_given_are_refused_with_the_reason(self) -> None:
        gone = self.root / "gone"
        for path, reason in (
            ("/", "whole host filesystem"),
            (str(self.home), "shadow the box's own home"),
            (f"{self.boxes}/agentbox-aaaaaaaaaaaa", "already works inside the box tree"),
            (str(gone), "is gone"),
            ("", "cannot be read"),
        ):
            with self.subTest(path=path):
                if path.startswith(str(self.boxes)):
                    Path(path).mkdir(parents=True, exist_ok=True)
                result = self.run_bash(f'move_dirs "{path}"')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(reason, result.stderr)

    def test_saved_work_dir_is_refused_before_move_sends_hangup(self) -> None:
        self.make_proc(460, comm="omp", ppid=1, cwd=self.home)
        result = self.run_bash(
            'move_target_tmux() { :; }\nkill() { echo KILL; return 1; }\n'
            'move_relaunch 460 saved %7 /work/project session --dir /work/project'
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("/work/project", result.stderr)
        self.assertIn("nothing was hung up", result.stderr)
        self.assertNotIn("KILL", result.stdout)

    def test_secondary_work_dir_is_refused_before_move_sends_hangup(self) -> None:
        self.make_proc(460, comm="omp", ppid=1, cwd=self.home)
        result = self.run_bash(
            'move_target_tmux() { :; }\nkill() { echo KILL; return 1; }\n'
            'move_relaunch 460 saved %7 "$HOME" session --dir "$HOME" --dir /work/project'
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("--dir /work/project", result.stderr)
        self.assertIn("nothing was hung up", result.stderr)
        self.assertNotIn("KILL", result.stdout)

    def test_box_self_move_refuses_secondary_private_dir_before_respawn(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        transcript = self.home / f"_{self.METARQ}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        result = self.run_bash(
            'move_own_omp() { return 1; }\ntmux() { echo RESPAWN; }\n'
            'move_self_in_box false /work/project',
            {"AGENTBOX_DIRS": str(lane), "OMP_SESSION_ID": self.METARQ,
             "PI_SESSION_FILE": str(transcript), "TMUX_PANE": "%7"},
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("/work/project", result.stderr)
        self.assertIn("nothing was hung up", result.stderr)
        self.assertNotIn("RESPAWN", result.stdout)

    # ── the paths inferred from the session's own processes ─────────────────────────────────
    def test_a_live_child_s_working_directory_is_in_the_spec_with_its_reason(self) -> None:
        """The cwd of the omp is not the tree a lane works in: 20 sessions whose cwd was
        ~/src/oss-verifier worked in /mnt/nvme/sami/oss-verifier/... A path a box is not given is
        silently writable inside it and lost with it, so every directory the session's own
        processes use is inferred, each with why it was chosen."""
        lane = self.home / "lane"
        lane.mkdir()
        work = self.home / "oss-verifier" / "run-14"
        work.mkdir(parents=True)
        self.make_proc(400, comm="omp", ppid=1, cwd=lane)
        self.make_proc(401, comm="bash", ppid=400, cwd=work)
        result = self.run_bash(f'move_dirs_why "{lane}" 400')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        self.assertEqual([row[0] for row in rows], [str(lane), str(work)])
        self.assertEqual(rows[0][1], "its own working directory")
        self.assertIn("working directory of bash (pid 401)", rows[1][1])

    def test_a_file_a_session_holds_open_for_writing_names_its_directory(self) -> None:
        lane = self.home / "lane"
        lane.mkdir()
        written = self.home / "evidence" / "lane-7"
        written.mkdir(parents=True)
        (written / "out.log").write_text("", encoding="utf-8")
        only_read = self.home / "reference" / "notes"
        only_read.mkdir(parents=True)
        (only_read / "spec.md").write_text("", encoding="utf-8")
        self.make_proc(410, comm="omp", ppid=1, cwd=lane)
        self.make_proc(
            411,
            comm="cargo",
            ppid=410,
            cwd=lane,
            writes=(written / "out.log",),
            reads=(only_read / "spec.md",),
        )
        result = self.run_bash(f'move_dirs_why "{lane}" 410')
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        self.assertEqual([row[0] for row in rows], [str(lane), str(written)])
        self.assertIn("cargo (pid 411) holds out.log open for writing", rows[1][1])
        # A file only READ is in no spec: reading it inside the box is the box's problem, and
        # mounting every library and config a tool opens would mount the host.
        self.assertNotIn(str(only_read), result.stdout)

    def test_a_path_every_box_has_already_is_never_named(self) -> None:
        """$SRC and the home allow-list (agentbox/mounts) are bind-mounted into every box at
        their own paths, so naming one would change nothing. A worktree under
        ~/src/<repo>/.worktrees/... is in that class: it IS visible in a box with no --dir."""
        lane = self.home / "lane"
        lane.mkdir()
        checkout = self.checkout("repo1")
        inner = checkout / ".worktrees" / "feature"
        inner.mkdir(parents=True)
        (inner / "f.txt").write_text("", encoding="utf-8")
        dotfiles = self.home / ".dotfiles"
        dotfiles.mkdir()
        (dotfiles / "notes").write_text("", encoding="utf-8")
        self.make_proc(420, comm="omp", ppid=1, cwd=lane, session="01a19700-0000-7000-8000-0000000000aa")
        self.make_proc(421, comm="git", ppid=420, cwd=inner, writes=(dotfiles / "notes",))
        result = self.run_bash(f'move_dirs_why "{lane}" 420')
        self.assertEqual(result.stdout.splitlines(), [f"{lane}\tits own working directory"])

    def test_a_path_on_the_durable_disk_is_never_named(self) -> None:
        """Every box binds /mnt/durable/<user> whole, so a cache or a cold tree under it is in
        the box already, and naming it would bind it a second time."""
        lane = self.home / "lane"
        lane.mkdir()
        cache = self.root / "durable" / "knotcurve-pivot-cache"
        cache.mkdir(parents=True)
        (cache / "pivot.bin").write_text("", encoding="utf-8")
        cold = self.root / "durable" / "nvme-cold" / "old-lane"
        cold.mkdir(parents=True)
        self.make_proc(425, comm="omp", ppid=1, cwd=lane)
        self.make_proc(426, comm="python3", ppid=425, cwd=cold, writes=(cache / "pivot.bin",))
        result = self.run_bash(f'move_dirs_why "{lane}" 425')
        self.assertEqual(result.stdout.splitlines(), [f"{lane}\tits own working directory"], result.stderr)

    def durable_root(self) -> tuple[Path, Path]:
        """/mnt/durable and /mnt/durable/<user> in the fixture: the user's directory is the one
        every box binds, and its parent holds other lanes' work and every other user's. Not the
        default fixture's, whose parent is the whole temporary tree and so already above $HOME."""
        durable = self.root / "mnt-durable" / "sami"
        durable.mkdir(parents=True)
        self.env["AGENTBOX_DURABLE"] = str(durable)
        # Inside a git working tree (a TMPDIR under a home that is one) every fixture path
        # resolves to that tree, and these tests would pass on the unchanged script for that alone.
        enclosing = subprocess.run(["git", "-C", str(self.root), "rev-parse", "--show-toplevel"],
                                   capture_output=True, text=True)
        self.assertNotEqual(enclosing.returncode, 0, f"TMPDIR is inside the git tree {enclosing.stdout.strip()}")
        return durable.parent, durable

    def test_an_ancestor_of_a_path_every_box_has_is_never_inferred(self) -> None:
        """S2, 2026-11-04: one `ls /mnt/durable` in its record made the whole durable disk a --dir
        of its box. The in-box check passes a path ABOVE an in-box one, and /mnt/durable is no root
        the too-broad check looks above; the box has the part of it the session can use."""
        root, durable = self.durable_root()
        (durable / "cache").mkdir()
        (durable / "cache" / "f.txt").write_text("x\n", encoding="utf-8")
        (root / "other-user").mkdir()
        lane = self.home / "lane"
        lane.mkdir()
        session = "01a19700-0000-7000-8000-000000000c11"
        self.transcript(session, [
            ("bash", {"command": f"ls {root}"}),
            ("read", {"path": f"{durable}/cache/f.txt"}),
        ])
        self.make_proc(472, comm="omp", ppid=1, cwd=lane, session=session)
        result = self.run_bash(f'move_dirs_why "{lane}" 472 "{session}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"{lane}\tits own working directory"])

    def test_a_session_that_works_under_the_durable_root_still_gets_it(self) -> None:
        """The rule is the inference's alone: a working directory under the durable root is still
        the box's first --dir, and a durable root the session names with --dir is still in its
        spec, since dropping what a person asked for is worse than the hole it closes."""
        root, _ = self.durable_root()
        work = root / "other-lane"
        work.mkdir()
        transcript = self.home / ".omp/agent/sessions/-lane" / f"2026-11-01T09-00-00-000Z_{self.S2}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("", encoding="utf-8")
        self.make_proc(1100, comm="bash", ppid=1, cwd=work)
        self.make_proc(1101, ppid=1100, cwd=work, writes=(transcript,))
        self.set_pids(1101)
        self.set_panes({1100: ("%47", "agents:3.1")})
        env = 'move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
        inferred = self.run_bash(env + "cmd_move_self --dry-run")
        self.assertEqual(inferred.returncode, 0, inferred.stderr)
        self.assertIn(f"  agentbox new --dir {work} -- omp --resume {transcript}\n", inferred.stdout)
        named = self.run_bash(env + f'cmd_move_self --dry-run --dir "{root}"')
        self.assertEqual(named.returncode, 0, named.stderr)
        self.assertIn(f"  agentbox new --dir {work} --dir {root} -- omp --resume {transcript}\n", named.stdout)

    def test_a_session_whose_working_directory_is_a_shared_root_keeps_the_whole_root(self) -> None:
        """The one session a narrower inference could strand: its cwd IS the root, not a tree
        under it — the lead whose working directory is /mnt/nvme/<user>/wt itself. The working
        directory is exempt from every drop (only /, $HOME, the box tree and a per-session TMPDIR
        are refused), so it stays the box's first --dir whether the root is a shared root or the
        ancestor of an in-box path, and what it holds open below it collapses into it."""
        shared = self.home / "tmp"
        (shared / "a-lane").mkdir(parents=True)
        self.make_proc(1200, comm="omp", ppid=1, cwd=shared)
        self.make_proc(1201, comm="bash", ppid=1200, cwd=shared / "a-lane")
        at_shared_root = self.run_bash(f'move_dirs_why "{shared}" 1200')
        self.assertEqual(at_shared_root.returncode, 0, at_shared_root.stderr)
        self.assertEqual(at_shared_root.stdout.splitlines(), [f"{shared}\tits own working directory"])
        root, durable = self.durable_root()
        (durable / "lane").mkdir()
        self.make_proc(1300, comm="omp", ppid=1, cwd=root)
        above_the_box = self.run_bash(f'move_dirs_why "{root}" 1300')
        self.assertEqual(above_the_box.returncode, 0, above_the_box.stderr)
        self.assertEqual(above_the_box.stdout.splitlines(), [f"{root}\tits own working directory"])

    def test_the_host_worktree_root_bounds_a_path_to_one_session_s_worktree(self) -> None:
        """/mnt/nvme/<user>/wt holds one worktree per session (323 GB of them on 2026-11-03).
        Without it in the real root list every path below it collapsed into the root, so a session
        that touched one worktree there got all of them. This is the one test of the unoverridden
        list, so it names no fixture path: the resolution is string work, not a stat."""
        # The empty value takes the real list (move_shared_roots reads it only when non-empty);
        # the fixture otherwise replaces the list with its own, so nothing else tests this one.
        script = ('wt="/mnt/nvme/$(id -un)/wt"\n'
                  'r="$(move_resolve_dir "$wt/AgentboxAncestorRule/sub")"\n'
                  '[[ "$r" == "$wt/AgentboxAncestorRule" ]] && echo bounded-to-one-worktree || echo "bounded to $r"\n'
                  'move_dir_too_broad "$wt" && echo root-too-broad\n'
                  'move_dir_too_broad "$wt/AgentboxAncestorRule" || echo worktree-kept\n')
        result = self.run_bash(script, {"AGENTBOX_MOVE_ROOTS": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["bounded-to-one-worktree", "root-too-broad", "worktree-kept"])

    def test_a_root_many_sessions_share_is_never_mounted_whole(self) -> None:
        """~/Code, ~/.worktrees and /mnt/<user>{,/tmp,/worktrees,/scratch} hold many sessions'
        trees. A box gets the first directory below the deepest such root, never the root."""
        lane = self.home / "lane"
        lane.mkdir()
        deep = self.home / "Code" / "personal" / "theorem" / "gates" / "g1"
        deep.mkdir(parents=True)
        tree = self.home / ".worktrees" / "legion" / "infra-140"
        tree.mkdir(parents=True)
        self.make_proc(430, comm="omp", ppid=1, cwd=lane)
        self.make_proc(431, comm="bash", ppid=430, cwd=deep)
        self.make_proc(432, comm="rg", ppid=431, cwd=tree)
        result = self.run_bash(f'move_dirs "{lane}" 430')
        self.assertEqual(
            result.stdout.split(),
            [str(lane), f"{self.home}/Code/personal/theorem", f"{self.home}/.worktrees/legion"],
        )

    def test_a_worktree_of_an_open_file_is_named_even_when_a_sibling_checkout_is_the_cwd(self) -> None:
        """Session 01a16640 on 2026-11-01: its cwd was ~/Code/legion, a real checkout of the same
        repository, while the trees it had open were elsewhere. The cwd alone would have given it
        a box whose `git status` answers about ANOTHER checkout."""
        cwd = self.checkout("legion", parent=self.home / "Code")
        owner = self.checkout("legion")
        inside_src = owner / ".worktrees" / "infra-140-s5"
        self.git("worktree", "add", "-q", "-b", "infra-140-s5", str(inside_src), cwd=owner)
        outside = self.home / "worktrees" / "legion" / "stopped-tree"
        self.git("worktree", "add", "-q", "-b", "stopped", str(outside), cwd=owner)
        (outside / "wip.rs").write_text("", encoding="utf-8")
        self.make_proc(440, comm="omp", ppid=1, cwd=cwd)
        self.make_proc(441, comm="bash", ppid=440, cwd=inside_src)
        self.make_proc(442, comm="rustc", ppid=440, cwd=self.home, writes=(outside / "wip.rs",))
        result = self.run_bash(f'move_dirs_why "{cwd}" 440')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        # The cwd stays first (a box works in its first --dir); the worktree under $SRC is in the
        # box already; the one outside arrives as its own tree root, not as the file's directory.
        self.assertEqual([row[0] for row in rows], [str(cwd), str(outside)])
        self.assertIn("rustc (pid 442) holds wip.rs open for writing", rows[1][1])
        # $HOME itself is the writer's cwd and is never a path a box is given.
        self.assertNotIn(f"{self.home}\t", result.stdout)

    def test_a_path_the_caller_names_is_added_after_the_inferred_ones(self) -> None:
        lane = self.home / "lane"
        lane.mkdir()
        child = self.home / "inferred"
        child.mkdir()
        named = self.home / "named-by-hand"
        named.mkdir()
        self.make_proc(450, comm="omp", ppid=1, cwd=lane)
        self.make_proc(451, comm="bash", ppid=450, cwd=child)
        result = self.run_bash(f'move_dirs_why "{lane}" 450 "" "{named}"')
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        self.assertEqual([row[0] for row in rows], [str(lane), str(child), str(named)])
        self.assertEqual(rows[2][1], "you named it with --dir")

    def incident_session(self) -> tuple[Path, Path, Path]:
        """01a1798a at its 2026-11-02T10:42Z move, in the fixture: omp pid 53458 in its tree,
        its own TMPDIR session-tmp/53458-LivaHYZv (agent-session's `$$-XXXXXXXX`), where omp's
        python runner writes, and a lane tree it writes in too."""
        lane = self.home / "machcsl-riscv"
        lane.mkdir()
        scratch = self.root / "session-tmp" / "53458-LivaHYZv"
        runner = scratch / "omp-python-runner-1000"
        runner.mkdir(parents=True)
        (runner / "runner-2mgc0ebjdknhi.py").write_text("", encoding="utf-8")
        verified = self.home / "tmp" / "verified-linux" / "reviews"
        verified.mkdir(parents=True)
        (verified / "r.md").write_text("", encoding="utf-8")
        environ = {"AGENT_SESSION_SCRATCH": str(scratch), "TMPDIR": str(scratch)}
        self.make_proc(53458, comm="omp", ppid=1, cwd=lane, environ=environ)
        self.make_proc(53470, comm="python3", ppid=53458, cwd=runner, environ=environ,
                       writes=(runner / "runner-2mgc0ebjdknhi.py",))
        self.make_proc(53471, comm="bash", ppid=53458, cwd=lane, environ=environ, writes=(verified / "r.md",))
        return lane, scratch, verified

    def test_a_per_session_tmpdir_is_never_in_the_spec(self) -> None:
        """The 10:42Z spec named /mnt/nvme/sami/session-tmp/53458-LivaHYZv, which
        session-scratch-reap removes once the hung-up omp is gone, so the restarter's resume of
        that spec at 16:23Z was refused ("is not an existing directory")."""
        lane, scratch, verified = self.incident_session()
        result = self.run_bash(f'move_dirs "{lane}" 53458')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(lane), str(self.home / "tmp" / "verified-linux")])
        self.assertNotIn(str(scratch), result.stdout)

    def test_the_omps_own_scratch_is_never_in_the_spec_wherever_it_is(self) -> None:
        """AGENT_SESSION_SCRATCH is agent-session's per-session directory, under the root or not
        (a nested launch inherits its parent session's): it dies with the session either way."""
        lane = self.home / "lane"
        lane.mkdir()
        scratch = self.home / "elsewhere" / "4242-AbCdEfGh"
        scratch.mkdir(parents=True)
        self.make_proc(4242, comm="omp", ppid=1, cwd=lane, environ={"AGENT_SESSION_SCRATCH": str(scratch)})
        self.make_proc(4243, comm="bash", ppid=4242, cwd=scratch)
        result = self.run_bash(f'move_dirs "{lane}" 4242')
        self.assertEqual(result.stdout.split(), [str(lane)], result.stderr)

    def test_a_session_working_in_or_naming_a_per_session_tmpdir_is_refused(self) -> None:
        """The working directory and a hand-named --dir are kept whatever the inference says, so
        either one in a TMPDIR that dies with the omp is a box no resume could start: refused."""
        lane, scratch, _verified = self.incident_session()
        in_it = self.run_bash(f'move_dirs "{scratch}" 53458')
        self.assertNotEqual(in_it.returncode, 0)
        self.assertIn("a per-session TMPDIR that is removed when this omp exits", in_it.stderr)
        named = self.run_bash(f'move_dirs "{lane}" 53458 "" "{scratch}"')
        self.assertNotEqual(named.returncode, 0)
        self.assertIn(f"--dir {scratch} is a per-session TMPDIR", named.stderr)

    def test_move_self_dir_is_refused_by_the_same_checks_agentbox_new_applies(self) -> None:
        lane = self.home / "lane"
        lane.mkdir()
        self.make_proc(460, comm="bash", ppid=1, cwd=lane)
        self.make_proc(461, comm="omp", ppid=460, cwd=lane, session="01a19700-0000-7000-8000-0000000000bb")
        self.set_pids(461)
        self.set_panes({460: ("%4", "agents:9.1")})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /; else echo avail; echo 214748364800; fi')
        for arg, reason in (
            (str(self.root / "absent"), "is not an existing directory"),
            ("/", "whole host filesystem"),
            (str(self.home), "shadow the box's own home"),
        ):
            with self.subTest(arg=arg):
                refused = self.run_bash(
                    f'move_own_omp() {{ echo 461; }}\ncmd_move_self --dry-run --dir "{arg}"'
                )
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn(reason, refused.stderr)
        named = self.home / "lane-evidence"
        named.mkdir()
        allowed = self.run_bash(
            'move_own_omp() { echo 461; }\nmove_image_bytes() { echo 280000000; }\n'
            f'cmd_move_self --dry-run --dir "{named}"'
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn(f"--dir {lane} --dir {named} -- omp --resume", allowed.stdout)
        self.assertIn("you named it with --dir", allowed.stdout)

    def test_a_checkout_whose_objects_are_a_symlink_elsewhere_keeps_them(self) -> None:
        """`~/src/machcsl-riscv/.git/objects` on this host is a SYMLINK to
        /mnt/nvme/sami/git-objects/machcsl-riscv. A box given the tree and not the store answers
        `not a git repository` for every command in it, and `knives gh` fails with it (session
        01a1798a-995f, box agentbox-676432b23e44, 2026-11-01). $SRC is in every box, so the TREE
        is never in the spec and the store must be."""
        checkout = self.checkout("machcsl-riscv")
        store = self.home / "git-objects" / "machcsl-riscv"
        store.mkdir(parents=True)
        objects = checkout / ".git" / "objects"
        for child in list(objects.iterdir()):
            child.rename(store / child.name)
        objects.rmdir()
        objects.symlink_to(store)
        borrowed = self.home / "git-objects" / "shared-pool"
        borrowed.mkdir(parents=True)
        (store / "info").mkdir(parents=True, exist_ok=True)
        (store / "info" / "alternates").write_text(f"{borrowed}\n", encoding="utf-8")
        self.make_proc(495, comm="omp", ppid=1, cwd=checkout)
        result = self.run_bash(f'move_dirs_why "{checkout}" 495')
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [line.split("\t")[0] for line in result.stdout.splitlines()]
        # The store itself and the pool it borrows from, each at its own path.
        self.assertIn(str(store), paths)
        self.assertIn(str(borrowed), paths)
        self.assertIn("the git object store of", result.stdout)
        # git agrees the tree depends on that store: it is where its objects are.
        proof = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--git-path", "objects"],
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
        )
        self.assertEqual(proof.returncode, 0, proof.stderr)

    # ── the paths the session's own record names ────────────────────────────────────────────
    def transcript(self, session: str, calls: Sequence[tuple[str, Mapping[str, object]]], slug: str = "-lane") -> Path:
        """A session transcript holding those tool calls, where the record reader looks."""
        path = self.sessions / slug / f"2026-11-01T09:00:00Z_{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for name, args in calls:
            lines.append(
                json.dumps(
                    {
                        "type": "message",
                        "timestamp": "2026-11-01T10:00:00.000Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "name": name, "arguments": args}],
                        },
                    }
                )
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_a_dead_subagent_s_tree_is_found_in_the_session_s_own_record(self) -> None:
        """A supervisor writes almost nothing itself: its subagents do, and they have exited. A
        dead worker leaves no cwd and holds no open file, so a live scan sees none of its trees.
        Session 01a16220 on 2026-11-01 got two directories from a live scan and missed four.
        The record is the only source that sees them."""
        lane = self.home / "lane"
        lane.mkdir()
        pool = self.home / ".worktrees" / "agent-orchestration-owner" / "s1-pool"
        pool.mkdir(parents=True)
        # A real tree, so its own root is the boundary and not the shared root above it.
        (pool / ".git").mkdir()
        verified = self.home / "tmp" / "verified-linux"
        verified.mkdir(parents=True)
        (verified / "state.json").write_text("{}", encoding="utf-8")
        infra = self.home / "infra132"
        infra.mkdir()
        session = "01a19700-0000-7000-8000-000000000c01"
        self.transcript(
            session,
            [
                # a one-shot `cd <path> && …`: at no instant is a process there (01a16640)
                ("bash", {"command": f"cd {pool} && git status --short"}),
                # a file its own call named
                ("read", {"path": f"{verified}/state.json:1-20"}),
                # `git -C <path>`, inside a command
                ("bash", {"command": f"git -C {infra} log --oneline -1"}),
                # a file only mentioned in prose is not a tool call and names nothing
            ],
        )
        self.make_proc(470, comm="omp", ppid=1, cwd=lane, session=session)
        result = self.run_bash(f'move_dirs_why "{lane}" 470 "{session}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        self.assertEqual(
            sorted(row[0] for row in rows), sorted([str(lane), str(pool), str(verified), str(infra)])
        )
        # Each came from the record: directly, or through the git tree a recorded path is in.
        whys = {row[0]: row[1] for row in rows}
        self.assertIn("its own record today", whys[str(verified)])
        self.assertIn("its own record today", whys[str(infra)])
        self.assertTrue(
            "its own record today" in whys[str(pool)] or "git object store" in whys[str(pool)],
            whys[str(pool)],
        )
        # The session's own state directory is one of them, so a move keeps it.
        self.assertIn(str(verified), result.stdout)

    def test_a_session_with_no_live_child_process_is_told_so(self) -> None:
        lane = self.home / "lane"
        lane.mkdir()
        session = "01a19700-0000-7000-8000-000000000c02"
        self.make_proc(480, comm="bash", ppid=1, cwd=lane)
        self.make_proc(481, comm="omp", ppid=480, cwd=lane, session=session)
        self.set_pids(481)
        self.set_panes({480: ("%2", "agents:10.1")})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /; else echo avail; echo 214748364800; fi')
        plan = self.run_bash("move_image_bytes() { echo 280000000; }\ncmd_move_plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("no live child process", plan.stdout)
        sent = self.run_bash("move_image_bytes() { echo 280000000; }\ncmd_move --all")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn("no live child process", (self.root / "STUB_ENVOY").read_text(encoding="utf-8"))

    def test_move_self_keeps_every_path_the_last_plan_gave_the_session(self) -> None:
        """`--plan` and `--self` run minutes apart and a live scan is a snapshot: at 18:48:20Z on
        2026-11-01 the plan gave 01a1798a /mnt/nvme/sami/tmp/verified-linux because one bash held
        a file open there, and the move minutes later gave the cwd alone — losing the directory
        that holds that session's own state. --self takes the union."""
        lane = self.home / "lane"
        lane.mkdir()
        state = self.home / "tmp" / "verified-linux"
        state.mkdir(parents=True)
        session = "01a19700-0000-7000-8000-000000000c03"
        self.make_proc(490, comm="bash", ppid=1, cwd=lane)
        self.make_proc(491, comm="omp", ppid=490, cwd=lane, session=session)
        self.set_pids(491)
        self.set_panes({490: ("%2", "agents:11.1")})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /; else echo avail; echo 214748364800; fi')
        # The plan ran while a process of the session held a file open in the state directory.
        self.make_proc(492, comm="cargo", ppid=491, cwd=state)
        plan = self.run_bash("move_image_bytes() { echo 280000000; }\ncmd_move_plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn(str(state), plan.stdout)
        self.assertTrue((self.plan_dir / session).is_file())
        # That process has since exited, so a live scan now sees nothing there.
        for name in ("cwd",):
            (self.proc / "492" / name).unlink()
        (self.proc / "492" / "stat").unlink()
        moved = self.run_bash(
            'move_own_omp() { echo 491; }\nmove_image_bytes() { echo 280000000; }\ncmd_move_self --dry-run'
        )
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn(f"--dir {state}", moved.stdout)
        self.assertIn("the last `agentbox move --plan` gave it", moved.stdout)

    # ── the usage text ──────────────────────────────────────────────────────────────────────
    def test_move_help_prints_a_usage_that_names_every_form(self) -> None:
        result = self.run_bash("cmd_move --help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for part in ("move --plan", "move --self", "--dir PATH", "--all"):
            self.assertIn(part, result.stdout)
        # A flag of another form is refused by name, not with a stale usage line.
        wrong = self.run_bash("cmd_move --plan --self")
        self.assertEqual(wrong.returncode, 1)
        self.assertIn("belongs to another form", wrong.stderr)
        self.assertIn("move --self", wrong.stderr)

    # ── what each omp process is ────────────────────────────────────────────────────────────
    def test_every_class_of_omp_process_is_told_apart(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(500, comm="bash", ppid=1, cwd=lane)
        self.make_proc(501, cwd=lane, ppid=500, session="01a19700-0000-7000-8000-00000000a001")
        self.make_proc(502, cwd=lane, ppid=501, session="01a19700-0000-7000-8000-00000000a002")
        self.make_proc(
            503,
            cwd="/work/private",
            ppid=1,
            session="01a19700-0000-7000-8000-00000000a003",
            cgroup="0::/system.slice/docker-aaaaaaaaaaaabbbbbbbbbbbb.scope",
        )
        self.make_proc(
            504,
            cwd="/work",
            ppid=1,
            session="01a19700-0000-7000-8000-00000000a004",
            cgroup="0::/system.slice/docker-ccccccccccccdddddddddddd.scope",
        )
        self.make_proc(505, comm="bwrap", ppid=1, cwd=lane)
        self.make_proc(506, cwd=lane, ppid=505, session="01a19700-0000-7000-8000-00000000a005")
        self.make_proc(
            507,
            cwd=lane,
            ppid=1,
            session="01a19700-0000-7000-8000-00000000a006",
            cgroup="0::/user.slice/user-1000.slice/user@1000.service/ossv-step.service",
        )
        self.make_proc(508, cwd=lane, ppid=500, cmdline="omp __omp_worker_daemon_broker")
        self.set_pids(501, 502, 503, 504, 506, 507, 508)
        self.set_panes({500: ("%7", "agents:1.2")})
        self.set_containers(
            {"aaaaaaaaaaaabbbbbbbbbbbb": "agentbox-aaaaaaaaaaaa", "ccccccccccccdddddddddddd": "grader-77"}
        )
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(sorted(rows), ["501", "502", "503", "504", "506", "507"])
        self.assertEqual(rows["501"][0], "host")
        self.assertEqual(rows["501"][3:6], ["%7", "agents:1.2", str(lane)])
        self.assertEqual(rows["502"][0], "subagent")
        self.assertEqual(rows["503"][0], "boxed")
        self.assertEqual(rows["504"][0], "sandbox")
        self.assertEqual(rows["506"][0], "sandbox")
        self.assertEqual(rows["507"][0], "no-pane")
        self.assertIn("ossv-step.service", rows["507"][6])

    def pane_behind_another_socket(self, pane: str, tmux: str = "/sock/tmux-1000/default,28813,1") -> None:
        """LANE-E's shape (2026-11-02): omp -> bash shims/omp -> the pane's login shell -> the tmux
        server, on a server whose socket is not tmux's default, so the census's list-panes, from a
        tool shell with no TMUX, reached nothing. Only the server named by the omp's own TMUX knows
        pane %70, and says its process is 42507."""
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(28813, comm="tmux: server", ppid=1, cwd=lane)
        self.make_proc(42507, comm="bash", ppid=28813, cwd=lane)
        self.make_proc(925768, comm="bash", ppid=42507, cwd=lane)
        self.make_proc(925946, ppid=925768, cwd=lane, session="01a170c2-69f0-7542-a611-195ce0c4a111",
                       environ={"TMUX": tmux, "TMUX_PANE": pane})
        self.set_pids(925946)
        (self.root / "TMUX_ARGS").write_text("", encoding="utf-8")
        write_stub(self.stubs, "tmux", "\n".join([
            f'printf "%s\\n" "$*" >>"{self.root / "TMUX_ARGS"}"',
            'case " $* " in',
            '  *" list-panes "*) echo "error connecting to /tmp/tmux-1000/default (No such file or directory)" >&2; exit 1 ;;',
            '  *" display-message "*)',
            '    [ "$1 $2" = "-S /sock/tmux-1000/default" ] || exit 1',
            '    case " $* " in *" -t %70 "*) printf "42507\\tlane:1.0\\n" ;; *" -t %71 "*) printf "999\\tother:2.0\\n" ;; *) exit 1 ;; esac ;;',
            "esac",
        ]))

    def test_a_pane_the_pane_list_misses_is_read_from_the_omps_own_tmux(self) -> None:
        self.pane_behind_another_socket("%70")
        result = self.run_bash("move_census")
        self.assertEqual(result.returncode, 0, result.stderr)
        # The failed list-panes is said, not hidden.
        self.assertIn("list-panes -a` failed (exit 1): error connecting to /tmp/tmux-1000/default", result.stderr)
        rows = [line.split("\x1f") for line in result.stdout.splitlines()]
        self.assertEqual([r[:5] for r in rows],
                         [["host", "925946", "01a170c2-69f0-7542-a611-195ce0c4a111", "%70", "lane:1.0"]])

    def test_a_pane_whose_process_is_not_the_walks_is_not_taken(self) -> None:
        # The environment can be inherited from elsewhere; the server must confirm the pane.
        self.pane_behind_another_socket("%71")
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(rows["925946"][0], "no-pane")
        self.assertIn("28813:tmux: server", rows["925946"][6])

    def test_the_pane_list_asks_the_server_of_the_callers_own_tmux(self) -> None:
        self.pane_behind_another_socket("%70")
        result = self.run_bash("move_census", {"TMUX": "/sock/tmux-1000/default,28813,1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.root / "TMUX_ARGS").read_text(encoding="utf-8").splitlines()
        self.assertTrue(args[0].startswith("-S /sock/tmux-1000/default list-panes -a"), args)

    def unreachable_tmux(self) -> None:
        # What LANE-E's tool shell got on the right socket: its tmux 3.4 against the 3.8 server.
        write_stub(self.stubs, "tmux", 'echo "server exited unexpectedly" >&2; exit 1')

    def test_a_server_no_tmux_can_reach_is_confirmed_from_proc_alone(self) -> None:
        self.pane_behind_another_socket("%70")
        self.unreachable_tmux()
        rows = [r[:5] for r in self.census()]
        self.assertEqual(rows, [["host", "925946", "01a170c2-69f0-7542-a611-195ce0c4a111", "%70", ""]])

    def test_a_tmux_that_names_another_server_is_not_trusted_from_proc(self) -> None:
        self.pane_behind_another_socket("%70", tmux="/sock/tmux-1000/default,4242,1")
        self.unreachable_tmux()
        self.assertEqual(self.census()[0][0], "no-pane")

    def test_the_server_is_asked_with_its_own_binary(self) -> None:
        self.pane_behind_another_socket("%70")
        own = self.root / "server-bin"
        own.mkdir()
        write_stub(own, "tmux", '[ "$1 $2 $3 $6" = "-S /sock/tmux-1000/default display-message %70" ] && printf "42507\\tlane:1.0\\n"')
        os.symlink(own / "tmux", self.proc / "28813" / "exe")
        self.unreachable_tmux()  # the tmux on PATH is another version
        rows = [r[:5] for r in self.census()]
        self.assertEqual(rows, [["host", "925946", "01a170c2-69f0-7542-a611-195ce0c4a111", "%70", "lane:1.0"]])

    def test_move_self_refuses_before_the_hang_up_when_tmux_cannot_reach_its_pane(self) -> None:
        self.pane_behind_another_socket("%70")
        self.unreachable_tmux()
        extra = self.root / "extra"
        extra.mkdir()
        result = self.run_bash(
            'move_own_omp() { echo 925946; }\nmove_image_bytes() { echo 280000000; }\n'
            'move_hand_off() { echo HANDED-OFF; }\n'
            f'cmd_move_self --dir "{extra}"'
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("HANDED-OFF", result.stdout)
        self.assertIn("nothing was hung up", result.stderr)
        self.assertIn(f"agentbox move 01a170c2-69f0-7542-a611-195ce0c4a111 --now --dir {extra}", result.stderr)

    def test_a_lead_moves_one_session_from_outside_with_its_extra_paths(self) -> None:
        self.pane_behind_another_socket("%70")
        extra = self.root / "extra"
        extra.mkdir()
        env = 'move_image_bytes() { echo 280000000; }\n'
        moved = self.run_bash(env + f'cmd_move_notify 01a170c2 --now --dry-run --dir "{extra}"')
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn("would relaunch pane %70", moved.stdout)
        self.assertIn(f"--dir {extra} -- omp --resume {self.session_file('01a170c2-69f0-7542-a611-195ce0c4a111')}", moved.stdout)
        refused = self.run_bash(env + f'cmd_move_notify --all --now --dry-run --dir "{extra}"')
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--dir names paths of ONE session", refused.stderr)

    # ── where the session lives ─────────────────────────────────────────────────────────────
    def nested_session(self, holds: Path | None, environ: dict[str, str] | None = None,
                       cmdline: str = "omp") -> None:
        """METARQ's shape (2026-11-02): a session started from another session's turn, whose
        transcript is inside THAT session's directory, so `omp --resume <id>` cannot find it.
        `holds` is the transcript the omp holds open, or None for an omp idle after a resume."""
        lane = self.root / "lane"
        lane.mkdir(exist_ok=True)
        self.make_proc(1100, comm="bash", ppid=1, cwd=lane)
        self.make_proc(1101, ppid=1100, cwd=lane, environ=environ, cmdline=cmdline,
                       writes=(holds,) if holds else ())
        self.set_pids(1101)
        self.set_panes({1100: ("%47", "agents:3.1")})

    METARQ = "01a170d9-5e66-7491-b0d2-fa6a2e55c14e"

    def nested_transcript(self, root: Path | None = None) -> Path:
        path = (root or self.home / ".omp/agent/sessions") / "-lane" \
            / "2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / f"2026-10-25T02-17-36-102Z_{self.METARQ}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        return path

    def test_a_nested_transcript_is_resumed_by_its_path_with_the_session_environment(self) -> None:
        nested = self.nested_transcript()
        self.nested_session(nested, environ={"OMP_PROFILE": "pbc", "TMUX_PANE": "%47", "HOME": "/x"})
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(rows["1101"][:4], ["host", "1101", self.METARQ, "%47"])
        moved = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                              'cmd_move_self --dry-run')
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn(f"agentbox new -e OMP_PROFILE=pbc --dir {self.root / 'lane'} -- omp --resume {nested}\n",
                      moved.stdout)
        # Only the variables that decide where the session lives go into the box.
        self.assertNotIn("TMUX_PANE=", moved.stdout)
        self.assertNotIn("HOME=/x", moved.stdout)

    def test_an_idle_omp_s_nested_transcript_is_found_under_its_profile(self) -> None:
        # Idle after a resume: no open transcript, its --resume names only the id. The profile's
        # agent directory is searched; omp's profile dirs link sessions to the default's.
        nested = self.nested_transcript(self.home / ".omp/profiles/pbc/agent/sessions")
        self.nested_session(None, environ={"OMP_PROFILE": "pbc"}, cmdline=f"omp --resume {self.METARQ}")
        moved = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                              f'cmd_move_notify {self.METARQ} --now --dry-run')
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn(f"-e OMP_PROFILE=pbc --dir {self.root / 'lane'} -- omp --resume {nested}\n", moved.stdout)

    def test_a_session_whose_transcript_cannot_be_found_is_refused_before_the_hang_up(self) -> None:
        self.nested_session(None, cmdline=f"omp --resume {self.METARQ}")
        refused = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                'move_hand_off() { echo HANDED-OFF; }\ncmd_move_self')
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertNotIn("HANDED-OFF", refused.stdout)
        self.assertIn(f"no transcript of session {self.METARQ} can be read", refused.stderr)
        self.assertIn("nothing was hung up", refused.stderr)
        # From outside too: no notice and no hand-off.
        outside = self.run_bash(f'move_hand_off() {{ echo HANDED-OFF; }}\ncmd_move_notify {self.METARQ} --now')
        self.assertNotIn("HANDED-OFF", outside.stdout)
        self.assertIn("cannot be moved", outside.stderr)

    def test_a_transcript_the_box_would_not_see_is_refused_before_the_hang_up(self) -> None:
        # Outside every path the box gets: not under the home allow-list, not a --dir. The omp is
        # idle after a resume by that path, so no open file makes the path an inferred --dir.
        nested = self.nested_transcript(self.root / "elsewhere/sessions")
        self.nested_session(None, cmdline=f"omp --resume {nested}")
        refused = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                'move_hand_off() { echo HANDED-OFF; }\ncmd_move_self')
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertNotIn("HANDED-OFF", refused.stdout)
        self.assertIn("is not in any path the box gets", refused.stderr)
        # Naming its directory with --dir makes it reachable.
        allowed = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                f'cmd_move_self --dry-run --dir "{self.root / "elsewhere"}"')
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn(f"-- omp --resume {nested}\n", allowed.stdout)

    def test_the_plan_shows_each_session_s_resume_check(self) -> None:
        """`--plan` runs the move's own resume check: a nested transcript shows the path the box
        will resume, an unreachable one shows REFUSED with the reason, and the summary counts it."""
        nested = self.nested_transcript()
        self.nested_session(nested, environ={"OMP_PROFILE": "pbc"})
        far = self.root / "elsewhere/sessions/-lane" / "2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-00000000f001.jsonl"
        far.parent.mkdir(parents=True)
        far.write_text("", encoding="utf-8")
        self.make_proc(1102, ppid=1100, cwd=self.root / "lane", cmdline=f"omp --resume {far}")
        self.set_pids(1101, 1102)
        self.set_panes({1100: ("%47", "agents:3.1")})
        env = 'move_image_bytes() { echo 280000000; }\nmove_free_bytes() { echo 900000000000; }\n'
        plan = self.run_bash(env + "cmd_move_plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn(f"resume: {nested}", plan.stdout)
        self.assertIn("-e OMP_PROFILE=pbc --dir", plan.stdout)
        self.assertIn(f"REFUSED: its transcript {far} is not in any path the box gets", plan.stdout)
        self.assertIn("resume check: 1 REFUSED, would not come back in a box and are not moved: "
                      "01a19700-0000-7000-8000-00000000f001", plan.stdout)
        doc = json.loads(self.run_bash(env + "cmd_move_plan --json").stdout)
        by = {s["session"]: s for s in doc["sessions"]}
        self.assertEqual(by[self.METARQ]["resume"], str(nested))
        self.assertIsNone(by[self.METARQ]["resume_refused"])
        self.assertIn("is not in any path the box gets", by["01a19700-0000-7000-8000-00000000f001"]["resume_refused"])
        self.assertEqual(doc["summary"]["resume_refused"], 1)

    # ── the omp's own launch flags ──────────────────────────────────────────────────────────
    S2 = "01a170e0-e386-7223-9afa-1de32c879230"

    def flagged_session(self, argv: list[str]) -> Path:
        """S2's shape (2026-11-04): an omp restarted by hand in its pane as `omp --config <file>
        --resume <its nested transcript>`. `argv` is that omp's command line after the executable;
        "{t}" stands for the transcript's path. Returns the transcript."""
        nested = self.home / ".omp/agent/sessions/-lane" \
            / "2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / f"2026-10-25T02-25-48-934Z_{self.S2}.jsonl"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("", encoding="utf-8")
        self.nested_session(nested)
        words = ["/home/u/.mise/installs/omp/18.16.0/bin/omp", *(w.replace("{t}", str(nested)) for w in argv)]
        (self.proc / "1101" / "cmdline").write_bytes(b"".join(w.encode() + b"\0" for w in words))
        write_stub(self.stubs, "agentbox", 'printf "%s\\0" "$@" >"$STUB_AGENTBOX_ARGV"')
        return nested

    def respawned_argv(self) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run `move --self` up to its hand-off, build the pane command from exactly what it hands
        the relauncher (move_pane_command, as move_relaunch does), and run that command's launcher
        half against a stub `agentbox`: the argv a moved pane really starts."""
        moved = self.run_bash(
            'move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
            'move_hand_off() { local sid="$2" resume="$5"; shift 5; echo "PANE:$(move_pane_command "$sid" "$resume" "$@")"; }\n'
            'cmd_move_self')
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        pane = [line[5:] for line in moved.stdout.splitlines() if line.startswith("PANE:")]
        self.assertEqual(len(pane), 1, moved.stdout)
        # The waker half (`( setsid … move --wake … & )`) is left out: it would wait for Envoy.
        launcher = pane[0].split("); ", 1)[1]
        argv_file = self.root / "AGENTBOX_ARGV"
        subprocess.run(["bash", "-c", launcher], env={**self.env, "STUB_AGENTBOX_ARGV": str(argv_file)},
                       check=True, capture_output=True, timeout=60)
        return moved, argv_file.read_bytes().decode().split("\0")[:-1]

    def test_a_move_resumes_the_omp_with_the_config_it_was_launched_with(self) -> None:
        """S2's dry run at 12:52Z on 2026-11-04 would have respawned `omp --config
        /mnt/nvme/sami/frac-verify/omp-bet59.yml --resume <jsonl>` as `omp --resume <jsonl>`: the
        session back on the wrong configuration."""
        config = "/mnt/nvme/sami/frac-verify/omp-bet59.yml"
        nested = self.flagged_session(["--config", config, "--resume", "{t}"])
        dry = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                            'cmd_move_self --dry-run')
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"-- omp --config {config} --resume {nested}\n", dry.stdout)
        _, argv = self.respawned_argv()
        self.assertEqual(argv[argv.index("--") + 1:], ["omp", "--config", config, "--resume", str(nested)])

    def test_every_launch_flag_survives_the_move_and_no_message_is_replayed(self) -> None:
        """No list of flags to keep: every flag and its value comes back, a value holding spaces
        as one word, a `--flag=value` as written, and only the session source (which the move
        names itself) and positional words (omp records one as a message the person typed) go."""
        nested = self.flagged_session([
            "--config", "/x/omp a.yml", "--model", "p/m", "--append-system-prompt", "two words here",
            "--no-title", "--thinking=high", "--some-future-flag", "its value",
            "--resume", "{t}", "a message typed at launch",
        ])
        kept = ["--config", "/x/omp a.yml", "--model", "p/m", "--append-system-prompt", "two words here",
                "--no-title", "--thinking=high", "--some-future-flag", "its value"]
        moved, argv = self.respawned_argv()
        self.assertEqual(argv[argv.index("--") + 1:], ["omp", *kept, "--resume", str(nested)])
        # The line the move prints is the same command, quoted so a person can paste it.
        dry = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                            'cmd_move_self --dry-run')
        line = next(l for l in dry.stdout.splitlines() if l.startswith("  agentbox new "))
        words = shlex.split(line)
        self.assertEqual(words[words.index("--") + 1:], ["omp", *kept, "--resume", str(nested)])

    def test_a_move_that_cannot_read_the_launch_flags_refuses_before_the_hang_up(self) -> None:
        """Moving without them is moving onto the wrong configuration, silently."""
        self.flagged_session(["--config", "/x/a.yml", "--resume", "{t}"])
        write_stub(self.stubs, "mise", "exit 1")
        refused = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                'move_hand_off() { echo HANDED-OFF; }\ncmd_move_self',
                                {"PATH": f"{self.stubs}:/usr/bin:/bin"})
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertNotIn("HANDED-OFF", refused.stdout)
        self.assertIn("launch flags", refused.stderr)
        self.assertIn("nothing was hung up", refused.stderr)

    # ── a nested session's record, and a set that looks short ───────────────────────────────
    def timed_transcript(self, path: Path, calls: Sequence[tuple[str, str, Mapping[str, object]]]) -> Path:
        """A transcript at `path` holding those (timestamp, tool, arguments) calls."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({
            "type": "message", "timestamp": ts,
            "message": {"role": "assistant", "content": [{"type": "toolCall", "name": name, "arguments": args}]},
        }) + "\n" for ts, name, args in calls), encoding="utf-8")
        return path

    def test_a_nested_session_s_record_is_read_through_its_own_omp(self) -> None:
        """S2's transcript is one level below the bucket, inside the session that started it, and
        the record reader lists only `<bucket>/<file>`: its record was read from no file, and its
        dry run named its working directory and its one --dir while its transcript named
        /mnt/nvme/sami/frac-verify 61 times that day. --self and --plan both read it now."""
        sessions = self.home / ".omp/agent/sessions"
        nested = sessions / "-lane" / "2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / f"2026-10-25T02-25-48-934Z_{self.S2}.jsonl"
        state = self.home / "frac-verify"
        (state / "s2-scratch").mkdir(parents=True)
        (state / "s2-scratch" / "p3-cars.md").write_text("x\n", encoding="utf-8")
        self.timed_transcript(nested, [
            ("2026-11-01T10:00:00.000Z", "read", {"path": f"{state}/s2-scratch/p3-cars.md"}),
        ])
        self.nested_session(nested)
        env = {"AGENTBOX_SESSION_ROOTS": str(sessions)}
        moved = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                              'cmd_move_self --dry-run', env)
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn(f"--dir {state}/s2-scratch", moved.stdout)
        self.assertIn("its own record today", moved.stdout)
        plan = self.run_bash('move_image_bytes() { echo 280000000; }\nmove_free_bytes() { echo 900000000000; }\n'
                             'cmd_move_plan --json', env)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        doc = {s["session"]: s for s in json.loads(plan.stdout)["sessions"]}
        self.assertIn(f"{state}/s2-scratch", [d["path"] for d in doc[self.S2]["dirs"]])

    def test_the_dry_run_says_when_the_inferred_set_is_much_smaller_than_the_transcript_s(self) -> None:
        """The threshold, row by row: it warns when at least two trees the transcript names in
        the last 24 hours are outside the box AND the box gets fewer than half of them; one tree
        left out, or a box that gets most of them, is quiet. The record (today, from 12:00Z here)
        sees none of the 10:00Z calls, as the record of a nested session saw nothing at all."""
        sessions = self.home / ".omp/agent/sessions"
        transcript = sessions / "-lane" / f"2026-11-01T09-00-00-000Z_{self.S2}.jsonl"
        trees = {}
        for name in ("a", "b", "c", "d", "e"):
            trees[name] = self.home / "tmp" / name
            trees[name].mkdir(parents=True)
            (trees[name] / "f").write_text("x\n", encoding="utf-8")
        env = {"AGENTBOX_SESSION_ROOTS": str(sessions), "AGENTBOX_MOVE_SINCE": "2026-11-01T12:00:00Z",
               "AGENTBOX_MOVE_SHORT_SINCE": "2026-11-01T00:00:00Z"}
        self.nested_session(transcript)

        def dry_run(before: str, after: str) -> str:
            calls = [("2026-11-01T10:00:00.000Z", "read", {"path": f"{trees[n]}/f"}) for n in before]
            calls += [("2026-11-01T13:00:00.000Z", "read", {"path": f"{trees[n]}/f"}) for n in after]
            self.timed_transcript(transcript, calls)
            result = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                   'cmd_move_self --dry-run', env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        # Two trees named, the box gets neither: it says so, naming both.
        out = dry_run("ab", "")
        self.assertIn("WARNING: the inferred set looks short", out)
        self.assertIn("names 2 trees", out)
        self.assertIn(f"  {trees['a']}\n", out)
        self.assertIn(f"  {trees['b']}\n", out)
        # One tree left out is a file read elsewhere as often as a lost tree: quiet.
        self.assertNotIn("WARNING", dry_run("a", ""))
        # Two left out but the box gets three of five: the inference worked; quiet.
        self.assertNotIn("WARNING", dry_run("ab", "cde"))

    def relaunch(self, environ: dict[str, str], respawn_fails: bool = False,
                 caller: dict[str, str] | None = None) -> list[str]:
        """Run the detached relauncher of `--all`/`move <id>`/`--now` for one session and return the
        tmux calls it made. The omp's pid is above any pid_max, so its hang-up and liveness checks
        reach no real process."""
        lane = self.root / "lane"
        lane.mkdir(exist_ok=True)
        self.make_proc(999999999, cwd=lane, session="01a170c2-69f0-7542-a611-195ce0c4a111", environ=environ)
        args = self.root / "TMUX_ARGS"
        args.write_text("", encoding="utf-8")
        write_stub(self.stubs, "tmux", "\n".join([
            f'printf "%s\\n" "$*" >>"{args}"',
            'case " $* " in',
            '  *" respawn-pane "*) exit ' + ("1" if respawn_fails else "0") + " ;;",
            '  *" display-message "*) printf "42507\\n" ;;',
            "esac",
            "exit 0",
        ]))
        result = self.run_bash(
            f'move_relaunch 999999999 01a170c2-69f0-7542-a611-195ce0c4a111 %70 "{lane}" '
            f'"{self.session_file("01a170c2-69f0-7542-a611-195ce0c4a111")}" --dir "{lane}"',
            {"AGENTBOX_RESPAWN_TRIES": "1", "AGENTBOX_RESPAWN_WAIT": "0", **(caller or {})},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return args.read_text(encoding="utf-8").splitlines()

    def test_the_relauncher_drives_the_pane_on_the_target_omps_own_server(self) -> None:
        # The caller's TMUX names another server; the target omp's own wins.
        calls = self.relaunch({"TMUX": "/sock/tmux-1000/default,28813,1", "TMUX_PANE": "%70"},
                              caller={"TMUX": "/other/server,1,1"})
        self.assertTrue(calls)
        self.assertTrue(all(c.startswith("-S /sock/tmux-1000/default ") for c in calls), calls)
        self.assertTrue(any(c.startswith("-S /sock/tmux-1000/default respawn-pane -k -t %70 ") for c in calls), calls)

    def test_a_respawn_that_fails_types_the_launcher_on_the_same_server(self) -> None:
        calls = self.relaunch({"TMUX": "/sock/tmux-1000/default,28813,1"}, respawn_fails=True)
        self.assertTrue(any(c.startswith("-S /sock/tmux-1000/default send-keys -t %70 ") for c in calls), calls)
        self.assertTrue(all(c.startswith("-S /sock/tmux-1000/default ") for c in calls), calls)

    def test_a_target_without_tmux_in_its_environment_uses_the_callers_server(self) -> None:
        calls = self.relaunch({})
        self.assertTrue(calls)
        self.assertFalse(any(c.startswith("-S ") for c in calls), calls)

    def test_a_pane_tmux_answers_empty_for_is_gone_and_not_respawned(self) -> None:
        """tmux 3.8 answers `display-message -t <gone pane>` with exit 0 and an empty line, so the
        exit code said a closed pane was there and the relauncher tried `respawn-pane` on it every
        15 s for 10 minutes (pane %1665 of a drill session, 2026-11-02T15:19:08Z)."""
        lane = self.root / "lane"
        lane.mkdir()
        sid = "01a170c2-69f0-7542-a611-195ce0c4a111"
        self.make_proc(999999999, cwd=lane, session=sid, environ={"TMUX": "/sock/tmux-1000/default,28813,1"})
        args = self.root / "TMUX_ARGS"
        args.write_text("", encoding="utf-8")
        write_stub(self.stubs, "tmux", f'printf "%s\\n" "$*" >>"{args}"\nexit 0')
        result = self.run_bash(
            f'move_relaunch 999999999 {sid} %70 "{lane}" "{self.session_file(sid)}" --dir "{lane}"',
            {"AGENTBOX_RESPAWN_TRIES": "3", "AGENTBOX_RESPAWN_WAIT": "0"},
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"move {sid}: pane %70 is gone; nothing respawned.", result.stdout)
        calls = args.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(" respawn-pane " in f" {c} " for c in calls), calls)

    def test_the_relauncher_logs_a_dir_gone_since_the_spec_and_the_launcher_drops_it(self) -> None:
        """A respawn can run up to ten minutes after the spec was read, and the old omp's TMPDIR
        is reaped minutes after it exits: the pane's launcher leaves such a --dir out
        (--drop-gone-dirs), and the move's log, the one record anyone reads, names it."""
        lane = self.root / "lane"
        lane.mkdir()
        gone = self.root / "session-tmp" / "53458-LivaHYZv"
        sid = "01a1798a-99af-7266-95dd-fa4be35f9109"
        self.make_proc(999999999, cwd=lane, session=sid, environ={"TMUX": "/sock/tmux-1000/default,28813,1"})
        args = self.root / "TMUX_ARGS"
        args.write_text("", encoding="utf-8")
        write_stub(self.stubs, "tmux", "\n".join([
            f'printf "%s\\n" "$*" >>"{args}"',
            'case " $* " in *" display-message "*) printf "%%23\\n" ;; esac',
            "exit 0",
        ]))
        result = self.run_bash(
            f'move_relaunch 999999999 {sid} %23 "{lane}" "{self.session_file(sid)}" --dir "{lane}" --dir "{gone}"',
            {"AGENTBOX_RESPAWN_TRIES": "1", "AGENTBOX_RESPAWN_WAIT": "0"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"move {sid}: --dir {gone} no longer exists; the box starts without it", result.stdout)
        respawn = [c for c in args.read_text(encoding="utf-8").splitlines() if " respawn-pane " in f" {c} "]
        self.assertEqual(len(respawn), 1, respawn)
        self.assertIn("agentbox new --drop-gone-dirs --dir", self.pane_command(respawn[0]))

    def test_a_session_file_names_the_session_in_full_and_a_truncated_name_is_no_id(self) -> None:
        """A prefix would resume another session, so only the 36-character id in the transcript's
        name counts; everything else reads as "no id" and is refused rather than guessed."""
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(600, comm="bash", ppid=1, cwd=lane)
        self.make_proc(601, cwd=lane, ppid=600, session="01a19700-0000-7000-8000-00000000b001")
        self.make_proc(602, cwd=lane, ppid=600)
        truncated = self.home / ".omp/agent/sessions/-work/2026-11-01T09:00:00Z_01a19700.jsonl"
        truncated.parent.mkdir(parents=True, exist_ok=True)
        truncated.write_text("", encoding="utf-8")
        os.symlink(str(truncated), self.proc / "602" / "fd" / "21")
        self.set_pids(601, 602)
        self.set_panes({600: ("%9", "agents:2.1")})
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(rows["601"][2], "01a19700-0000-7000-8000-00000000b001")
        self.assertEqual(rows["602"][2], "")

    def test_an_omp_resumed_from_a_subagent_transcript_is_given_no_session_id(self) -> None:
        """Two live omp processes on 2026-11-01 were started as
        `omp --resume …/<parent id>/<session id>/ArityLane.jsonl`. A pattern that took the last
        uuid anywhere in that path would have handed both the id of a third, live session, and a
        move would then have resumed one session in three boxes. The id comes from the file
        name, `_<id>.jsonl`, and from nowhere else."""
        lane = self.root / "lane"
        lane.mkdir()
        victim = "01a19700-0000-7000-8000-00000000b101"
        nested = (
            f"{self.home}/.omp/agent/sessions/-lane/2026-10-14T17-14-49-559Z_{victim}"
            f"/2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-00000000b102/ArityLane.jsonl"
        )
        self.make_proc(610, comm="bash", ppid=1, cwd=lane)
        self.make_proc(611, cwd=lane, ppid=610, session=victim)
        self.make_proc(612, cwd=lane, ppid=610, cmdline=f"omp --resume {nested}")
        self.make_proc(613, cwd=lane, ppid=610, cmdline=f"omp --resume {nested}")
        self.set_pids(611, 612, 613)
        self.set_panes({610: ("%9", "agents:2.2")})
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(rows["611"][2], victim)
        self.assertEqual(rows["612"][2], "")
        self.assertEqual(rows["613"][2], "")

    def test_a_session_id_two_processes_claim_goes_to_the_one_holding_it(self) -> None:
        """A `--resume <id>` argument is the second source, for a session idle after a resume
        that holds no writer. Where two processes name one id, only the holder keeps it."""
        lane = self.root / "lane"
        lane.mkdir()
        shared = "01a19700-0000-7000-8000-00000000b201"
        lone = "01a19700-0000-7000-8000-00000000b202"
        self.make_proc(620, comm="bash", ppid=1, cwd=lane)
        self.make_proc(621, cwd=lane, ppid=620, session=shared, cmdline=f"omp --resume {shared}")
        self.make_proc(622, cwd=lane, ppid=620, cmdline=f"omp --resume {shared}")
        self.make_proc(623, cwd=lane, ppid=620, cmdline=f"omp --resume {lone}")
        self.set_pids(621, 622, 623)
        self.set_panes({620: ("%9", "agents:2.3")})
        rows = {row[1]: row for row in self.census()}
        self.assertEqual(rows["621"][2], shared)
        self.assertEqual(rows["622"][2], "")
        self.assertIn("must never resume one session twice", rows["622"][6])
        # An id only one process claims is its own, and a move may use it.
        self.assertEqual(rows["623"][2], lone)

    def test_a_session_whose_id_cannot_be_read_is_never_moved(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(700, comm="bash", ppid=1, cwd=lane)
        self.make_proc(701, cwd=lane, ppid=700)
        self.set_pids(701)
        self.set_panes({700: ("%3", "agents:3.1")})
        plan = self.run_bash("cmd_move_plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("holds no session file open", plan.stdout)
        self.assertIn("0 with a spec, 1 that need a decision", plan.stdout)
        # --self refuses for the same reason rather than resuming a session it has guessed.
        selfrun = self.run_bash('move_own_omp() { echo 701; }\ncmd_move_self --dry-run')
        self.assertEqual(selfrun.returncode, 1)
        self.assertIn("cannot name its session in full", selfrun.stderr)

    # ── the two refusals ────────────────────────────────────────────────────────────────────
    def test_a_box_that_would_take_the_disk_under_its_reserve_is_refused(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(800, comm="bash", ppid=1, cwd=lane)
        self.make_proc(801, cwd=lane, ppid=800, session="01a19700-0000-7000-8000-00000000c001")
        self.set_pids(801)
        self.set_panes({800: ("%5", "agents:4.1")})
        # 18.6 GiB free on /mnt/nvme, whose reserve is 20 GiB: the box is refused, and the refusal
        # comes before anything is touched, so the dry run never prints its launch.
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 20000000000; fi')
        refused = self.run_bash(
            'move_own_omp() { echo 801; }\nmove_image_bytes() { echo 280000000; }\ncmd_move_self --dry-run'
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn("under its 20.0 GiB reserve", refused.stderr)
        self.assertEqual(refused.stdout, "")
        # 74.5 GiB free is under the retired disk-fill-watch's 84 GB alert floor, but an alert floor is
        # not a reason to refuse: the same box is allowed through to its dry run.
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 80000000000; fi')
        allowed = self.run_bash(
            'move_own_omp() { echo 801; }\nmove_image_bytes() { echo 280000000; }\ncmd_move_self --dry-run'
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn(
            f"agentbox new --dir {lane} -- omp --resume {self.session_file('01a19700-0000-7000-8000-00000000c001')}\n",
            allowed.stdout,
        )

    def test_a_session_inside_a_box_can_move_again_with_one_more_dir(self) -> None:
        """A box must not be a one-way door. Every box defect found so far is fixed by moving
        again with one more --dir, and a boxed session could do neither: the path is the HOST's,
        so checking it in the box's own view answered `--dir '<path>' is not an existing
        directory`, and --self then refused outright."""
        host_only = "/mnt/nvme/sami/tmp/a-path-this-box-does-not-have"
        self.assertFalse(Path(host_only).exists(), "the fixture needs a path this host lacks")
        nested = self.home / ".omp/agent/sessions/-lane/2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / "2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-000000000d09.jsonl"
        env = {
            "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa",
            "AGENTBOX_DIRS": f"{self.home}/lane:{self.home}/evidence",
            "OMP_SESSION_ID": "01a19700-0000-7000-8000-000000000d09",
            "PI_SESSION_FILE": str(nested),
            "TMUX_PANE": "%7",
        }
        result = self.run_bash(f'cmd_move_self --dry-run --dir "{host_only}"', env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already in box agentbox-aaaaaaaaaaaa", result.stdout)
        # This box's own paths, then the new one, and the session resumed by its transcript.
        self.assertIn(
            f"--dir {self.home}/lane --dir {self.home}/evidence --dir {host_only} -- omp --resume {nested}\n",
            result.stdout,
        )
        # A box started with no --dir has nothing to carry, and says so instead of guessing.
        bare = self.run_bash("cmd_move_self --dry-run", {"AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa"})
        self.assertEqual(bare.returncode, 1)
        self.assertIn("no --dir", bare.stderr)

    def test_a_boxed_session_keeps_its_store_and_envoy_registration_when_it_moves_again(self) -> None:
        """A session on file storage moves into a box made without the session database route
        (`agentbox new -e OMP_SESSION_STORAGE=file`), as an in-place restart keeps it on file
        storage; a session on SQL moves into a box with the route, as before. The new box
        registers the session with Envoy under another key, which the listener takes only with the
        session's registration proof: a session with none (I9378, 2026-12-24) is refused before
        the hang-up and told to restart in place first, which keeps the box's key."""
        sid = "01a19700-0000-7000-8000-000000000d09"
        nested = self.home / ".omp/agent/sessions/-lane" / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("{}\n", encoding="utf-8")
        env = {"AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": f"{self.home}/lane",
               "OMP_SESSION_ID": sid, "PI_SESSION_FILE": str(nested), "TMUX_PANE": "%7"}
        for storage, kept in (("", True), ("file", True), ("sql", False)):
            with self.subTest(storage=storage or "unset"):
                dry = self.run_bash("cmd_move_self --dry-run", {**env, **({"OMP_SESSION_STORAGE": storage} if storage else {})})
                self.assertEqual(dry.returncode, 0, dry.stderr)
                words = shlex.split(next(l for l in dry.stdout.splitlines() if l.startswith("  agentbox new ")))
                self.assertEqual("OMP_SESSION_STORAGE=file" in words[:words.index("--")], kept, words)
        # The pane's own command, not only the line the move prints.
        self.target()
        envoy = self.home / ".config/legion/envoy.json"
        envoy.parent.mkdir(parents=True, exist_ok=True)
        envoy.write_text("{}\n", encoding="utf-8")
        self.local_tmux.write_text("", encoding="utf-8")
        refused = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', env)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("no Envoy registration proof", refused.stderr)
        self.assertIn("run `agentbox restart` first", refused.stderr)
        self.assertIn("Nothing was hung up", refused.stderr)
        self.assertNotIn("respawn-pane", self.local_tmux.read_text(encoding="utf-8"))
        proofs = self.home / ".omp/agent/envoy-proofs"
        proofs.mkdir(parents=True, exist_ok=True)
        (proofs / sid).write_text("p" * 43, encoding="utf-8")
        moved = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', env)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        respawn = self.local_tmux.read_text(encoding="utf-8")
        self.assertIn("respawn-pane", respawn)
        self.assertIn("agentbox new --drop-gone-dirs -e OMP_SESSION_STORAGE=file --dir", respawn)

    def test_a_box_that_cannot_write_host_paths_moves_again_into_one(self) -> None:
        """`agentbox new --no-host-writes` is a box with no writable host path but the ones its
        caller named, for a harness running replayed or untrusted sessions. The flag is in
        neither the session environment nor the --dir list, so a re-box rebuilt the launcher
        without it and the session came back with ~/src, the durable disk and every home
        allow-list entry writable again -- the surface the flag was added to close
        (dispatch://BET-831). The box reads AGENTBOX_NO_HOST_WRITES (session_env)."""
        sid = "01a19700-0000-7000-8000-000000000d11"
        lane = self.home / "lane"
        # Under a --dir of this box: a transcript in the box's own store would not survive the
        # move, and the move refuses that before it hangs anything up (the test below).
        nested = lane / "sessions" / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("{}\n", encoding="utf-8")
        env = {"AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": str(lane),
               "OMP_SESSION_ID": sid, "PI_SESSION_FILE": str(nested), "TMUX_PANE": "%7"}
        sandboxed = {**env, "AGENTBOX_NO_HOST_WRITES": "1"}
        dry = self.run_bash("cmd_move_self --dry-run", sandboxed)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        words = shlex.split(next(l for l in dry.stdout.splitlines() if l.startswith("  agentbox new ")))
        self.assertIn("--no-host-writes", words[:words.index("--")], words)
        # The control: an ordinary box names no flag, so the line above is this box's own.
        plain = self.run_bash("cmd_move_self --dry-run", env)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertNotIn("--no-host-writes", plain.stdout)
        # The pane's own command, not only the line the move prints.
        self.target()
        self.local_tmux.write_text("", encoding="utf-8")
        moved = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', sandboxed)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [respawn] = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertIn("agentbox new --drop-gone-dirs --no-host-writes", self.pane_command(respawn))

    def test_such_a_box_refuses_to_move_a_transcript_that_would_not_survive_it(self) -> None:
        """A box that cannot write host paths keeps the session store inside itself
        (~/.omp/agent/sessions is a directory under the box, since a shared ~/.omp is read-only
        there), and the box dies at the respawn. Moving then resumed a path the new box does
        not have: the pane is taken, the old box is gone and the session is lost. The refusal
        comes before the hang-up and names what would keep the record."""
        sid = "01a19700-0000-7000-8000-000000000d12"
        inside = self.home / ".omp/agent/sessions/-lane" / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.write_text("{}\n", encoding="utf-8")
        env = {"AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": f"{self.home}/lane",
               "OMP_SESSION_ID": sid, "PI_SESSION_FILE": str(inside), "TMUX_PANE": "%7",
               "AGENTBOX_NO_HOST_WRITES": "1"}
        self.target()
        self.local_tmux.write_text("", encoding="utf-8")
        refused = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', env)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("this box's own session store", refused.stderr)
        self.assertIn("nothing was hung up", refused.stderr.lower())
        self.assertIn("--dir", refused.stderr)
        self.assertEqual(self.local_tmux.read_text(encoding="utf-8"), "", "nothing was respawned")
        # The control, same box: a transcript under one of its --dir paths moves.
        kept = self.home / "lane" / "sessions" / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text("{}\n", encoding="utf-8")
        ok = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self --dry-run',
                           {**env, "PI_SESSION_FILE": str(kept)})
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        # A --dir the move adds is not on the host yet, so a copy under it dies with this box
        # too; and a --dir above the session store does not make the store the host's.
        elsewhere = self.home / "elsewhere" / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        elsewhere.parent.mkdir(parents=True, exist_ok=True)
        elsewhere.write_text("{}\n", encoding="utf-8")
        for added, transcript in ((elsewhere.parent, elsewhere), (self.home / ".omp/agent", inside)):
            with self.subTest(added=str(added)):
                lost = self.run_bash(f'move_own_omp() {{ return 1; }}\ncmd_move_self --dry-run --dir "{added}"',
                                     {**env, "PI_SESSION_FILE": str(transcript)})
                self.assertEqual(lost.returncode, 1, lost.stdout)
                self.assertIn("this box's own session store", lost.stderr)
        # Nor does such a --dir among the box's own: the store inside it is still the box's.
        above = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self --dry-run',
                              {**env, "AGENTBOX_DIRS": f"{self.home}/.omp/agent"})
        self.assertEqual(above.returncode, 1, above.stdout)
        self.assertIn("this box's own session store", above.stderr)
        # One the move adds inside the store is the host's directory, not the box's own file.
        added_inside = self.run_bash(f'move_own_omp() {{ return 1; }}\ncmd_move_self --dry-run --dir "{inside.parent}"',
                                     {**env, "AGENTBOX_DIRS": f"{self.home}/.omp/agent"})
        self.assertEqual(added_inside.returncode, 1, added_inside.stdout)
        self.assertIn("this box's own session store", added_inside.stderr)
        # A --dir inside the store is bound over it from the host, so a transcript there moves.
        bound = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self --dry-run',
                              {**env, "AGENTBOX_DIRS": str(inside.parent)})
        self.assertEqual(bound.returncode, 0, bound.stdout + bound.stderr)
        # And an ordinary box, whose ~/.omp is the host's, moves with the same transcript.
        plain_env = {k: v for k, v in env.items() if k != "AGENTBOX_NO_HOST_WRITES"}
        plain = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self --dry-run', plain_env)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)

    def test_the_boxs_label_holds_when_the_process_dropped_the_variable(self) -> None:
        """A session can start omp without AGENTBOX_NO_HOST_WRITES; its box's label stays."""
        environ = self.home / "proc" / "4242"
        environ.mkdir(parents=True, exist_ok=True)
        (environ / "environ").write_bytes(b"HOME=/x\0")
        for label, status in (("1", 0), ("", 1)):
            with self.subTest(label=label):
                write_stub(self.stubs, "docker", f'echo "{label}"')
                got = self.run_bash(f'PROC="{self.home}/proc"\nmove_session_no_host_writes 4242 agentbox-0123456789ab')
                self.assertEqual(got.returncode, status, got.stdout + got.stderr)

    def test_a_host_move_takes_the_flag_from_the_session_it_moves(self) -> None:
        """`agentbox move <id> --now` and `--plan` build the spec on the host, where the shell's
        own AGENTBOX_NO_HOST_WRITES is nobody's sandbox. The session's own environment decides:
        a session that runs in such a box keeps the flag, and one that does not never gets it,
        whatever shell the move is run from. move_pane_command, which writes the pane's line
        from that spec, adds nothing of its own."""
        nested = self.nested_transcript()
        self.nested_session(nested, environ={"AGENTBOX_NO_HOST_WRITES": "1"})
        moved = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                              f"cmd_move_notify {self.METARQ} --now --dry-run")
        self.assertEqual(moved.returncode, 0, moved.stderr)
        line = next(l for l in moved.stdout.splitlines() if "agentbox new " in l)
        words = shlex.split(line[line.index("agentbox new "):])
        self.assertIn("--no-host-writes", words[:words.index("--")], line)
        # The spec the hand-off is given, and the pane line built from it: the flag is an
        # `agentbox new` option in both, and named once.
        handed = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                               'move_hand_off() { echo "HANDOFF ${*}"; }\n'
                               f"cmd_move_notify {self.METARQ} --now")
        self.assertEqual(handed.returncode, 0, handed.stderr)
        handoff = next(l for l in handed.stdout.splitlines() if l.startswith("HANDOFF "))
        self.assertEqual(handoff.count("--no-host-writes"), 1, handoff)
        pane = self.run_bash(f'move_pane_command {self.METARQ} {nested} '
                             f'--no-host-writes --dir {self.root / "lane"}')
        self.assertEqual(pane.returncode, 0, pane.stderr)
        self.assertEqual(pane.stdout.count("--no-host-writes"), 1, pane.stdout)
        pane_words = shlex.split(pane.stdout[pane.stdout.index("agentbox new "):])
        self.assertIn("--no-host-writes", pane_words[:pane_words.index("--")], pane.stdout)
        # The control: the same move, from a shell that has the variable, for a session that
        # does not. The caller's sandbox is not the session's, in the spec or in the pane line.
        for pid in (1100, 1101):
            shutil.rmtree(self.proc / str(pid))
        self.nested_session(nested, environ={"OMP_PROFILE": "pbc"})
        plain = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                              f"cmd_move_notify {self.METARQ} --now --dry-run",
                              {"AGENTBOX_NO_HOST_WRITES": "1"})
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("--no-host-writes", plain.stdout)
        plain_pane = self.run_bash(f'move_pane_command {self.METARQ} {nested} --dir {self.root / "lane"}',
                                   {"AGENTBOX_NO_HOST_WRITES": "1"})
        self.assertEqual(plain_pane.returncode, 0, plain_pane.stderr)
        self.assertNotIn("--no-host-writes", plain_pane.stdout)

    def test_a_move_whose_sandbox_cannot_be_read_is_refused(self) -> None:
        """The two records of a box's sandbox are the session's environment and the container's
        label. A read that answers neither must not read as "no": that rebuilds the session
        writable with nothing said, which is the hole this closes. It refuses instead, and says
        what it could not read."""
        nested = self.nested_transcript()
        self.nested_session(nested, environ={"OMP_PROFILE": "pbc"})
        # The pid is found by the census, which reads other files, and its environment cannot be
        # read: the shape of a process that ended between the two reads, or one this user may
        # not read.
        (self.proc / "1101" / "environ").unlink()
        unreadable = self.run_bash(
            'move_image_bytes() { echo 280000000; }\n'
            'move_hand_off() { echo HANDED-OFF; }\n'
            f"cmd_move_notify {self.METARQ} --now")
        self.assertNotIn("HANDED-OFF", unreadable.stdout)
        self.assertIn("cannot be read", unreadable.stderr)
        self.assertIn("could be given back every host path it was started without", unreadable.stderr)
        # The control: the same session, with an environment that reads, is moved.
        (self.proc / "1101" / "environ").write_bytes(b"OMP_PROFILE=pbc\0")
        read = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                             'move_hand_off() { echo HANDED-OFF; }\n'
                             f"cmd_move_notify {self.METARQ} --now")
        self.assertIn("HANDED-OFF", read.stdout, read.stderr)

    def test_only_dirs_drops_the_binds_a_box_inherited(self) -> None:
        """A re-box adds to the box's own --dir list, so a session could not shed a bind it had
        been given: SQLPAGE's box carried the whole shared /mnt/nvme/sami/wt into every new box
        it asked for (2026-11-04). --only-dirs makes the named paths the whole list."""
        nested = self.home / ".omp/agent/sessions/-lane/2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / "2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-000000000d09.jsonl"
        env = {
            "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa",
            "AGENTBOX_DIRS": f"{self.home}/lane:{self.home}/shared-root",
            "OMP_SESSION_ID": "01a19700-0000-7000-8000-000000000d09",
            "PI_SESSION_FILE": str(nested),
            "TMUX_PANE": "%7",
        }
        kept = self.run_bash(f'cmd_move_self --dry-run --only-dirs --dir "{self.home}/lane"', env)
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn(f"--dir {self.home}/lane -- omp --resume {nested}\n", kept.stdout)
        self.assertNotIn("shared-root", kept.stdout, "an inherited bind survived --only-dirs")
        # The same for a move to another machine, from inside a box.
        self.moving_session()
        self.target()
        to_env = {**env, "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81"}
        moved = self.run_bash(
            f'move_own_omp() {{ echo 999999901; }}\ncd "{self.lane}"\n'
            f'cmd_move_to --to devbox --accept-orphans --dry-run --only-dirs --dir "{self.lane}"', to_env)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotIn("shared-root", moved.stdout)
        # Named with no --dir, and on the host, it is refused rather than guessed at.
        empty = self.run_bash("cmd_move_self --dry-run --only-dirs", env)
        self.assertEqual(empty.returncode, 1)
        self.assertIn("name at least one --dir", empty.stderr)
        on_host = self.run_bash(f'cmd_move_self --dry-run --only-dirs --dir "{self.lane}"',
                                {"OMP_SESSION_ID": self.TO})
        self.assertEqual(on_host.returncode, 1)
        self.assertIn("already in a box", on_host.stderr)

    def test_a_re_box_keeps_a_host_path_this_box_cannot_see(self) -> None:
        """A re-box exists to ADD a path, and a box sees only what it was given, so testing each
        --dir in the box's own namespace dropped exactly the new one: LINUX-1301 lost
        /mnt/nvme/sami/linuxadapt/deploy-ossvtls1 with "a box may not be given it" at 05:05Z on
        2026-11-04. The host's launcher judges it instead (--drop-gone-dirs)."""
        host_only = "/mnt/nvme/sami/tmp/a-path-this-box-does-not-have"
        self.assertFalse(Path(host_only).exists(), "the fixture needs a path this host lacks")
        self.target()  # for its tmux stub, which records what the pane is respawned with
        # The box's omp, which move_own_omp names below: its launch flags go into the new box.
        self.make_proc(999999901)
        nested = self.home / ".omp/agent/sessions/-lane/2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / "2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-000000000d09.jsonl"
        # A real re-box resumes this transcript, and refuses before the respawn when it is not a
        # regular file (dispatch://INFRA-1720): the session's transcript is there.
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("{}\n", encoding="utf-8")
        env = {
            "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa",
            "AGENTBOX_DIRS": f"{self.home}/lane",
            "OMP_SESSION_ID": "01a19700-0000-7000-8000-000000000d09",
            "PI_SESSION_FILE": str(nested),
            "TMUX_PANE": "%7",
        }
        run = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\nmove_orphans_gate() {{ return 0; }}\n'
                            f'cmd_move_self --dir "{host_only}"', env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        respawn = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertEqual(len(respawn), 1, respawn)
        command = self.pane_command(respawn[0])
        self.assertIn(f"--dir {host_only}", command, "the new path was dropped by the box's own view")
        self.assertIn(f"--dir {self.home}/lane", command)
        self.assertNotIn("a box may not be given it", run.stderr)

    def test_a_box_move_wakes_the_resumed_session_outside_the_discarded_box_cache(self) -> None:
        """Run the in-box respawn through real tmux, not a stub accepting its arguments.
        The old box cache is private and removed on close; the host-side waker must still run."""
        tmux = shutil.which("tmux", path="/usr/bin:/bin")
        if tmux is None:
            self.skipTest("tmux is not installed")
        sid = "01a19700-0000-7000-8000-000000000d10"
        cache = self.root / "old-box-cache"
        cache.mkdir()
        launched = self.root / "LAUNCHED"
        self.make_proc(999999901, session=sid)
        self.set_pids(999999901)
        (self.stubs / "tmux").unlink()
        write_stub(self.stubs, "agentbox", f'rm -rf "$XDG_CACHE_HOME"; touch "{launched}"')
        write_stub(self.stubs, "envoy",
                   f'if [[ "$1" == ps ]]; then echo \'[{{"session_id":"{sid}","updated_at":99999999999999}}]\'; '
                   f'else {ENVOY_RECORD}; fi')
        sock = str(self.root / "tmux.sock")
        env = {**self.env, "XDG_CACHE_HOME": str(cache), "TMUX": ""}
        subprocess.run([tmux, "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "move", "sleep 600"],
                       env=env, check=True, capture_output=True, timeout=30)
        self.addCleanup(subprocess.run, [tmux, "-S", sock, "kill-server"], env=env, capture_output=True, timeout=30)
        # tearDown removes the fixture tree, the socket with it, before any cleanup runs, so the
        # kill-server above reaches nothing: every run left this server and its respawned pane's
        # `bash -i` (30 of them on sami-devbox on 2026-11-16, the oldest 9 days old). By pid it goes.
        server = int(subprocess.check_output([tmux, "-S", sock, "display-message", "-p", "#{pid}"],
                                             env=env, text=True, timeout=30).strip())
        self.addCleanup(lambda: os.path.exists(f"/proc/{server}") and os.kill(server, signal.SIGTERM))
        pane = subprocess.check_output([tmux, "-S", sock, "display-message", "-p", "#{pane_id}"],
                                       env=env, text=True, timeout=30).strip()
        run = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self --only-dirs --dir "$HOME"', {
            **env, "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "OMP_SESSION_ID": sid,
            "PI_SESSION_FILE": str(self.session_file(sid)), "TMUX": f"{sock},0,0", "TMUX_PANE": pane,
            "AGENTBOX_WAKE_WAIT": "5", "AGENTBOX_WAKE_TOTAL": "5",
        })
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if launched.exists() and "send" in (self.root / "STUB_ENVOY").read_text():
                break
            time.sleep(0.1)
        self.assertTrue(launched.exists(), "the real tmux respawn did not run the launcher")
        self.assertFalse(cache.exists(), "the old box cache was not discarded")
        self.assertIn(f"send\n--source\nenvoy\n--message-file\n-\n{sid}\n", (self.root / "STUB_ENVOY").read_text(),
                      "the resumed session got no wake after the old box cache disappeared")

    # ── notifying other sessions ────────────────────────────────────────────────────────────
    def test_each_named_session_gets_the_notice_with_its_own_launch_line(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(900, comm="bash", ppid=1, cwd=lane)
        self.make_proc(901, cwd=lane, ppid=900, session="01a19700-0000-7000-8000-00000000d001")
        self.make_proc(902, comm="bash", ppid=1, cwd="/work")
        self.make_proc(
            903,
            cwd="/work",
            ppid=902,
            session="01a19700-0000-7000-8000-00000000d002",
            cgroup="0::/system.slice/docker-ccccccccccccdddddddddddd.scope",
        )
        self.set_pids(901, 903)
        self.set_panes({900: ("%5", "agents:5.1"), 902: ("%6", "agents:5.2")})
        self.set_containers({"ccccccccccccdddddddddddd": "grader-77"})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 214748364800; fi')
        sent = self.run_bash("move_image_bytes() { echo 280000000; }\ncmd_move --all")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        notice = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertIn("01a19700-0000-7000-8000-00000000d001", notice)
        self.assertIn("agentbox move --self", notice)
        self.assertIn("Do not stop, delay or shorten any work", notice)
        self.assertIn(
            f"agentbox new --dir {lane} -- omp --resume {self.session_file('01a19700-0000-7000-8000-00000000d001')}`", notice
        )
        # The sandboxed omp is not a session on this host and is never notified.
        self.assertNotIn("01a19700-0000-7000-8000-00000000d002", notice)

    def test_a_dry_run_notifies_nobody(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(910, comm="bash", ppid=1, cwd=lane)
        self.make_proc(911, cwd=lane, ppid=910, session="01a19700-0000-7000-8000-00000000e001")
        self.set_pids(911)
        self.set_panes({910: ("%5", "agents:6.1")})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 214748364800; fi')
        result = self.run_bash("move_image_bytes() { echo 280000000; }\ncmd_move --all --dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would notify 01a19700-0000-7000-8000-00000000e001", result.stdout)
        self.assertEqual((self.root / "STUB_ENVOY").read_text(encoding="utf-8"), "")

    def test_the_plan_counts_every_class_and_the_disk_the_boxes_would_take(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(920, comm="bash", ppid=1, cwd=lane)
        self.make_proc(921, cwd=lane, ppid=920, session="01a19700-0000-7000-8000-00000000f001")
        self.make_proc(922, cwd=lane, ppid=921, session="01a19700-0000-7000-8000-00000000f002")
        self.make_proc(
            923,
            cwd="/work",
            ppid=1,
            session="01a19700-0000-7000-8000-00000000f003",
            cgroup="0::/system.slice/docker-ccccccccccccdddddddddddd.scope",
        )
        self.make_proc(924, cwd=lane, ppid=1, session="01a19700-0000-7000-8000-00000000f004")
        self.set_pids(921, 922, 923, 924)
        self.set_panes({920: ("%5", "agents:7.1")})
        self.set_containers({"ccccccccccccdddddddddddd": "grader-77"})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 214748364800; fi')
        plan = self.run_bash("move_image_bytes() { echo 1073741824; }\ncmd_move_plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("host sessions outside a box: 1 (1 with a spec, 0 that need a decision)", plan.stdout)
        self.assertIn("not a pane (headless or unit-run, yours to decide): 1", plan.stdout)
        self.assertIn("1 in a grading sandbox, 1 subagents of another omp", plan.stdout)
        self.assertIn("1.0 GiB per box", plan.stdout)

    def test_the_plan_as_json_carries_every_session_and_the_headroom(self) -> None:
        lane = self.root / "lane"
        lane.mkdir()
        self.make_proc(930, comm="bash", ppid=1, cwd=lane)
        self.make_proc(931, cwd=lane, ppid=930, session="01a19700-0000-7000-8000-000000010001")
        self.set_pids(931)
        self.set_panes({930: ("%5", "agents:8.1")})
        write_stub(self.stubs, "df", 'if [[ "$*" == *target* ]]; then echo target; echo /mnt/nvme; else echo avail; echo 214748364800; fi')
        result = self.run_bash("move_image_bytes() { echo 1073741824; }\ncmd_move_plan --json")
        self.assertEqual(result.returncode, 0, result.stderr)
        import json

        plan = json.loads(result.stdout)
        self.assertEqual(plan["summary"]["movable"], 1)
        self.assertEqual(plan["summary"]["new_disk_total_bytes"], 1073741824)
        self.assertEqual(
            plan["summary"]["headroom_bytes"], 214748364800 - 21474836480 - 1073741824
        )
        self.assertEqual(plan["sessions"][0]["session"], "01a19700-0000-7000-8000-000000010001")
        self.assertEqual(plan["sessions"][0]["spec"], f"--dir {lane}")

    def test_a_moved_pane_resumes_with_no_prompt_and_starts_the_waker(self) -> None:
        # A positional after --resume is a user message to omp, which the transcript store counts
        # as text the person typed; the pane resumes bare and the waker wakes it over Envoy.
        sid = "01a19700-0000-7000-8000-000000020001"
        result = self.run_bash(f"move_pane_command {sid} /t/{sid}.jsonl --dir /lane")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"move --wake {sid}", result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith(
            f"agentbox new --drop-gone-dirs --dir /lane -- omp --resume /t/{sid}.jsonl"), result.stdout)

    def test_the_waker_notifies_once_the_resumed_process_registers(self) -> None:
        sid = "01a19700-0000-7000-8000-000000020002"
        write_stub(
            self.stubs,
            "envoy",
            f'if [[ "$1" == ps ]]; then echo \'[{{"session_id":"{sid}","updated_at":99999999999999}}]\'; '
            f'else {ENVOY_RECORD}; fi; exit 0',
        )
        write_stub(self.stubs, "sleep", "exit 0")
        # The notice goes only when an omp of this session runs on THIS machine: a registration
        # says the session is up somewhere, and R3A's rolled-back copy on its old machine made
        # its move say "the move is done" with nothing hung up (01:39Z, 2026-11-04).
        nowhere = self.run_bash(f"MOVE_WAKE_WAIT=0\nMOVE_WAKE_TOTAL=0\nmove_wake {sid}")
        self.assertEqual(nowhere.returncode, 1, nowhere.stdout)
        self.assertEqual((self.root / "STUB_ENVOY").read_text(encoding="utf-8"), "")
        self.make_proc(999999921, cwd=self.root, session=sid)
        self.set_pids(999999921)
        result = self.run_bash(f"MOVE_WAKE_WAIT=10\nMOVE_WAKE_TOTAL=10\nmove_wake {sid}")
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sent[:6], ["send", "--source", "envoy", "--message-file", "-", sid])
        self.assertIn("not a person", sent[6])

    def test_a_boxs_waker_trades_under_the_session_it_wakes(self) -> None:
        """In a box the waker is the runner's restart wake (agentbox-run.ts), which has no
        OMP_SESSION_ID, and its notice goes `--source envoy`, so neither of its Envoy calls names a
        session. A box's broker trade that names none is refused: envoy-credential exits 1, `envoy
        ps` fails, and the session is never woken (dispatch://INFRA-7414). In a box both calls
        carry AGENT_SECRETS_SESSION, the name the Dispatch CLI trades the machine under for a
        request that acts as no session: the session the waker wakes. On the host, and where the
        variable is already set, nothing changes."""
        sid = "01a19700-0000-7000-8000-000000020005"
        seen = self.root / "STUB_ENVOY_SESSION"
        write_stub(
            self.stubs,
            "envoy",
            'printf "%s %s\\n" "$1" "${AGENT_SECRETS_SESSION-<unset>}" >>"$STUB_ENVOY_SESSION"; '
            f'if [[ "$1" == ps ]]; then echo \'[{{"session_id":"{sid}","updated_at":99999999999999}}]\'; '
            f'else {ENVOY_RECORD}; fi; exit 0',
        )
        write_stub(self.stubs, "sleep", "exit 0")
        # The omp of the session runs here: the census of that is the test above's.
        wake = f"move_wake_landed() {{ return 0; }}\nMOVE_WAKE_WAIT=10\nMOVE_WAKE_TOTAL=10\nmove_wake {sid}"
        box = {"AGENTBOX_BOX": "agentbox-0123456789ab", "STUB_ENVOY_SESSION": str(seen)}
        cases = [
            ("in a box", box, sid),
            ("on the host", {"STUB_ENVOY_SESSION": str(seen)}, "<unset>"),
            ("in a box that names its own", {**box, "AGENT_SECRETS_SESSION": "box-own-name"}, "box-own-name"),
        ]
        for name, env, expected in cases:
            with self.subTest(name):
                seen.write_text("", encoding="utf-8")
                (self.root / "STUB_ENVOY").write_text("", encoding="utf-8")
                result = self.run_bash(wake, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(seen.read_text(encoding="utf-8").splitlines(), [f"ps {expected}", f"send {expected}"])
                # The name is the credential's alone: the notice still speaks for the platform.
                sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8").splitlines()
                self.assertEqual(sent[:6], ["send", "--source", "envoy", "--message-file", "-", sid])

    def test_the_waker_logs_why_it_could_not_read_the_session_list(self) -> None:
        """`envoy ps --json` that fails is not a box slow to come up: agentbox-b329476e6638's
        waker logged only "slow to come up" (20:28:05Z) and "did not register" (22:19:33Z) on
        2026-12-18, while each read was refused for want of a credential. A credential refused
        again and again now ends the wake (the refused-credential test below); for a read that
        failed otherwise, the waker logs the reason the first time and again each time it changes,
        and a read that works logs none. With no temporary file for the reason (TMPDIR missing or
        full), the waker still polls."""
        sid = "01a19700-0000-7000-8000-000000020006"
        plan = self.root / "STUB_PS_PLAN"
        count = self.root / "STUB_PS_COUNT"
        # One line a poll: a reason makes `envoy ps` print it on stderr (printf %b, so \n is a
        # second line) and exit 1; past the plan, `envoy ps` lists the session as registered.
        write_stub(
            self.stubs,
            "envoy",
            'if [[ "$1" == ps ]]; then '
            'n=$(( $(cat "$STUB_PS_COUNT" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$STUB_PS_COUNT"; '
            'step="$(sed -n "${n}p" "$STUB_PS_PLAN")"; '
            'if [[ -n "$step" ]]; then printf "%b\\n" "$step" >&2; exit 1; fi; '
            f'echo \'[{{"session_id":"{sid}","updated_at":99999999999999}}]\'; exit 0; fi; '
            f'{ENVOY_RECORD}; exit 0',
        )
        write_stub(self.stubs, "sleep", "exit 0")
        wake = f"move_wake_landed() {{ return 0; }}\nMOVE_WAKE_WAIT=200\nMOVE_WAKE_TOTAL=200\nmove_wake {sid}"
        env = {"STUB_PS_PLAN": str(plan), "STUB_PS_COUNT": str(count)}
        said = "Envoy's session list could not be read, so this waker cannot see the session register: "
        # A 503 whose body quotes scripts/envoy's line for a credential that could not be minted,
        # as `envoy ps` would report it if curl wrote its own error after the body. The real curl
        # writes it before a short body, the order the real-curl test below covers.
        quoted = ("error: Envoy at http://x failed GET /v1/sessions: envoy: the credential for GET "
                  "http://x/v1/sessions could not be minted: dispatch envoy-credential exited 1, with its "
                  "reason on stderr; nothing was sent\\ncurl: (22) The requested URL returned error: 503")
        cases: list[tuple[str, list[str], list[str], dict[str, str]]] = [
            ("failed, failed again, then failed for another reason", [
                "the listener did not answer: reason A",
                "the listener did not answer: reason A",
                "the listener did not answer: reason B\\nits second line",
            ], [
                "envoy ps --json exited 1: the listener did not answer: reason A",
                "envoy ps --json exited 1: the listener did not answer: reason B its second line",
            ], {}),
            ("read at once", [], [], {}),
            # A listener's error answer that quotes the line is not that line: curl's own error
            # comes with it, here after it (before it with the real curl, in
            # test_a_listener_answer_that_quotes_the_unminted_line_does_not_end_the_wake). Five
            # in a row, as many as the refusals that stop the waker: it logs the answer once and
            # polls on.
            ("a listener answer that quotes the unminted line, five times", [quoted] * 5, [
                "envoy ps --json exited 1: " + quoted.replace("\\n", " "),
            ], {}),
            ("failed, with no temporary file", ["the listener did not answer: reason A"], [
                "envoy ps --json exited 1: no temporary file could be made to keep its stderr",
            ], {"TMPDIR": str(self.root / "no-such-dir")}),
        ]
        for name, steps, logged, extra in cases:
            with self.subTest(name):
                plan.write_text("".join(f"{step}\n" for step in steps), encoding="utf-8")
                count.unlink(missing_ok=True)
                (self.root / "STUB_ENVOY").write_text("", encoding="utf-8")
                result = self.run_bash(wake, {**env, **extra})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                why = [line.split(said, 1)[1] for line in result.stdout.splitlines() if said in line]
                self.assertEqual(why, logged, result.stdout)
                # The session registered on the last poll, and the notice went.
                self.assertEqual(count.read_text(encoding="utf-8").strip(), str(len(steps) + 1))
                sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8").splitlines()
                self.assertEqual(sent[:6], ["send", "--source", "envoy", "--message-file", "-", sid])

    def test_the_waker_never_notifies_the_old_registration(self) -> None:
        # An Envoy row last updated before the waker started is the old process's; a notice to it
        # would be lost, so the waker waits for a newer one and, without it, sends nothing.
        sid = "01a19700-0000-7000-8000-000000020003"
        write_stub(
            self.stubs,
            "envoy",
            f'if [[ "$1" == ps ]]; then echo \'[{{"session_id":"{sid}","updated_at":1}}]\'; '
            f'else {ENVOY_RECORD}; fi; exit 0',
        )
        write_stub(self.stubs, "sleep", "exit 0")
        result = self.run_bash(f"MOVE_WAKE_WAIT=10\nMOVE_WAKE_TOTAL=10\nmove_wake {sid}")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("did not register on Envoy within 10s", result.stdout)
        self.assertEqual((self.root / "STUB_ENVOY").read_text(encoding="utf-8"), "")

    def test_the_waker_keeps_waiting_slowly_once_the_fast_phase_is_over(self) -> None:
        """A box slow to come up is the normal case on a loaded host, not a reason to leave a
        session asleep: after the 17:0xZ resumes on 2026-11-04, 76 of 83 wake logs ended in the
        give-up line (35 at 17:09Z) and each of those sessions sat at its prompt for about an
        hour. The waker polls at once, then waits 5 s and twice as long each time after, up to
        MOVE_WAKE_SLOW, and goes on every MOVE_WAKE_SLOW until MOVE_WAKE_TOTAL; no wait runs past
        MOVE_WAKE_WAIT or MOVE_WAKE_TOTAL. At MOVE_WAKE_WAIT it says once that the box is slow, and
        it names the total when it gives up."""
        sid = "01a19700-0000-7000-8000-000000020004"
        write_stub(
            self.stubs,
            "envoy",
            f'if [[ "$1" == ps ]]; then echo \'[{{"session_id":"{sid}","updated_at":1}}]\'; '
            f'else {ENVOY_RECORD}; fi; exit 0',
        )
        write_stub(self.stubs, "sleep", 'printf "%s\\n" "$1" >>"$STUB_SLEEPS"; exit 0')
        sleeps = self.root / "sleeps"
        result = self.run_bash(
            f"MOVE_WAKE_WAIT=100\nMOVE_WAKE_SLOW=60\nMOVE_WAKE_TOTAL=300\nmove_wake {sid}",
            {"STUB_SLEEPS": str(sleeps)},
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        # Polls at 0, 5, 15, 35 and 75 s, one at MOVE_WAKE_WAIT (100 s), then one every 60 s, and
        # the last wait ends at the total.
        self.assertEqual(sleeps.read_text(encoding="utf-8").split(),
                         ["5", "10", "20", "40", "25", "60", "60", "60", "20"])
        slowed = [line for line in result.stdout.splitlines() if "slow to come up" in line]
        self.assertEqual(len(slowed), 1, result.stdout)
        self.assertIn("still not registered after 100s", slowed[0])
        self.assertIn("Polling every 60s now, up to 300s in all", slowed[0])
        self.assertIn("did not register on Envoy within 300s", result.stdout)
        self.assertEqual((self.root / "STUB_ENVOY").read_text(encoding="utf-8"), "")

    def wake_through_real_envoy(
        self, sid: str, unregistered: int, plan: str, then: str, notice: str = "agentbox: the restart is done",
        quoted: Sequence[str] = (), command: str = "dispatch", reason: str = NOT_MINTED,
    ) -> tuple[subprocess.CompletedProcess[str], Listener, list[str], list[int]]:
        """move_wake SID NOTICE, in a box, with scripts/envoy itself as its `envoy`: its result, the
        listener, the trades and the sleeps. The listener answers its first reads with a 503 whose
        body is each text of `quoted` in turn ({url} in it the listener's), and lists `sid` from read
        `unregistered` + 1 on. The credential command (envoy_cli_stub, the file `command`) logs each
        trade, exits as `plan` says for the first trades (0 mints, 1 could not mint, giving `reason`,
        3 holds none) and as `then` says after them. sleep only records its seconds, and
        move_wake_landed always says the session runs here. Only these four stand in."""
        registered: list[dict[str, object]] = [{"session_id": sid, "updated_at": 99999999999999}]

        def answer(read: int) -> list[dict[str, object]] | str:
            if read <= len(quoted):
                return quoted[read - 1].format(url=listener.url)
            return registered if read > unregistered else []

        listener = Listener(sessions=answer)
        self.addCleanup(listener.close)
        write_stub(self.stubs, "envoy", f'exec "{ENVOY_CLI}" "$@"')
        write_stub(self.stubs, "sleep", 'printf "%s\\n" "$1" >>"$STUB_SLEEPS"; exit 0')
        for name in ("trades", "sleeps"):
            _ = (self.root / name).write_text("", encoding="utf-8")
        env = {
            **envoy_cli_env(self.root, listener.url, command),
            "AGENTBOX_BOX": "agentbox-0123456789ab",
            "STUB_CREDENTIAL_EXIT": then,
            "STUB_CREDENTIAL_LOG": str(self.root / "trades"),
            "STUB_CREDENTIAL_REASON": reason,
            "STUB_CREDENTIAL_PLAN": plan,
            "STUB_SLEEPS": str(self.root / "sleeps"),
        }
        result = self.run_bash(f"move_wake_landed() {{ return 0; }}\nmove_wake {sid} '{notice}'", env)
        trades = (self.root / "trades").read_text(encoding="utf-8").splitlines()
        sleeps = [int(s) for s in (self.root / "sleeps").read_text(encoding="utf-8").split()]
        return result, listener, trades, sleeps

    def test_a_refused_credential_ends_the_wake_after_five_refused_trades_in_a_row(self) -> None:
        """In a box each `envoy ps --json` starts a fresh `dispatch envoy-credential`, which
        trades the machine's identity at the secrets broker once. A box whose trade is refused can
        never read the session list, and each poll was one more refused trade: on 2026-12-21 one
        box's restart waker made 104 of them from 22:57:01Z to 23:08:25Z, one every 6.6 s on average,
        until the box was stopped. The waker stops after MOVE_WAKE_REFUSALS (5) requests in a row
        whose credential could not be minted, reads in the fast phase or the slow one or the wake
        notice's own trade, sends nothing, and says so once. The script's own clock is the sum of
        its sleeps, so MOVE_WAKE_WAIT, MOVE_WAKE_SLOW and MOVE_WAKE_TOTAL keep their defaults, and
        the waker runs until it stops on the refusals."""
        sid = "01a19700-0000-7000-8000-000000020007"
        # Polls at 0, 5, 15, 35, 75 s, every 60 s to 555 s, at MOVE_WAKE_WAIT (600 s) and every
        # 60 s after: the 15th to 19th polls, at 660 to 900 s, are in the slow phase.
        # Each case: the reads that list no session, the credential plan, the trades the waker
        # makes, the reads that reach the listener (a refused one sends nothing), the sleeps, and
        # whether the slow phase began.
        cases = (
            ("refused from the first read on", 10**6, "", ["GET"] * 5, 0, 4, 0),
            ("refused from a read in the slow phase on", 10**6, "0 " * 14, ["GET"] * 19, 14, 18, 1),
            ("refused from the wake notice on", 0, "0", ["GET", "POST", "GET", "GET", "GET", "GET"], 1, 4, 0),
        )
        for name, unregistered, plan, methods, reads, slept, slow in cases:
            with self.subTest(name):
                result, listener, trades, sleeps = self.wake_through_real_envoy(sid, unregistered, plan, "1")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                polled = list(itertools.accumulate([0, *sleeps]))
                self.assertEqual(
                    trades, [f"{method} {sid}" for method in methods],
                    f"{len(trades)} trades over {polled[-1]} s, {sum(t < 600 for t in polled)} of them in the first 600 s",
                )
                # No sleep after the last refusal, and no refused request reached the listener.
                self.assertEqual(len(sleeps), slept, result.stdout)
                self.assertEqual((listener.gets, listener.posts), (["/v1/sessions"] * reads, []))
                stopped = [line for line in result.stdout.splitlines() if "Stopped polling" in line]
                self.assertEqual(len(stopped), 1, result.stdout)
                self.assertIn("5 requests in a row", stopped[0])
                self.assertIn(NOT_MINTED, stopped[0])
                slowed = [line for line in result.stdout.splitlines() if "slow to come up" in line]
                self.assertEqual(len(slowed), slow, result.stdout)

    def test_a_refusal_counts_whatever_the_credential_command_is_called_or_says(self) -> None:
        """The credential command is a setting (ENVOY_CREDENTIAL_COMMAND): scripts/envoy writes its
        file name into its line, and its own reason comes on stderr before `envoy`'s line. Neither
        changes the count: a name with a space, or a reason that itself says "error: Envoy at",
        still stops the waker after five refused trades."""
        sid = "01a19700-0000-7000-8000-000000020012"
        cases = (
            ("a name with a space", "dispatch stub", NOT_MINTED),
            ('a reason that says "error: Envoy at"', "dispatch", "error: Envoy at a prior hop timed out"),
        )
        for name, command, reason in cases:
            with self.subTest(name):
                result, listener, trades, sleeps = self.wake_through_real_envoy(
                    sid, 10**6, "", "1", command=command, reason=reason)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(trades, [f"GET {sid}"] * 5)
                self.assertEqual(len(sleeps), 4)
                self.assertEqual(listener.gets, [])
                stopped = [line for line in result.stdout.splitlines() if "Stopped polling" in line]
                self.assertEqual(len(stopped), 1, result.stdout)
                self.assertIn(reason, stopped[0])

    def test_a_credential_that_mints_again_within_five_trades_still_wakes_the_session(self) -> None:
        """A credential that could not be minted once is not refused for good: the Dispatch CLI
        fails fast, so a broker's 429 or 503 or a dropped connection exits 1 at once, and no answer
        at the command's 20 s deadline, as a refusal does; and a relaunch is when the box's new omp
        and its waker trade together. Up to four such trades in a row, the waker polls on and
        wakes the session. A read whose credential minted starts the count again, whether or not
        it finds the session: so five notices that could not be minted, each after a read that
        minted, are not five in a row, and nor are four refused reads, one that minted and found
        nothing, and four more."""
        sid = "01a19700-0000-7000-8000-000000020009"
        get, post = f"GET {sid}", f"POST {sid}"
        # Each case: the reads that list no session, the credential plan, the trades the waker
        # makes, the reads that reach the listener, and the sleeps.
        cases = (
            ("could not mint once", 0, "1", [get] * 2 + [post], 1, 1),
            ("could not mint four times", 0, "1 1 1 1", [get] * 5 + [post], 1, 4),
            ("the notice could not mint five times, each after a read that minted", 0, "0 1 " * 5,
             [get, post] * 6, 6, 5),
            ("four refused, a read that minted and found nothing, four refused", 1, "1 1 1 1 0 1 1 1 1",
             [get] * 10 + [post], 2, 9),
        )
        for name, unregistered, plan, methods, reads, slept in cases:
            with self.subTest(name):
                result, listener, trades, sleeps = self.wake_through_real_envoy(sid, unregistered, plan, "0")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("wake notice sent", result.stdout)
                self.assertEqual(trades, methods)
                self.assertEqual(len(sleeps), slept)
                self.assertEqual((listener.gets, [path for path, _ in listener.posts]),
                                 (["/v1/sessions"] * reads, ["/v1/messages/send"]))

    def test_a_listener_answer_that_quotes_the_unminted_line_does_not_end_the_wake(self) -> None:
        """Only scripts/envoy's own line for a credential that could not be minted counts, and
        only where curl never ran (MOVE_WAKE_UNMINTED): a listener's error answer that quotes the
        line, "error: Envoy at" and all, comes through curl, and curl's own error comes with it.
        The real curl writes that error before a short answer, and inside a long one, where it
        would stand in the quoted command name. Five such answers in a row, as many as the refusals
        that stop the waker, are five failed reads whose credential minted: the waker polls on and
        wakes the session."""
        sid = "01a19700-0000-7000-8000-000000020010"
        line = ("envoy: the credential for GET {url}/v1/sessions could not be minted: {name} envoy-credential "
                "exited 1, with its reason on stderr; nothing was sent")
        cases = (
            ("the whole line, its \"error: Envoy at\" start too",
             "error: Envoy at {url} failed GET /v1/sessions: " + line.replace("{name}", "dispatch")),
            ("the line, 20,000 characters long", line.replace("{name}", "x" * 20000)),
        )
        for name, quote in cases:
            with self.subTest(name):
                result, listener, trades, sleeps = self.wake_through_real_envoy(sid, 0, "", "0", quoted=[quote] * 5)
                self.assertEqual(result.returncode, 0, [line[:300] for line in result.stdout.splitlines()])
                self.assertIn("wake notice sent", result.stdout)
                self.assertNotIn("Stopped polling", result.stdout)
                self.assertEqual(trades, [f"GET {sid}"] * 6 + [f"POST {sid}"])
                self.assertEqual(len(sleeps), 5)
                self.assertEqual((listener.gets, [path for path, _ in listener.posts]),
                                 (["/v1/sessions"] * 6, ["/v1/messages/send"]))

    def test_what_a_sent_wake_notice_writes_on_stderr_reaches_the_log(self) -> None:
        """The waker reads the notice's stderr to see a credential that could not be minted, and
        what the notice wrote there still reaches the waker's log when the notice was sent: here
        that it went with no credential, as this machine holds none (the credential command's
        exit 3)."""
        sid = "01a19700-0000-7000-8000-000000020011"
        result, listener, trades, _ = self.wake_through_real_envoy(sid, 0, "0 3", "0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("wake notice sent", result.stdout)
        self.assertEqual(trades, [f"GET {sid}", f"POST {sid}"])
        self.assertEqual([path for path, _ in listener.posts], ["/v1/messages/send"])
        self.assertIn("/v1/messages/send carries no credential", result.stderr)
        self.assertIn(NO_CREDENTIAL, result.stderr)

    def test_a_minted_credential_still_wakes_the_session_once_it_registers(self) -> None:
        """The control for the tests above, through the same real scripts/envoy: with each trade
        minted, the waker reads the list until the resumed session registers, then sends the
        notice, each call trading under the session it wakes."""
        sid = "01a19700-0000-7000-8000-000000020008"
        notice = "agentbox: the restart is done"
        result, listener, trades, sleeps = self.wake_through_real_envoy(sid, 2, "", "0", notice)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("wake notice sent", result.stdout)
        self.assertEqual(listener.gets, ["/v1/sessions"] * 3)
        self.assertEqual([path for path, _ in listener.posts], ["/v1/messages/send"])
        payload = listener.posts[0][1]
        self.assertEqual((payload["target_session"], payload["source"]), (sid, "envoy"))
        self.assertEqual(payload["message"].rstrip("\n"), notice)
        self.assertEqual(trades, [f"GET {sid}"] * 3 + [f"POST {sid}"])
        self.assertEqual(len(sleeps), 2)


    # ── move --to another machine (dispatch://INFRA-993) ────────────────────────────────────
    TO = "01a19700-0000-7000-8000-0000000e0001"
    TO2 = "01a19700-0000-7000-8000-0000000e0002"

    def target(self, resume: bool = True) -> None:
        """The other machine of `move --to`, reached through `ssh` as every move reaches one. The
        stub runs the remote command HERE, with the target's own tools first on PATH and the
        target's own /proc: a tmux that records each call and, on new-window/new-session, starts a
        fixture omp whose command line is that window's `--resume <path>` (unless `resume` is off:
        the omp that cannot load the session, which exits at once), and ends it on kill-window.
        rsync, setsid and this machine's tmux record their arguments; nothing reaches a real host."""
        self.remote = self.root / "remote"  # pyright: ignore[reportUninitializedInstanceVariable] # target() owns this optional fixture.
        (self.remote / "proc").mkdir(parents=True)
        (self.remote / "PGREP").write_text("", encoding="utf-8")
        (self.remote / "TMUX").write_text("", encoding="utf-8")
        if not resume:
            (self.remote / "FAIL").write_text("", encoding="utf-8")
        write_stub(self.remote / "bin", "tmux", "\n".join([
            'printf "%s\\n" "$*" >>"$STUB_REMOTE/TMUX"',
            'case "$1" in',
            "  has-session) exit 1 ;;",
            "  new-window|new-session)",
            '    if [[ ! -e "$STUB_REMOTE/FAIL" ]]; then',
            # The launcher line reaches the target as a FILE (tmux takes a pane's command as
            # arguments, and a long spec made it "command too long"), so the stub reads it.
            '      line="$*"; f="${line##* }"; [ -r "$f" ] && line="$(cat "$f")"',
            '      r="$(printf "%s" "$line" | grep -o -- "--resume [^ ;]*" | tail -1)"',
            '      pid=$((4000000001 + $(wc -l <"$STUB_REMOTE/PGREP")))',
            '      mkdir -p "$AGENTBOX_PROC/$pid/fd"',
            '      printf "omp\\0--resume\\0%s\\0" "${r#--resume }" >"$AGENTBOX_PROC/$pid/cmdline"',
            '      echo "$pid (omp) S 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 4242" >"$AGENTBOX_PROC/$pid/stat"',
            '      echo "$pid" >>"$STUB_REMOTE/PGREP"',
            "    fi",
            '    echo "@7" ;;',
            '  kill-window) rm -rf "$AGENTBOX_PROC"/4*; : >"$STUB_REMOTE/PGREP" ;;',
            "esac",
            "exit 0",
        ]))
        write_stub(self.stubs, "ssh", "\n".join([
            'while [[ "$1" == -* ]]; do case "$1" in -o|-p|-F|-i|-l) shift 2 ;; *) shift ;; esac; done',
            'host="$1"; shift',
            'printf "%s\\t%s\\n" "$host" "$*" >>"$STUB_REMOTE/SSH"',
            '[[ -e "$STUB_REMOTE/DOWN" ]] && exit 255',
            # A rollback's cancel of the pending box start, refused on its own.
            '[[ -e "$STUB_REMOTE/CANCEL_FAIL" && "$*" == *"/starting/"* ]] && exit 255',
            # git push runs `git-receive-pack '<dir>'` over ssh: run it as it is.
            '[[ "$*" == "bash -lc "* ]] || { export PATH="$STUB_REMOTE/bin:$PATH"; exec bash -c "$*"; }',
            'cmd="$*"; cmd="${cmd#bash -lc }"',
            # A path listed in MISSING is not on the target (the check of the working directory,
            # and of the target's own clone, by its common dir).
            'eval "script=$cmd"',
            'if [[ "$script" == "test -d "* || "$script" == *"; move_to_there_whole "* ]] && grep -qxF -- "${script##* }" "$STUB_REMOTE/MISSING" 2>/dev/null; then exit 1; fi',
            'export PATH="$STUB_REMOTE/bin:$PATH" STUB_PGREP="$STUB_REMOTE/PGREP" AGENTBOX_PROC="$STUB_REMOTE/proc"',
            'eval "exec bash -c $cmd"',
        ]))
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; exit "${STUB_RSYNC_RC:-0}"')
        write_stub(self.stubs, "setsid", 'printf "%s\\n" "$*" >>"$STUB_SETSID"; exit 0')
        self.local_tmux = self.root / "TMUX_ARGS"  # pyright: ignore[reportUninitializedInstanceVariable] # target() owns this optional fixture.
        write_stub(self.stubs, "tmux", "\n".join([
            'case " $* " in',
            '  *" list-panes "*) cat "$STUB_TMUX" 2>/dev/null; exit 0 ;;',
            "esac",
            f'printf "%s\\n" "$*" >>"{self.local_tmux}"',
            'case " $* " in *" display-message "*) printf "42507\\n" ;; esac',
            "exit 0",
        ]))
        self.cutover = self.root / "cutover"  # pyright: ignore[reportUninitializedInstanceVariable] # target() owns this optional fixture.
        self.cutover.mkdir()
        (self.cutover / "target-ready").write_text("2026-11-02T12:00:00Z\n", encoding="utf-8")
        self.env.update({
            "STUB_REMOTE": str(self.remote),
            "STUB_RSYNC": str(self.root / "RSYNC"),
            "STUB_SETSID": str(self.root / "SETSID"),
            "AGENTBOX_HOST": "oldbox",
            "AGENTBOX_MOVE_CUTOVER": str(self.cutover),
            "AGENTBOX_MOVE_TARGET_AGENTBOX": "/target/agentbox",
            # No test waits for the target's health check unless it asks to.
            "AGENTBOX_MOVE_READY_WAIT": "0",
            # Nor holds before the hang-up for `agentbox move --go`, unless it asks to.
            "AGENTBOX_MOVE_HOLD_WAIT": "0",
            "AGENTBOX_MOVE_SETTLE": "0",
            "AGENTBOX_MOVE_POLL": "0",
            "AGENTBOX_MOVE_START_WAIT": "0",
            "AGENTBOX_MOVE_HANGUP_WAIT": "0",
            "AGENTBOX_MOVE_RETRY_WAIT": "0",
            "AGENTBOX_RESPAWN_TRIES": "1",
            "AGENTBOX_RESPAWN_WAIT": "0",
            "XDG_CACHE_HOME": str(self.root / "cache"),
        })

    def moving_session(self, sid: str = TO, pid: int = 999999901, pane: str = "%81") -> Path:
        """A host session ready to move, as the lanes have them: its omp (a pid above any pid_max, so
        the relauncher's hang-up reaches no real process) under a pane shell, working in a worktree
        of a checkout under $SRC with an uncommitted change, a child writing in a lane directory
        outside $SRC, OMP_PROFILE set, and METARQ's nested transcript, whose own directory holds a
        subagent's transcript and one archived behind a symlink to another disk. Returns the path."""
        repo = self.src / "repo" if (self.src / "repo").exists() else self.checkout("repo")
        self.worktree = repo / ".worktrees" / "wt"  # pyright: ignore[reportUninitializedInstanceVariable] # moving_session() owns this optional fixture.
        if not self.worktree.exists():
            self.git("worktree", "add", "-q", "-b", "wt", str(self.worktree), cwd=repo)
            (self.worktree / "file").write_text("uncommitted\n", encoding="utf-8")
        self.lane = self.root / "lane"  # pyright: ignore[reportUninitializedInstanceVariable] # moving_session() owns this optional fixture.
        self.lane.mkdir(exist_ok=True)
        transcript = self.home / ".omp/agent/sessions/-lane" \
            / "2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / f"2026-11-02T10-00-00-000Z_{sid}.jsonl"
        own = transcript.with_suffix("")
        own.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        (own / "Sub.jsonl").write_text("{}\n", encoding="utf-8")
        self.durable = self.root / "durable" / f"old-{sid}.jsonl"  # pyright: ignore[reportUninitializedInstanceVariable] # moving_session() owns this optional fixture.
        self.durable.parent.mkdir(exist_ok=True)
        self.durable.write_text("{}\n", encoding="utf-8")
        os.symlink(self.durable, own / "Old.jsonl")
        self.make_proc(pid - 1, comm="bash", ppid=1, cwd=self.worktree)
        self.make_proc(pid, ppid=pid - 1, cwd=self.worktree, writes=(transcript,), environ={"OMP_PROFILE": "pbc"})
        self.make_proc(pid + 5, comm="bash", ppid=pid, cwd=self.lane, writes=(self.lane / "out.log",))
        # A child working in a second checkout under $SRC: a tree every box here has, and the
        # other machine has not.
        self.other = self.src / "other" if (self.src / "other").exists() else self.checkout("other")  # pyright: ignore[reportUninitializedInstanceVariable] # moving_session() owns this optional fixture.
        self.make_proc(pid + 6, comm="bash", ppid=pid, cwd=self.other)
        return transcript

    def move_to(self, args: str = "--to devbox", own: int = 999999901, accept: bool = True) -> subprocess.CompletedProcess[str]:
        """`move --to` as the session runs it. The fixture's sessions have live children (the
        tree they work in comes from them), which a move ends: these tests accept that, and
        test_a_move_lists_and_refuses_what_dies_with_the_hang_up tests the refusal."""
        if accept:
            args += " --accept-orphans"
        # Through cmd_move, as `agentbox move --to` runs: its EXIT trap (move_exit) is what removes
        # the run's progress file, which cmd_move_to alone left in TMPDIR.
        result = self.run_bash(f"move_own_omp() {{ echo {own}; }}\ncmd_move {args}")
        # The hand-off is a background `setsid` (a stub here): wait for it, so it writes nothing
        # into the fixture after the test.
        if "handed to a detached relauncher" in result.stdout:
            for _ in range(100):
                if (self.root / "SETSID").exists():
                    break
                time.sleep(0.05)
        return result

    def jobs(self) -> list[Path]:
        return sorted((self.root / "cache/omp/agentbox/move-to").glob("*.json"))

    def move_log(self) -> list[list[str]]:
        log = self.cutover / "move-log.tsv"
        return [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def test_move_refuses_if_session_switches_to_sql_after_the_hold(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        env_file = self.proc / "999999901/environ"
        run = self.run_bash(
            f'move_to_hold() {{ printf "OMP_SESSION_STORAGE=sql\\0" >{shlex.quote(str(env_file))}; }}\n'
            f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("theorem-session launch --move", run.stdout + run.stderr)
        self.assertNotIn("hung up after", run.stdout)

    def hangs_up_nothing_without_a_named_pid(self, psql: str | None, live_stub: str | None = None,
                                             says: str | None = None) -> None:
        """The relauncher signals the session's omp. It kept the job's recorded pid whenever the
        census named no pid, if that pid's process was an omp, so a pid nobody had tied to the
        session reached the hang-up. Here the omp writes no transcript the census can see, and
        PSQL, when given, is the session database's answer. LIVE_STUB, when given, replaces
        scripts/omp-session-live itself; SAYS is the refusal the move must print."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        for name in ("fd", "fdinfo"):
            for entry in (self.proc / "999999901" / name).iterdir():
                entry.unlink()
        env: dict[str, str] = {}
        if psql is not None:
            dsn = self.root / "dsn"
            _ = dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n", encoding="utf-8")
            write_stub(self.stubs, "psql", psql)
            env["OMP_SESSION_SQL_DSN_FILE"] = str(dsn)
        if live_stub is not None:
            fake = self.root / "dotfiles"
            (fake / "scripts").mkdir(parents=True)
            for entry in DOTFILES.iterdir():
                if entry.name != "scripts":
                    (fake / entry.name).symlink_to(entry)
            for entry in (DOTFILES / "scripts").iterdir():
                if entry.name != "omp-session-live":
                    (fake / "scripts" / entry.name).symlink_to(entry)
            write_stub(fake / "scripts", "omp-session-live", live_stub)
            env["DOTFILES_DIR"] = str(fake)
        run = self.run_bash(f'move_to_hold() {{ :; }}\nmove_to_run "{job}"', env)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn(says or f"omp-session-live names no omp here by its pid that runs {self.TO} (the job named pid"
                      " 999999901); nothing was hung up", run.stdout)
        self.assertNotIn("hung up after", run.stdout)

    def test_a_move_hangs_up_no_omp_the_census_does_not_see(self) -> None:
        self.hangs_up_nothing_without_a_named_pid(None)

    def test_a_move_hangs_up_no_omp_for_a_lease_it_cannot_tie_to_a_process(self) -> None:
        self.hangs_up_nothing_without_a_named_pid(
            'q="$(cat)"\n[[ "$q" == *omp_session_leases* ]] || exit 0\n'
            + f'printf "L\\t%s\\tagent-session-x\\t1\\t1798100000000\\t1798100000000\\nE\\n" "{self.TO}"')

    def test_a_move_hangs_up_no_omp_on_a_census_that_gave_no_answer(self) -> None:
        self.hangs_up_nothing_without_a_named_pid(
            'cat >/dev/null\necho "psql: error: connection refused" >&2\nexit 2',
            says=f"omp-session-live could not tell whether {self.TO} runs here (exit 3); nothing was hung up")

    def test_a_move_hangs_up_no_pid_from_an_answer_that_ended_unknown(self) -> None:
        # omp-session-live can print an omp's pid and still end in 3 when a later read fails (a
        # second report's box could not be inspected); the move took that first pid and hung it up.
        self.hangs_up_nothing_without_a_named_pid(
            None, live_stub='printf "999999901\\tthe session file of a box names it\\n"\nexit 3',
            says=f"omp-session-live could not tell whether {self.TO} runs here (exit 3); nothing was hung up")

    def test_a_session_moves_to_another_machine_and_resumes_there_by_its_transcript_path(self) -> None:
        transcript = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        moved = self.move_to()
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("handed to a detached relauncher", moved.stdout)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        [member] = doc["members"]
        self.assertEqual((doc["to"], doc["from"], member["sid"], member["resume"]), ("devbox", "oldbox", self.TO, str(transcript)))
        self.assertEqual(member["spec"], ["-e", "OMP_PROFILE=pbc", "--dir", str(self.worktree), "--dir", str(self.lane)])
        # The transcript tree whole - the file, its own directory with the subagent, the archived
        # file behind the symlink - the worktree under $SRC with its uncommitted change, and the lane.
        for path in (transcript, transcript.with_suffix(""), self.durable, self.worktree, self.other):
            self.assertIn(str(path), doc["mirror"])
        # Git storage merges, and so does the lane, a directory in no git tree; the mirror of a
        # checkout leaves its own .git to the merge.
        self.assertEqual(doc["merge"], [str(self.lane), str(self.src / "other/.git"), str(self.src / "repo/.git")])
        self.assertEqual(doc["exclude"], [str(self.src / "other/.git")])
        # The relauncher, once the old omp has left this machine's process list.
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        lines = (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
        # Read by what each rsync IS, not by its position: the first pass walks (a mirror of this
        # session's own paths with --delete, a mirror of the shared ones without it, a merge), a
        # modes-only run follows each (--existing, no data, no --chmod), and every pass after the
        # first is a delta of the one before (--files-from), never a fresh walk.
        walks = [l for l in lines if "--existing" not in l and "--files-from" not in l]
        modes = [l for l in lines if "--existing" in l]
        deltas = [l for l in lines if "--files-from" in l]
        self.assertEqual(len(walks) + len(modes) + len(deltas), len(lines), lines)
        self.assertTrue(modes, lines)
        for line in modes:
            self.assertNotIn("--chmod", line)
        [mirror] = [l for l in walks if " --delete " in f" {l} "]
        [merge] = [l for l in walks if "--update" in l]
        shared = [l for l in walks if l not in (mirror, merge)]
        for line in shared:
            self.assertNotIn("--delete", line, "a shared tree is mirrored without --delete")
        # The backup dir is ABSOLUTE: with --relative and the destination `/`, a relative one is
        # resolved against `/`, and every mirror failed with rsync code 11 (dotfiles 5d7988d6).
        self.assertIn(f"--delete --backup --backup-dir={self.cutover}/replaced/", mirror)
        self.assertIn("--exclude=agentbox-moved", mirror)
        self.assertTrue(mirror.endswith(" sami@devbox:/"), mirror)
        self.assertIn(f" {transcript} ", mirror)
        # The target has a clone of both repositories (the stub's target is this machine), so
        # their storage is not copied: the trees go through git and their .git stays out of the
        # mirror.
        self.assertIn(f"--exclude={self.src / 'other/.git'}/ ", mirror)
        self.assertIn(f"--exclude={self.worktree}/.git ", mirror)
        self.assertIn("--update --stats --chmod=Du+w --exclude=agentbox-moved", merge)
        self.assertTrue(merge.endswith(f"{self.lane} sami@devbox:/"), merge)
        self.assertIn("through git:", run.stdout)
        for marker in (transcript.with_suffix("") / "agentbox-moved", self.home / ".omp/agentbox-moved" / self.TO):
            body = marker.read_text(encoding="utf-8")
            self.assertIn("from=oldbox\nto=devbox\n", body)
            self.assertIn(f"transcript={transcript}\n", body)
        [started] = [c for c in (self.remote / "TMUX").read_text(encoding="utf-8").splitlines() if c.startswith("new-")]
        # tmux is given a FILE, never the launcher line itself (a long spec was "command too
        # long" and no window opened, 2026-11-03); the line is in that file.
        self.assertRegex(started, r" bash -i \S+/start/\S+\.sh$")
        launcher = Path(started.rsplit(" ", 1)[1]).read_text(encoding="utf-8")
        self.assertIn("new-session -d -P -F #{window_id} -s moved -n 01a19700", started)
        # A --dir the target lacks is left out at launch there, as on a resume here.
        self.assertIn("/target/agentbox new --drop-gone-dirs -e AGENTBOX_MOVED_FROM_WINDOW=", launcher)
        self.assertIn(f"-e OMP_PROFILE=pbc --dir {self.worktree} --dir {self.lane} -- omp --resume {transcript}", launcher)
        [line] = self.move_log()
        # The last column is the window the session came from on this machine (<tmux session>:<name>),
        # which the target keeps as the window's @stream option.
        self.assertEqual(line[1:], [self.TO, "g-01a19700", "oldbox", "devbox", "moved", str(transcript), "42507"])
        respawn = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertEqual(len(respawn), 1, respawn)
        self.assertIn("-t %81", respawn[0])
        self.assertIn(f"session {self.TO} moved to devbox", self.pane_command(respawn[0]))

    def flagged_move_to(self, resume: bool) -> tuple[Path, Path]:
        """A `move --to` job for a session whose omp runs as `omp --config '/x/omp a.yml' --resume
        <transcript>`, against a target whose omp resumes (or, `resume` off, exits at once)."""
        transcript = self.moving_session()
        argv = ["omp", "--config", "/x/omp a.yml", "--resume", str(transcript)]
        (self.proc / "999999901" / "cmdline").write_bytes(b"".join(w.encode() + b"\0" for w in argv))
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=resume)
        moved = self.move_to()
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        [member] = json.loads(job.read_text(encoding="utf-8"))["members"]
        self.assertEqual(member["flags"], ["--config", "/x/omp a.yml"])
        self.set_pids()
        return transcript, job

    def test_a_move_to_another_machine_keeps_the_omp_s_launch_flags(self) -> None:
        transcript, job = self.flagged_move_to(resume=True)
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        [started] = [c for c in (self.remote / "TMUX").read_text(encoding="utf-8").splitlines() if c.startswith("new-")]
        launcher = Path(started.rsplit(" ", 1)[1]).read_text(encoding="utf-8")
        self.assertIn(f"-- omp --config /x/omp\\ a.yml --resume {transcript}", launcher)

    def test_a_rolled_back_move_resumes_here_with_the_omp_s_launch_flags(self) -> None:
        transcript, job = self.flagged_move_to(resume=False)
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("rolled back:", run.stdout)
        respawn = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertEqual(len(respawn), 1, respawn)
        self.assertIn(f"-- omp --config /x/omp\\ a.yml --resume {transcript}", self.pane_command(respawn[0]))

    def test_a_re_box_keeps_the_launch_flags_of_the_box_s_omp(self) -> None:
        nested = self.home / ".omp/agent/sessions/-lane/2026-10-14T17-14-49-559Z_01a13b68-d957-74b8-ad2b-b642fd17bfd9" \
            / "2026-10-25T02-17-36-102Z_01a19700-0000-7000-8000-000000000d09.jsonl"
        self.make_proc(999999901, cmdline=f"omp --config /x/a.yml --resume {nested}")
        result = self.run_bash('move_own_omp() { echo 999999901; }\ncmd_move_self --dry-run', {
            "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": f"{self.home}/lane",
            "OMP_SESSION_ID": "01a19700-0000-7000-8000-000000000d09", "PI_SESSION_FILE": str(nested),
            "TMUX_PANE": "%7",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--dir {self.home}/lane -- omp --config /x/a.yml --resume {nested}\n", result.stdout)

    def clone_fixture(self) -> tuple[Path, Path, Path]:
        """A checkout with an origin, and a `target` whose paths are the same ones under another
        root: move_remote is replaced in the test shell by one that maps the first root onto the
        second and runs the script here, since the stub's target machine is this one."""
        origin = self.root / "origin.git"
        # HEAD names main, the branch pushed below: with git's own default (master, where no
        # init.defaultBranch says main) a clone warns that HEAD refers to a nonexistent ref.
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        repo = self.checkout("cloneme")
        self.git("remote", "add", "origin", "https://github.com/x/cloneme", cwd=repo)
        self.git("push", "-q", str(origin), "HEAD:refs/heads/main", cwd=repo)
        far = self.root / "target-root"
        far.mkdir()
        write_stub(self.stubs, "git", "\n".join([
            f'if [ "$1 $2" = "clone --quiet" ]; then exec /usr/bin/git clone --quiet "{origin}" "$4"; fi',
            'exec /usr/bin/git "$@"',
        ]))
        return origin, repo, far

    def clone_run(self, repo: Path, far: Path) -> subprocess.CompletedProcess[str]:
        """move_to_clone_missing for one mirrored tree, against the mapped target."""
        return self.run_bash(
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\n'
            f'MOVE_TO_MIRROR=("{repo}")\nmove_to_clone_missing devbox',
            {"STUB_SRC": str(self.src), "STUB_FAR": str(far)})

    def native_clone_fixture(self) -> tuple[Path, Path]:
        """Real git and rsync, with only the transport mapped into a second filesystem root."""
        self.target()
        _origin, repo, far = self.clone_fixture()
        self.env.update({"STUB_SRC": str(self.src), "STUB_FAR": str(far) + str(self.src),
                         "STUB_TARGET_ROOT": str(far), "AGENTBOX_MOVE_RSYNC_TICK": "0"})
        write_stub(self.stubs, "ssh", "\n".join([
            'while [[ "$1" == -* ]]; do case "$1" in -o|-p|-F|-i|-l) shift 2 ;; *) shift ;; esac; done',
            'shift',
            'script="${*//$STUB_SRC/$STUB_FAR}"',
            'export PATH="$STUB_REMOTE/bin:$PATH"',
            'exec bash -c "$script"',
        ]))
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; exec /usr/bin/rsync "$@"')
        write_stub(self.remote / "bin", "rsync", "\n".join([
            'args=("$@")',
            'args[$(( ${#args[@]} - 1 ))]="$STUB_TARGET_ROOT/"',
            'exec /usr/bin/rsync "${args[@]}"',
        ]))
        return repo, Path(str(far) + str(repo))

    def native_clone_run(self, repo: Path, after: str = "", planned: str = "true") -> subprocess.CompletedProcess[str]:
        return self.run_bash("".join([
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\n',
            'say() { echo "$*"; }\n',
            f'move_to_copy_lists < <(printf "mirror\\t%s\\n" "{repo}")\n',
            f'move_to_clone_missing devbox && move_to_git_native_plan devbox && {{ {planned}; }} && ',
            'move_to_git_native_push devbox preflight && move_to_copy devbox first && ',
            'move_to_git_native_finish devbox preflight || { echo "MOVE FAILED: $MOVE_TO_WHY"; exit 1; }\n',
            after]))

    def jj(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [self.env["STUB_JJ_BINARY"], *args], cwd=repo, env=self.env,
            capture_output=True, text=True, timeout=self.TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def colocated_clone_fixture(self) -> tuple[Path, Path, str, str]:
        repo, there = self.native_clone_fixture()
        commit, operation = self.colocate(repo)
        return repo, there, commit, operation

    def colocate(self, repo: Path) -> tuple[str, str]:
        """Make repo a colocated jj checkout with a commit that only its operation log names, and
        return that commit and the operation that shows it."""
        # mise's own jj where mise has one. An image can install it without mise: then the jj on PATH.
        try:
            found = subprocess.run(["mise", "which", "jj"], capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            found = shutil.which("jj")
        self.assertTrue(found, "no jj through mise or on PATH")
        jj_binary = Path(str(found))
        cfg = self.root / "jj.toml"
        _ = cfg.write_text('[user]\nname = "T"\nemail = "t@example.com"\n[signing]\nbehavior = "drop"\n', encoding="utf-8")
        self.env.update({"JJ_CONFIG": str(cfg), "STUB_JJ_BINARY": str(jj_binary),
                         "PATH": self.env["PATH"] + ":" + str(jj_binary.parent)})
        _ = self.jj(repo, "git", "init", "--colocate")
        _ = (repo / "history-only").write_text("not on a git branch\n", encoding="utf-8")
        _ = self.jj(repo, "commit", "-m", "local jj history")
        commit = self.jj(repo, "--ignore-working-copy", "log", "-r", "@-", "--no-graph",
                         "-T", "commit_id").stdout.strip()
        operation = self.jj(repo, "--ignore-working-copy", "op", "log", "--limit", "1",
                            "--no-graph", "-T", "id").stdout.strip()
        _ = self.jj(repo, "new", "main")
        _ = self.jj(repo, "abandon", commit)
        refs = subprocess.run(["/usr/bin/git", "-C", str(repo), "branch", "--contains", commit],
                              capture_output=True, text=True, check=True)
        self.assertEqual(refs.stdout, "", "the fixture commit must not be on a git branch")
        return commit, operation

    def drop_object(self, repo: Path, revision: str) -> None:
        name = subprocess.run(["/usr/bin/git", "-C", str(repo), "rev-parse", "--verify", revision],
                              capture_output=True, text=True, check=True).stdout.strip()
        (repo / ".git/objects" / name[:2] / name[2:]).unlink()

    def test_a_fresh_git_move_preserves_tracked_edits_and_deletions(self) -> None:
        repo, there = self.native_clone_fixture()
        _ = (repo / "file").write_text("y\n", encoding="utf-8")
        old = time.time() - 7200
        os.utime(repo / "file", (old, old))
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual((there / "file").read_text(encoding="utf-8"), "y\n")
        (repo / "file").unlink()
        # A second fresh clone also starts with the committed file.
        shutil.rmtree(there)
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertFalse((there / "file").exists(), "the clone resurrected a source deletion")

    def test_a_fresh_git_move_preserves_untracked_files(self) -> None:
        repo, there = self.native_clone_fixture()
        _ = (repo / "new-file").write_text("untracked work\n", encoding="utf-8")
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual((there / "new-file").read_text(encoding="utf-8"), "untracked work\n")

    def test_a_fresh_git_move_preserves_colocated_jj_history(self) -> None:
        repo, there, commit, operation = self.colocated_clone_fixture()
        operations = self.jj(repo, "--ignore-working-copy", "op", "log", "--no-graph",
                             "-T", 'id ++ "\\n"').stdout.splitlines()
        objects = subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "cat-file", "--batch-all-objects",
             "--batch-check=%(objectname)"], capture_output=True, text=True, check=True).stdout.splitlines()
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.git("gc", "--prune=now", cwd=there)
        copied_objects = subprocess.run(
            ["/usr/bin/git", "-C", str(there), "cat-file", "--batch-all-objects",
             "--batch-check=%(objectname)"], capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertTrue(set(objects).issubset(copied_objects))
        _ = self.jj(there, "log")
        _ = self.jj(there, "op", "log")
        history = self.jj(there, "--at-op", operation, "log", "-r", "all()", "--no-graph",
                          "-T", 'commit_id ++ "\\n"').stdout.splitlines()
        self.assertIn(commit, history)
        copied_operations = self.jj(there, "--ignore-working-copy", "op", "log", "--no-graph",
                                    "-T", 'id ++ "\\n"').stdout.splitlines()
        self.assertTrue(set(operations).issubset(copied_operations))

    def test_a_fresh_git_move_refuses_missing_jj_history_and_keeps_source(self) -> None:
        repo, _there, commit, _operation = self.colocated_clone_fixture()
        (repo / ".git" / "objects" / commit[:2] / commit[2:]).unlink()
        before = {str(p.relative_to(repo)): p.read_bytes()
                  for p in repo.rglob("*") if p.is_file()}
        moved = self.native_clone_run(repo)
        self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("Jujutsu", moved.stdout + moved.stderr)
        after = {str(p.relative_to(repo)): p.read_bytes()
                 for p in repo.rglob("*") if p.is_file()}
        self.assertEqual(after, before, "a refused move changed its source")
        self.assertTrue(repo.is_dir())
        self.assertNotIn("moved successfully", moved.stdout)
        retried = self.native_clone_run(repo)
        self.assertNotEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertIn("Jujutsu", retried.stdout + retried.stderr)
        self.assertEqual(
            {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file()},
            before, "a retried move changed its source")

    def shared_clone(self, there: Path) -> None:
        """The target's own clone of the fixture's repository, which other sessions work in."""
        there.parent.mkdir(parents=True, exist_ok=True)
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(self.root / "origin.git"), str(there)], check=True)

    def git_out(self, repo: Path, *args: str) -> str:
        return subprocess.run(["/usr/bin/git", "-C", str(repo), *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def break_jj_history(self, repo: Path, commit: str, how: str) -> None:
        """Lose part of the history that only repo's operation log reaches."""
        if how == "operation":
            operations = self.jj(repo, "--ignore-working-copy", "op", "log", "--no-graph",
                                 "-T", 'id ++ "\\n"').stdout.splitlines()
            (repo / ".jj/repo/op_store/operations" / operations[2]).unlink()
            return
        if how == "commit and its refs":
            for ref in self.git_out(repo, "for-each-ref", "--contains", commit, "--format=%(refname)").splitlines():
                self.git("update-ref", "-d", ref, cwd=repo)
        self.drop_object(repo, commit + (":history-only" if how == "file content" else ""))

    def test_a_git_move_that_cannot_carry_the_jj_history_stops_before_the_copy(self) -> None:
        # The commit is the tip of a jj keep ref; the file's content only its tree names. With its
        # refs gone too, or an older operation, only the operation log leads to what is missing.
        cases = [(how, shared) for how in ("commit", "file content", "commit and its refs", "operation")
                 for shared in (False, True)]
        for i, (how, shared) in enumerate(cases):
            with self.subTest(missing=how, shared=shared):
                if i:
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                repo, there, commit, _operation = self.colocated_clone_fixture()
                if shared:
                    self.shared_clone(there)
                _ = (repo / "new-file").write_text("untracked work\n", encoding="utf-8")
                self.break_jj_history(repo, commit, how)
                moved = self.native_clone_run(repo)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("MOVE FAILED: Jujutsu history", moved.stdout)
                self.assertTrue((there / ".git").is_dir(), "the refusal came before the clone, not from its objects")
                self.assertFalse((self.root / "RSYNC").exists(), "files were copied before the history was checked")
                self.assertFalse((there / "new-file").exists())
                self.assertFalse((there / ".jj").exists())
                self.assertEqual([p.name for p in (there / ".git").glob("agentbox*") if p.is_dir()], [],
                                 "the check left its scratch directory")

    def test_a_jj_object_lost_while_the_first_copy_ran_refuses_the_move(self) -> None:
        """The source session works on during the first copy, so the history is checked after it too."""
        for i, shared in enumerate((False, True)):
            with self.subTest(shared=shared):
                if i:
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                repo, there, _commit, _operation = self.colocated_clone_fixture()
                if shared:
                    self.shared_clone(there)
                late = self.root / "late"
                write_stub(self.stubs, "rsync", "\n".join([
                    'printf "%s\\n" "$*" >>"$STUB_RSYNC"',
                    f'if [ ! -e "{late}" ]; then',
                    '    set -e',
                    f'    cd "{repo}"; echo late >late-only',
                    '    "$STUB_JJ_BINARY" commit --quiet -m late',
                    '    c="$("$STUB_JJ_BINARY" --ignore-working-copy log -r @- --no-graph -T commit_id)"',
                    '    "$STUB_JJ_BINARY" new --quiet main; "$STUB_JJ_BINARY" abandon --quiet "$c"',
                    '    blob="$(/usr/bin/git rev-parse "$c:late-only")"; rm ".git/objects/${blob:0:2}/${blob:2}"',
                    f'    printf "%s\\n" "$blob" >"{late}"; cd /; set +e',
                    'fi',
                    'exec /usr/bin/rsync "$@"',
                ]))
                moved = self.native_clone_run(repo)
                self.assertTrue(late.is_file(), moved.stdout + moved.stderr)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("MOVE FAILED: Jujutsu history", moved.stdout)

    def test_a_move_carries_the_jj_objects_its_partial_clone_left_on_the_origin(self) -> None:
        """The source checkouts are blob:none clones, and a jj keep ref can name a commit that no
        branch of the origin has any more. The source has that commit's files only on demand."""
        repo, there, _commit, _operation = self.colocated_clone_fixture()
        origin = self.root / "origin.git"
        side = self.root / "side"
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(origin), str(side)], check=True)
        self.git("checkout", "-q", "-b", "side", cwd=side)
        _ = (side / "side-only").write_text("on the origin only\n", encoding="utf-8")
        self.git("add", "side-only", cwd=side)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "side", cwd=side)
        self.git("push", "-q", "origin", "side", cwd=side)
        blob = self.git_out(side, "rev-parse", "side:side-only")
        self.git("config", "uploadpack.allowFilter", "true", cwd=origin)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
        there.parent.mkdir(parents=True, exist_ok=True)
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", "--no-local", "--single-branch", "-b", "main",
                            str(origin), str(there)], check=True)
        for key, value in (("remote.origin.url", str(origin)), ("remote.origin.promisor", "true"),
                           ("remote.origin.partialclonefilter", "blob:none")):
            self.git("config", key, value, cwd=repo)
        self.git("fetch", "-q", "--filter=blob:none", "origin", "side:refs/jj/keep/side", cwd=repo)
        lacks = ["/usr/bin/git", "cat-file", "-e", blob]
        no_fetch = {**self.env, "GIT_NO_LAZY_FETCH": "1"}
        self.assertNotEqual(subprocess.run(lacks, cwd=repo, env=no_fetch, capture_output=True).returncode, 0,
                            "the source has the blob already, so this fixture tests nothing")
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "cat-file", "-p", blob), "on the origin only")

    def target_commit(self, there: Path, branch: str = "main") -> str:
        """A commit of another session, on a branch of the target's clone and nowhere else."""
        self.git("checkout", "-q", branch, cwd=there)
        _ = (there / "file").write_text("another session's commit\n", encoding="utf-8")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "theirs", cwd=there)
        return self.git_out(there, "rev-parse", "HEAD")

    def test_a_refused_git_move_leaves_the_target_s_branch_and_checkout_as_they_were(self) -> None:
        repo, there, commit, _operation = self.colocated_clone_fixture()
        self.shared_clone(there)
        theirs = self.target_commit(there)
        self.git("symbolic-ref", "HEAD", "refs/heads/main", cwd=repo)
        self.drop_object(repo, commit)
        moved = self.native_clone_run(repo)
        self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "rev-parse", "refs/heads/main"), theirs, "the refused move moved main")
        self.assertEqual(self.git_out(there, "status", "--porcelain"), "")

    def test_a_refused_move_of_a_new_worktree_leaves_the_target_s_branch_where_it_was(self) -> None:
        # The target has the repository and the branch, and not this worktree of it. A branch that
        # is checked out in another tree there refuses the move; else the failed copy does.
        for i, checked_out in enumerate((False, True)):
            with self.subTest(checked_out_elsewhere=checked_out):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                linked = repo / "linked"
                self.git("worktree", "add", "-q", "-b", "wt", str(linked), cwd=repo)
                self.shared_clone(there)
                self.git("branch", "wt", cwd=there)
                theirs = self.target_commit(there, "wt")
                if not checked_out:
                    self.git("checkout", "-q", "main", cwd=there)
                write_stub(self.stubs, "rsync", 'echo "rsync: connection unexpectedly closed" >&2; exit 12')
                moved = self.native_clone_run(linked)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual(self.git_out(there, "rev-parse", "refs/heads/wt"), theirs, "the refused move moved wt")

    def test_a_finished_git_move_keeps_the_target_s_commits_its_branch_no_longer_has(self) -> None:
        repo, there = self.native_clone_fixture()
        self.shared_clone(there)
        theirs = self.target_commit(there)
        moved = self.native_clone_run(repo, "move_to_git_native_push devbox && move_to_copy devbox final after"
                                            ' && move_to_git_native_finish devbox || { echo "MOVE FAILED: $MOVE_TO_WHY"; exit 1; }\n')
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "rev-parse", "HEAD"), self.git_out(repo, "rev-parse", "HEAD"))
        self.assertEqual(self.git_out(there, "symbolic-ref", "--short", "HEAD"), "main")
        kept = self.git_out(there, "for-each-ref", "--contains", theirs, "--format=%(refname)").splitlines()
        self.assertEqual(len(kept), 1, "nothing on the target names the commit its branch had")
        self.assertIn(kept[0], moved.stdout, "the move did not say where the commit is")

    def test_a_mirror_over_a_shared_checkout_keeps_the_work_it_replaced(self) -> None:
        repo, there = self.native_clone_fixture()
        self.shared_clone(there)
        _ = (repo / "file").write_text("the moved session's edit\n", encoding="utf-8")
        old = time.time() - 7200
        os.utime(repo / "file", (old, old))
        _ = (there / "file").write_text("uncommitted work of another session\n", encoding="utf-8")
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual((there / "file").read_text(encoding="utf-8"), "the moved session's edit\n")
        replaced = self.cutover / "replaced/first"
        kept = [p.read_text(encoding="utf-8") for p in replaced.rglob("file")] if replaced.exists() else []
        self.assertEqual(kept, ["uncommitted work of another session\n"])
        self.assertIn(str(replaced), moved.stdout, "the move did not say where the replaced file is")

    def test_a_later_pass_carries_an_edit_that_kept_its_size_and_time(self) -> None:
        for i, kind in enumerate(("MIRROR", "MERGE")):
            with self.subTest(kind=kind):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                tree = repo if kind == "MIRROR" else self.root / "lane"
                if kind == "MERGE":
                    tree.mkdir()
                    _ = (tree / "file").write_text("x\n", encoding="utf-8")
                    there = Path(self.env["STUB_TARGET_ROOT"] + str(tree))
                edit = "".join([
                    f'touch -r "{tree}/file" "{self.root}/when"; printf "X\\n" >"{tree}/file"; ',
                    f'touch -r "{self.root}/when" "{tree}/file"\n',
                    'move_to_copy devbox hold hold || exit 1\n'])
                if kind == "MIRROR":
                    moved = self.native_clone_run(repo, edit)
                else:
                    moved = self.run_bash(f'MOVE_TO_MIRROR=()\nMOVE_TO_MERGE=("{tree}")\nmove_to_copy devbox first || exit 1\n' + edit)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual((there / "file").read_text(encoding="utf-8"), "X\n")

    def test_only_a_source_file_that_went_away_excuses_rsync_exit_23(self) -> None:
        self.target()
        here = self.root / "still-here"
        _ = here.write_text("x\n", encoding="utf-8")
        gone = 'rsync: [sender] link_stat "/w/gone" failed: No such file or directory (2)'
        enoent = "failed: No such file or directory (2)"
        for lines, code in (
            ([gone], 0),
            (['file has vanished: "/w/gone"', gone], 0),
            # rsync before 3.2.4 or so names no role: the path decides.
            ([f'rsync: link_stat "{self.root}/not-here" {enoent}'], 0),
            ([f'rsync: mkstemp "{here}" {enoent}'], 23),
            ([f'rsync: [receiver] mkstemp "/w/.f.Ab12" {enoent}'], 23),
            ([gone, f'rsync: [generator] recv_generator: mkdir "/w/d" {enoent}'], 23),
            ([gone, 'ERROR: w/f failed verification -- update discarded.'], 23),
            ([gone, 'rsync: [sender] send_files failed to open "/w/f": Permission denied (13)'], 23),
        ):
            with self.subTest(lines=lines):
                write_stub(self.stubs, "rsync", "\n".join([
                    *(f"printf '%s\\n' {shlex.quote(line)} >&2" for line in lines),
                    'echo "rsync error: some files/attrs were not transferred (see previous errors) (code 23)" >&2',
                    "exit 23"]))
                run = self.run_bash(f'rc=0; move_to_rsync mirror "{self.root}/stats" -a /w devbox:/ || rc=$?; echo "rc=$rc"',
                                    {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
                self.assertIn(f"rc={code}\n", run.stdout, run.stdout + run.stderr)

    def jj_move_job(self) -> tuple[Path, str]:
        """A move job whose session has a colocated jj checkout, self.other, that the target has a
        clone of under a second root; and the commit that only that checkout's operation log names."""
        _ = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        far = self.root / "far"
        far.mkdir()
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(self.other), str(far / "other")], check=True)
        _ = (self.stubs / "ssh").rename(self.stubs / "ssh-target")
        self.env.update({"STUB_SRC": str(self.src), "STUB_FAR": str(far)})
        write_stub(self.stubs, "ssh", f'exec "{self.stubs}/ssh-target" "${{@//$STUB_SRC/$STUB_FAR}}"')
        commit, _operation = self.colocate(self.other)
        planned = self.move_to()
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        [job] = self.jobs()
        return job, commit

    def test_the_relauncher_refuses_missing_jj_objects_before_its_first_copy(self) -> None:
        job, commit = self.jj_move_job()
        self.drop_object(self.other, commit)
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn(f"refused, nothing was hung up: Jujutsu history of {self.other}", run.stdout)
        self.assertFalse((self.root / "RSYNC").exists(), "files were copied before the objects were checked")

    def test_a_signal_during_the_jj_object_transfer_stops_the_relauncher_and_all_it_started(self) -> None:
        for i, signals in enumerate((1, 2)):
            with self.subTest(signals=signals):
                if i:
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                job, _commit = self.jj_move_job()
                before_relauncher = set(self.tmpdir.rglob("*"))
                packing = self.root / "IN_PACK"
                write_stub(self.remote / "bin", "git",
                           f'case "$*" in *index-pack*) touch "{packing}"; exec sleep 60 ;; esac\nexec /usr/bin/git "$@"')
                again = self.root / "TERM_AGAIN"
                write_stub(self.stubs, "ps", f'case "$*" in *--ppid*) [ ! -e "{again}" ] || kill -TERM "$(<"{again}")" ;; esac\n'
                                             'exec /usr/bin/ps "$@"')
                log = self.root / "relauncher.log"
                with log.open("w") as out:
                    proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\nmove_to_run "{job}"'],
                                            env={**self.env, "AGENTBOX_MOVE_RSYNC_TICK": "0"}, stdout=out,
                                            stderr=subprocess.STDOUT, start_new_session=True)
                self.addCleanup(self.end_relauncher, proc)
                for _ in range(int(self.TIMEOUT * 10)):
                    if packing.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(packing.exists(), log.read_text(encoding="utf-8"))
                if signals == 2:
                    _ = again.write_text(str(proc.pid), encoding="utf-8")
                proc.send_signal(signal.SIGTERM)
                try:
                    _ = proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    self.fail("the relauncher waited for the transfer after its TERM")
                self.assertEqual(proc.returncode, 143)
                self.assert_group_ended(proc, "TERM during the jj object transfer")
                self.assertIn("stopped by signal TERM; state: copying to devbox, before the hang-up", log.read_text(encoding="utf-8"))
                self.assertEqual(sorted(str(p.relative_to(self.tmpdir)) for p in set(self.tmpdir.rglob("*")) - before_relauncher), [])

    def test_a_signal_the_move_does_not_stop_for_waits_for_the_running_child(self) -> None:
        """After the hang-up the handler returns, and bash ends the `wait` it interrupted at once:
        the copy was still running while its pass counted as failed, and the group rolled back."""
        run = self.run_bash("trap 'echo said-so' TERM\n( sleep 1; kill -TERM $$ ) &\n"
                            f"rc=0; move_to_fg bash -c 'sleep 3; touch \"{self.root}/child-ended\"; exit 7' || rc=$?\n"
                            f'[[ -e "{self.root}/child-ended" ]] && echo "ended rc=$rc" || echo "still running rc=$rc"')
        self.assertIn("said-so\n", run.stdout)
        self.assertIn("ended rc=7\n", run.stdout)

    def test_a_jj_file_that_the_origin_lost_too_refuses_the_move(self) -> None:
        """The commit is on a branch of the origin, so the target has it, and nobody has its file."""
        for i, shared in enumerate((False, True)):
            with self.subTest(shared=shared):
                if i:
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                repo, there, commit, _operation = self.colocated_clone_fixture()
                origin = self.root / "origin.git"
                self.git("push", "-q", str(origin), commit + ":refs/heads/history", cwd=repo)
                blob = self.git_out(repo, "rev-parse", commit + ":history-only")
                if shared:
                    self.shared_clone(there)
                    (there / ".git/objects" / blob[:2] / blob[2:]).unlink()
                (origin / "objects" / blob[:2] / blob[2:]).unlink()
                self.drop_object(repo, blob)
                moved = self.native_clone_run(repo)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("MOVE FAILED: Jujutsu history", moved.stdout)
                self.assertEqual(self.git_out(there, "rev-parse", "origin/history"), commit)
                self.assertFalse((self.root / "RSYNC").exists(), "files were copied before the history was checked")

    def test_a_source_session_that_works_during_the_check_does_not_refuse_the_move(self) -> None:
        """A jj operation made after the objects went is not in the copy of .jj that is checked."""
        repo, _there, _commit, _operation = self.colocated_clone_fixture()
        moved = self.run_bash("".join([
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\n',
            """eval "$(declare -f move_to_jj_objects | sed '1s/move_to_jj_objects/objects_only/')"\n""",
            'move_to_jj_objects() { objects_only "$@" || return $?; ',
            f'(cd "{repo}" && "$STUB_JJ_BINARY" describe --quiet -m meanwhile && touch "{self.root}/worked"); }}\n',
            f"move_to_copy_lists < <(printf 'mirror\\t%s\\n' \"{repo}\")\n",
            "move_to_clone_missing devbox && move_to_git_native_plan devbox && move_to_git_native_push devbox preflight",
        ]))
        self.assertTrue((self.root / "worked").exists(), moved.stdout + moved.stderr)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)

    def test_a_commit_made_during_the_first_copy_does_not_refuse_the_move(self) -> None:
        repo, there = self.native_clone_fixture()
        pushed = self.git_out(repo, "rev-parse", "HEAD")
        write_stub(self.stubs, "rsync", "\n".join([
            f'if [ ! -e "{self.root}/worked" ]; then touch "{self.root}/worked"',
            f'  /usr/bin/git -C "{repo}" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m meanwhile',
            'fi', 'exec /usr/bin/rsync "$@"']))
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotEqual(self.git_out(repo, "rev-parse", "HEAD"), pushed)
        self.assertEqual(self.git_out(there, "rev-parse", "HEAD"), pushed)

    def test_the_later_passes_leave_the_target_s_git_storage_alone(self) -> None:
        # rsync takes a path that --files-from names although its directory is excluded, so what a
        # session does in .git during the first copy went over the target's own .git, or out of it.
        repo, there = self.native_clone_fixture()
        self.git("branch", "side", cwd=repo)
        self.shared_clone(there)
        self.git("branch", "side", cwd=there)
        side = self.target_commit(there, "side")
        theirs = self.target_commit(there)
        write_stub(self.stubs, "rsync", "\n".join([
            f'if [ ! -e "{self.root}/worked" ]; then touch "{self.root}/worked"',
            f'  /usr/bin/git -C "{repo}" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m meanwhile',
            f'  /usr/bin/git -C "{repo}" config agentbox.test source; /usr/bin/git -C "{repo}" pack-refs --all',
            'fi', 'exec /usr/bin/rsync "$@"']))
        moved = self.native_clone_run(repo, self.FINAL)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "rev-parse", "HEAD"), self.git_out(repo, "rev-parse", "HEAD"))
        self.assertIn("refs/agentbox-replaced/" + theirs, self.git_out(there, "for-each-ref", "--format=%(refname)"))
        self.assertEqual(self.git_out(there, "for-each-ref", "refs/heads/side", "--format=%(objectname)"), side)
        self.assertNotIn("agentbox.test", self.git_out(there, "config", "--local", "--list"))

    def test_the_later_passes_leave_out_what_the_first_one_did(self) -> None:
        """A directory that is another session's own: neither what it writes nor what goes from it."""
        _repo, _there = self.native_clone_fixture()
        mine = self.src / "sessions/2026_00000000-0000-0000-0000-000000000001"
        other = mine / "2026_00000000-0000-0000-0000-000000000002"
        far = Path(self.env["STUB_TARGET_ROOT"] + str(mine))
        for root, text in ((mine, "source\n"), (far, "target\n")):
            (root / other.name).mkdir(parents=True)
            for name in ("goes", "stays"):
                _ = (root / other.name / name).write_text(text, encoding="utf-8")
        moved = self.run_bash("".join([
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
            f'MOVE_TO_MIRROR=("{mine}") MOVE_TO_MERGE=() MOVE_TO_EXCLUDE=("{other}")\n',
            f'move_to_copy devbox first && rm "{other}/goes" && echo more >>"{other}/stays" && echo mine >"{mine}/own"',
            ' && move_to_copy devbox final',
        ]))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual((far / "own").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual({f.name: f.read_text(encoding="utf-8") for f in (far / other.name).iterdir()},
                         {"goes": "target\n", "stays": "target\n"})

    def test_a_tree_whose_repository_the_target_cannot_clone_brings_its_commits(self) -> None:
        # Its .git is no other session's there, so it is mirrored with the tree. The merge took it
        # before: rsync copied nothing of it, since the exclude that kept the mirror off it was given
        # to the merge too, and a merge leaves an old branch file that git has packed away here.
        for i, late in enumerate(("nothing", "a commit", "a commit and gc")):
            with self.subTest(after_the_first_copy=late):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                git = f'/usr/bin/git -C "{repo}" -c user.name=t -c user.email=t@example.com'
                moved = self.native_clone_run(repo, "" if not i else f"{git} commit -q --allow-empty -m late\n"
                                              + (f"{git} gc -q\n" if i == 2 else "") + self.FINAL)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertTrue((there / "file").exists())
                self.assertEqual(self.git_out(there, "log", "--format=%H"), self.git_out(repo, "log", "--format=%H"))
                self.assertEqual(self.git_out(there, "status", "--porcelain"), "")

    def test_a_repository_another_session_makes_on_the_target_after_the_plan_is_not_overwritten(self) -> None:
        """Between the plan and the first copy the branches of other repositories are pushed, for up
        to 40 minutes. The next try finds the repository there and goes through git."""
        for linked in (False, True):
            with self.subTest(linked=linked):
                if linked:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                tree = repo
                if linked:
                    tree = self.src / "linked"
                    self.git("worktree", "add", "-q", "-b", "linked", str(tree), cwd=repo)
                theirs = f'/usr/bin/git -C "{there}" -c user.name=o -c user.email=o@example.com'
                moved = self.native_clone_run(tree, self.FINAL, planned="; ".join([
                    f'mkdir -p "{there.parent}"', f'/usr/bin/git clone -q "{self.root}/origin.git" "{there}"',
                    f'echo theirs >"{there}/file"', f'{theirs} commit -qam theirs', f'{theirs} branch other-session']))
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn(f"MOVE FAILED: devbox got the repository {there}/.git after this move was planned", moved.stdout)
                self.assertFalse((self.root / "RSYNC").exists(), "a file was copied")
                commit = self.git_out(there, "rev-parse", "HEAD")
                self.assertEqual(self.git_out(there, "log", "-1", "--format=%s", "other-session"), "theirs")
                self.assertEqual(self.git_out(there, "status", "--porcelain"), "")
                again = self.native_clone_run(tree, self.FINAL)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertEqual(self.git_out(there, "rev-parse", "other-session"), commit)

    def test_no_other_session_clones_into_the_place_of_a_repository_being_copied(self) -> None:
        """The first copy can take hours and reach the repository last, so its place is taken first."""
        repo, there = self.native_clone_fixture()
        self.git("remote", "remove", "origin", cwd=repo)
        write_stub(self.stubs, "rsync", "\n".join([
            f'[ -e "{self.root}/CLONE" ] || {{ rc=0; /usr/bin/git clone -q "{self.root}/origin.git" "{there}" 2>/dev/null || rc=$?; echo "$rc" >"{self.root}/CLONE"; }}',
            'exec /usr/bin/rsync "$@"']))
        moved = self.native_clone_run(repo, self.FINAL)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotEqual((self.root / "CLONE").read_text(encoding="utf-8"), "0\n", "the clone went into it")
        self.assertEqual(self.git_out(there, "log", "--format=%H"), self.git_out(repo, "log", "--format=%H"))

    def test_the_next_move_completes_the_repository_a_stopped_copy_left(self) -> None:
        """A part of a repository is not one: with no HEAD or refs git refuses the push, and with
        both it takes the push and the history has a hole."""
        for left_out, then in (("/HEAD", ""), ("/refs", ""), ("/objects/OLD", ""), ("/index", "commit"), ("/index", "commit and gc"),
                               ("/HEAD", "no mark"), ("/refs", "no mark")):
            with self.subTest(left_out=left_out, then=then):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                old = self.git_out(repo, "rev-parse", "HEAD:file")
                for n in range(2):
                    _ = (repo / "file").write_text(f"{n}\n", encoding="utf-8")
                    self.git("commit", "-qam", str(n), cwd=repo)
                left_out = left_out.replace("OLD", f"{old[:2]}/{old[2:]}")
                write_stub(self.stubs, "rsync", "\n".join([
                    f'[ -e "{self.root}/STOPPED" ] && exec /usr/bin/rsync "$@"',
                    f'echo >"{self.root}/STOPPED"; /usr/bin/rsync --exclude="{repo}/.git{left_out}" "$@"; exit 12']))
                stopped = self.native_clone_run(repo)
                self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                self.assertTrue((there / ".git/objects").is_dir())
                self.assertFalse((there / f".git{left_out}").exists())
                if then == "no mark":  # as a version before the mark left it
                    (there / ".git/agentbox-copy-incomplete").unlink(missing_ok=True)
                elif then:
                    self.git("commit", "-q", "--allow-empty", "-m", "late", cwd=repo)
                if "gc" in then:
                    self.git("gc", "-q", cwd=repo)
                moved = self.native_clone_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual(self.git_out(there, "log", "--format=%H"), self.git_out(repo, "log", "--format=%H"))
                self.assertEqual(self.git_out(there, "status", "--porcelain"), "")
                self.git("fsck", "--connectivity-only", cwd=there)
                self.assertFalse((there / ".git/agentbox-copy-incomplete").exists())

    def test_a_repository_that_a_refused_move_copied_whole_is_the_target_s_from_then_on(self) -> None:
        repo, there = self.native_clone_fixture()
        repo, there = repo.rename(repo.with_name("clone me")), there.with_name("clone me")
        self.git("remote", "remove", "origin", cwd=repo)
        first = self.native_clone_run(repo, f'[ -e "{there}/.git/agentbox-copy-incomplete" ] || echo NO MARK; move_to_copy devbox hold')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertNotIn("NO MARK", first.stdout)
        self.assertFalse((there / ".git/agentbox-copy-incomplete").exists())
        self.git("branch", "theirs", cwd=there)
        moved = self.native_clone_run(repo, self.FINAL)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "rev-parse", "theirs"), self.git_out(repo, "rev-parse", "HEAD"))

    def test_a_commit_made_while_a_later_pass_runs_does_not_make_the_copy_pass_for_whole(self) -> None:
        """The pass lists the files first. It then sends the branch file as the commit left it, and
        not the commit. A move that stops there leaves the repository to the next one."""
        for late_pass in ("hold", "go"):
            with self.subTest(late_pass=late_pass):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                commit = f'/usr/bin/git -C "{repo}" -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m'
                write_stub(self.stubs, "rsync", "\n".join([
                    f'if [[ "$*" == *--files-from* && -e "{self.root}/COMMIT" ]]; then rm "{self.root}/COMMIT"; {commit} during; fi',
                    'exec /usr/bin/rsync "$@"']))
                before = "move_to_copy devbox hold; " if late_pass == "go" else ""
                stopped = self.native_clone_run(repo, before + f'{commit} listed; : >"{self.root}/COMMIT"; move_to_copy devbox {late_pass}')
                self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                self.assertFalse((self.root / "COMMIT").exists())
                self.assertIn(f"{there}/.git on devbox is not whole yet", stopped.stdout)
                moved = self.native_clone_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual(self.git_out(there, "log", "--format=%s"), self.git_out(repo, "log", "--format=%s"))
                self.git("fsck", "--connectivity-only", cwd=there)

    def test_the_pass_after_the_hang_up_clears_the_mark_of_a_repository_broken_at_the_source(self) -> None:
        """It is the target's own from then on, and git's check would never pass."""
        repo, there = self.native_clone_fixture()
        self.git("remote", "remove", "origin", cwd=repo)
        _ = (repo / ".git/refs/heads/broken").write_text("1" * 40 + "\n", encoding="utf-8")
        moved = self.native_clone_run(repo, "\n".join([
            f'move_to_copy devbox hold; [ -e "{there}/.git/agentbox-copy-incomplete" ] || echo NO MARK',
            "MOVE_TO_COMMITTED=1; " + self.FINAL]))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotIn("NO MARK", moved.stdout)
        self.assertFalse((there / ".git/agentbox-copy-incomplete").exists())

    def test_a_second_move_of_a_repository_that_the_first_still_brings_is_refused(self) -> None:
        """Two sessions of one repository move at once. The second would match the target to the
        source again, over what the first session does there by then, so it is refused until the
        first move has ended, and then goes through git."""
        for passes in ("", "move_to_copy devbox hold && "):  # marked, and whole but not finished
            with self.subTest(passes=passes):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                self.git("worktree", "add", "-q", "-b", "two", str(self.src / "two"), cwd=repo)
                held, go = self.root / "HELD", self.root / "GO"
                with ThreadPoolExecutor() as pool:
                    first = pool.submit(self.native_clone_run, repo,
                                        f'{passes}: >"{held}"; for _ in {{1..600}}; do [ -e "{go}" ] && break; sleep 0.1; done\n' + self.FINAL)
                    try:
                        for _ in range(600):
                            if held.exists() or first.done():
                                break
                            time.sleep(0.1)
                        copied = (self.root / "RSYNC").read_text(encoding="utf-8")
                        second = self.native_clone_run(self.src / "two", self.FINAL)
                        copied_since = (self.root / "RSYNC").read_text(encoding="utf-8")[len(copied):]
                    finally:
                        go.touch()
                    moved = first.result()
                self.assertNotEqual(second.returncode, 0, second.stdout + second.stderr)
                self.assertIn(f"is bringing the repository {repo}/.git to devbox", second.stdout)
                self.assertEqual(copied_since, "")
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                theirs = self.target_commit(there)
                self.assertFalse((there / ".git/worktrees/two").exists(), "the target lists a tree it does not have")
                again = self.native_clone_run(self.src / "two", self.FINAL)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertEqual(self.git_out(there, "rev-parse", "main"), theirs)
                self.assertEqual(self.git_out(there.parent / "two", "symbolic-ref", "--short", "HEAD"), "two")

    def test_a_repository_brings_no_entry_of_a_worktree_that_does_not_move(self) -> None:
        """The target has no files of that one, and git refuses to add a tree that is listed and missing."""
        for added in ("before", "relative", "planned", "copied", "left"):  # left: listed by what a stopped copy left
            with self.subTest(added=added):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                two = self.src / "two"
                add = f'/usr/bin/git -C "{repo}" worktree add -q -b two "{two}"'
                if added in ("before", "relative", "left"):
                    self.git("worktree", "add", "-q", "-b", "two", str(two), cwd=repo)
                if added == "relative":
                    _ = (repo / ".git/worktrees/two/gitdir").write_text("../../../../two/.git\n", encoding="utf-8")
                if added == "left":
                    _ = shutil.copytree(repo / ".git", there / ".git")
                    _ = (there / ".git/agentbox-copy-incomplete").write_text("a stopped move\n", encoding="utf-8")
                moved = self.native_clone_run(repo, (add + "\n" if added == "copied" else "") + self.FINAL,
                                              planned=add if added == "planned" else "true")
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertFalse((there / ".git/worktrees/two").exists(), "the target lists a tree it does not have")
                again = self.native_clone_run(two, self.FINAL)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertEqual(self.git_out(there.parent / "two", "symbolic-ref", "--short", "HEAD"), "two")

    def test_a_repository_brings_the_entry_of_each_worktree_that_moves(self) -> None:
        """Without it git finds no repository in the tree there, and what was staged is lost."""
        for case in ("plain", "renamed", "replaced", "relative", "inside", "moved in"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                tree = moves = self.src / "two"
                staged = f'echo staged >"{tree}/file"; /usr/bin/git -C "{tree}" add file'
                late = ""
                if case == "inside":  # a session's own worktree in its checkout, made while the first copy ran
                    tree, moves = repo / "trees/two", repo
                    late = f'/usr/bin/git -C "{repo}" worktree add -q -b two "{tree}"; {staged.replace(str(self.src / "two"), str(tree))}\n'
                else:
                    self.git("worktree", "add", "-q", "-b", "two", str(tree), cwd=repo)
                    _ = subprocess.run(["bash", "-c", staged], env=self.env, check=True)
                if case in ("renamed", "replaced"):  # git writes the new path into the entry later, or on `git worktree repair`
                    tree = moves = tree.rename(tree.with_name("renamed"))
                if case == "replaced":  # a worktree of another repository is in its old place
                    _ = shutil.copytree(repo, self.src / "other")
                    self.git("worktree", "prune", "--expire=now", cwd=self.src / "other")
                    self.git("worktree", "add", "-q", "--detach", str(self.src / "two"), cwd=self.src / "other")
                if case == "relative":
                    _ = (repo / ".git/worktrees/two/gitdir").write_text("../../../../two/.git\n", encoding="utf-8")
                if case == "moved in":
                    tree, moves = repo / "trees/two", repo
                    late = f'mkdir "{repo}/trees"; /usr/bin/git -C "{repo}" worktree move "{self.src}/two" "{tree}"\n'
                time.sleep(1.2)  # a pass counts what changed up to a second before it as new
                moved = self.native_clone_run(moves, late + self.FINAL)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                far = Path(self.env["STUB_TARGET_ROOT"] + str(tree))
                # Its .git file names the source's path, which the target has at its own root here.
                entry = there / ".git/worktrees/two"
                self.assertEqual((entry / "HEAD").read_text(encoding="utf-8"), "ref: refs/heads/two\n")
                self.assertEqual((entry / "index").read_bytes(), (repo / ".git/worktrees/two/index").read_bytes())
                self.assertEqual((far / "file").read_text(encoding="utf-8"), "staged\n")

    def test_a_later_pass_keeps_a_symlink_that_the_move_names(self) -> None:
        """~/src/x can be a link to a directory on a data disk: both are copied, the link as a link."""
        for kind in ("mirror", "merge"):
            with self.subTest(kind=kind):
                self.tearDown()
                self.setUp()
                _repo, _there = self.native_clone_fixture()
                real, link = self.src / "disk/work", self.src / "work"
                real.mkdir(parents=True)
                for name in ("same", "edited", "gone"):
                    _ = (real / name).write_text("first\n", encoding="utf-8")
                link.symlink_to(real)
                time.sleep(1.2)  # a pass counts what changed up to a second before it as new
                moved = self.run_bash("".join([
                    'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
                    f'move_to_copy_lists < <(printf "{kind}\\t%s\\n" "{link}")\n',
                    f'move_to_copy devbox first && echo second >"{link}/edited" && rm "{link}/gone" && move_to_copy devbox final']))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                far = Path(self.env["STUB_TARGET_ROOT"] + str(link))
                self.assertTrue(far.is_symlink(), sorted(f.name for f in far.iterdir()))
                self.assertEqual(os.readlink(far), str(real))
                there = Path(self.env["STUB_TARGET_ROOT"] + str(real))
                self.assertEqual({f.name: f.read_text(encoding="utf-8") for f in there.iterdir()},
                                 {"same": "first\n", "edited": "second\n"} | ({"gone": "first\n"} if kind == "merge" else {}))

    def test_a_named_directory_that_goes_during_the_move_deletes_nothing_on_the_target(self) -> None:
        """It is off the copy lists from then on, and so are the files that the last pass saw in it."""
        for case in ("still named", "dropped", "made again by another session"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                _repo, _there = self.native_clone_fixture()
                stays, goes = self.src / "stays", self.src / "goes"
                for root in (stays, goes):
                    root.mkdir()
                    _ = (root / "file").write_text("mine\n", encoding="utf-8")
                late = {"still named": "", "dropped": "move_to_drop_gone; "}.get(
                    case, f'move_to_drop_gone; mkdir "{goes}"; echo another >"{goes}/file"; ')
                moved = self.run_bash("".join([
                    'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
                    f'move_to_copy_lists < <(printf "mirror\\t%s\\n" "{stays}" "{goes}")\n',
                    f'move_to_copy devbox first; rm -r "{goes}"; {late}move_to_copy devbox final']))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                far = Path(self.env["STUB_TARGET_ROOT"] + str(goes))
                self.assertEqual((far / "file").read_text(encoding="utf-8"), "mine\n")

    def test_a_named_path_below_a_symlink_on_the_target_leaves_the_link_there(self) -> None:
        """~/data can be a link to a disk there. rsync sends the parents of a path as real directories,
        and put one in the place of the link, so everything else below it was out of reach."""
        for kind in ("mirror", "merge"):
            for case in ("the same link", "a link to another place", "a directory here"):
                with self.subTest(kind=kind, case=case):
                    self.tearDown()
                    self.setUp()
                    _repo, _there = self.native_clone_fixture()
                    disk, link = self.src / "disk", self.src / "data"
                    (disk / "work").mkdir(parents=True)
                    if case == "a directory here":
                        (link / "work").mkdir(parents=True)
                    else:
                        link.symlink_to(disk)
                    _ = (link / "work/file").write_text("first\n", encoding="utf-8")
                    root = self.env["STUB_TARGET_ROOT"]
                    Path(root + str(disk)).mkdir(parents=True)
                    to = self.src / "elsewhere" if case == "a link to another place" else disk
                    Path(root + str(link)).symlink_to(to)
                    moved = self.run_bash("".join([
                        'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
                        f'move_to_copy_lists < <(printf "{kind}\\t%s\\n" "{link}/work")\n',
                        # The target answers with its own root before each path; a machine has none.
                        f'move_remote() {{ local s="${{2//$STUB_SRC/$STUB_FAR}}"; bash -c "$s" | sed "s#{root}##g"; }}\n',
                        'move_to_links_there devbox || { echo "REFUSED: $MOVE_TO_WHY"; exit 3; }\n',
                        f'move_to_copy devbox first && echo late >"{link}/work/late" && move_to_copy devbox final']))
                    self.assertEqual(os.readlink(root + str(link)), str(to))
                    if case != "the same link":
                        self.assertEqual(moved.returncode, 3, moved.stdout + moved.stderr)
                        self.assertIn(f"REFUSED: {link} is a symlink to {to} on devbox and not here", moved.stdout)
                        self.assertFalse((self.root / "RSYNC").exists(), "a file was copied")
                        continue
                    self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                    self.assertEqual({f.name: f.read_text(encoding="utf-8") for f in Path(root + str(disk / "work")).iterdir()},
                                     {"file": "first\n", "late": "late\n"})

    def test_what_a_copy_leaves_out_below_a_symlink_on_the_target_stays_out(self) -> None:
        """A directory can become a link after the move was planned, so its lists name only that path."""
        _repo, _there = self.native_clone_fixture()
        disk, link = self.src / "disk", self.src / "data"
        shared, far = disk / "work/shared", Path(self.env["STUB_TARGET_ROOT"] + str(disk / "work/shared"))
        for root, text in ((shared, "source\n"), (far, "newer, of another session\n")):
            root.mkdir(parents=True)
            _ = (root / "file").write_text(text, encoding="utf-8")
        os.utime(shared / "file", (1000, 1000))
        for root in (link, Path(self.env["STUB_TARGET_ROOT"] + str(link))):
            root.symlink_to(disk)
        moved = self.run_bash("".join([
            f'move_remote() {{ local s="${{2//$STUB_SRC/$STUB_FAR}}"; bash -c "$s" | sed "s#{self.env["STUB_TARGET_ROOT"]}##g"; }}\n',
            'say() { echo "$*"; }\n',
            f'MOVE_TO_MIRROR=("{link}/work") MOVE_TO_MERGE=("{link}/work/shared") MOVE_TO_EXCLUDE=("{link}/work/shared")\n',
            'move_to_links_there devbox && move_to_copy devbox first']))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual((far / "file").read_text(encoding="utf-8"), "newer, of another session\n")

    def test_a_link_on_the_target_that_a_copy_would_replace_refuses_the_move(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        run = self.run_bash(f'move_to_links_there() {{ MOVE_TO_WHY="LINKS $1"; return 1; }}\nmove_to_run "{job}"',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("refused, nothing was hung up: LINKS devbox", run.stdout)

    def test_a_later_pass_whose_search_is_killed_fails(self) -> None:
        """What a killed find did not come to is neither changed nor gone."""
        for call in (1, 2):
            with self.subTest(call=call):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                calls = self.root / "CALLS"
                write_stub(self.stubs, "find", "\n".join([
                    f'if [ -e "{calls}" ]; then echo >>"{calls}"; [ "$(wc -l <"{calls}")" != {call} ] || kill -TERM $$; fi',
                    'exec /usr/bin/find "$@"']))
                moved = self.native_clone_run(repo, "; ".join([
                    f'echo edited >"{repo}/file"', f': >"{calls}"', 'move_to_copy devbox final after || echo COPY FAILED',
                    f'rm "{calls}"', 'move_to_copy devbox again && echo AGAIN\n']))
                self.assertIn("COPY FAILED", moved.stdout, moved.stderr)
                self.assertIn("AGAIN", moved.stdout, moved.stderr)
                self.assertEqual((there / "file").read_text(encoding="utf-8"), "edited\n")

    def test_a_worktree_removed_or_moved_away_during_the_move_leaves_no_entry_on_the_target(self) -> None:
        """git there would refuse a tree at that place, and take its branch for one in use."""
        for case, late in (("removed", "remove --force '{two}'"), ("moved away", "move '{two}' '{away}'")):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.git("remote", "remove", "origin", cwd=repo)
                two, away = repo / "trees/two", self.src / "away"
                self.git("worktree", "add", "-q", "-b", "two", str(two), cwd=repo)
                time.sleep(1.2)  # a pass counts what changed up to a second before it as new
                moved = self.native_clone_run(repo, "\n".join([
                    f'[ -e "{there}/.git/worktrees/two/HEAD" ] || echo NOT BROUGHT',
                    f'/usr/bin/git -C "{repo}" worktree {late.format(two=two, away=away)}', self.FINAL]))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertNotIn("NOT BROUGHT", moved.stdout)
                self.assertFalse((there / ".git/worktrees/two").exists())
                if case == "removed":
                    self.git("branch", "-D", "two", cwd=there)
                else:
                    again = self.native_clone_run(away, self.FINAL)
                    self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                    self.assertEqual(self.git_out(there.parent / "away", "symbolic-ref", "--short", "HEAD"), "two")

    def test_a_directory_renamed_between_two_passes_arrives(self) -> None:
        """Its files keep their times, so a list of what is newer than the last pass has none of them."""
        for kind in ("mirror", "merge"):
            with self.subTest(kind=kind):
                self.tearDown()
                self.setUp()
                _repo, _there = self.native_clone_fixture()
                mine = self.src / "work"
                far = Path(self.env["STUB_TARGET_ROOT"] + str(mine))
                (mine / "old/deep").mkdir(parents=True)
                _ = (mine / "old/deep/file").write_text("work\n", encoding="utf-8")
                time.sleep(1.2)  # a pass counts what changed up to a second before it as new
                moved = self.run_bash("".join([
                    'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
                    f'move_to_copy_lists < <(printf "{kind}\\t%s\\n" "{mine}")\n',
                    f'move_to_copy devbox first && mv "{mine}/old" "{mine}/new" && move_to_copy devbox final']))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual((far / "new/deep/file").read_text(encoding="utf-8"), "work\n")
                self.assertEqual((far / "old/deep/file").exists(), kind == "merge")  # which deletes nothing

    def test_a_tree_the_target_lists_at_a_path_with_nothing_there_is_refused(self) -> None:
        """Its entry has a HEAD and staged files, and a tree that was renamed there still uses it."""
        for case in ("deleted", "renamed", "locked"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                self.shared_clone(there)
                tree, far = self.src / "two", there.parent / "two"
                self.git("worktree", "add", "-q", "-b", "two", str(tree), cwd=repo)
                self.git("worktree", "add", "-q", "--detach", str(far), cwd=there)
                _ = (far / "file").write_text("staged there\n", encoding="utf-8")
                self.git("add", "file", cwd=far)
                if case == "locked":
                    self.git("worktree", "lock", str(far), cwd=there)
                if case == "renamed":
                    _ = far.rename(far.with_name("renamed"))
                else:
                    shutil.rmtree(far)
                [entry] = (there / ".git/worktrees").iterdir()
                before = {f.name: f.read_bytes() for f in entry.iterdir() if f.is_file()}
                moved = self.native_clone_run(tree, self.FINAL)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("is a missing but", moved.stderr)
                self.assertEqual({f.name: f.read_bytes() for f in entry.iterdir() if f.is_file()}, before)
                self.assertFalse(far.exists())
                self.assertFalse((self.root / "RSYNC").exists(), "a file was copied")

    def test_a_lock_that_does_not_name_its_holder_yet_is_not_taken_by_another(self) -> None:
        """A relauncher holds the lock a moment before it writes its pid there."""
        for left in ("", "pid=999999901\njob=old\n"):
            with self.subTest(left=left):
                self.tearDown()
                self.setUp()
                lock, held = self.root / "locks/one.lock", self.root / "HELD"
                lock.parent.mkdir()
                _ = lock.write_text(left, encoding="utf-8")
                take = f'say() {{ echo "$*"; }}; rc=0; move_to_take_lock "{lock}" one job || rc=$?; echo "rc $rc"; '
                slow = f'flock() {{ command flock "$@" || return; [[ "$1" != -n || "$2" == /* ]] || {{ : >"{held}"; sleep 1; }}; }}; '
                with ThreadPoolExecutor() as pool:
                    first = pool.submit(self.run_bash, slow + take + "sleep 2")
                    for _ in range(100):
                        if held.exists() or first.done():
                            break
                        time.sleep(0.1)
                    second = self.run_bash(take + 'echo "holder $MOVE_TO_LOCK_HOLDER"')
                self.assertIn("rc 0\n", first.result().stdout)
                self.assertIn("rc 1\n", second.stdout, second.stderr)
                self.assertRegex(second.stdout, r"holder \d+")

    def test_a_check_that_outlives_its_move_leaves_the_mark_of_the_next_one(self) -> None:
        repo, there = self.native_clone_fixture()
        self.git("remote", "remove", "origin", cwd=repo)
        mark = there / ".git/agentbox-copy-incomplete"
        write_stub(self.stubs, "git", f'case " $* " in *" fsck "*) echo the next move >"{mark}" ;; esac\nexec /usr/bin/git "$@"')
        moved = self.native_clone_run(repo, "move_to_copy devbox hold")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(mark.read_text(encoding="utf-8"), "the next move\n")

    def test_a_push_into_a_repository_with_a_hole_in_its_history_is_refused(self) -> None:
        """Earlier versions could leave a new commit there without its parents, and no mark."""
        repo, there = self.native_clone_fixture()
        self.git("remote", "remove", "origin", cwd=repo)
        self.shared_clone(there)
        parent = self.git_out(repo, "rev-parse", "HEAD")
        self.git("commit", "-q", "--allow-empty", "-m", "late", cwd=repo)
        self.git("push", "-q", str(there), "HEAD:late", cwd=repo)
        for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/heads/main"):
            self.git("update-ref", "--no-deref", "-d", ref, cwd=there)
        (there / f".git/objects/{parent[:2]}/{parent[2:]}").unlink()
        moved = self.native_clone_run(repo, self.FINAL)
        self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn(f"the history of {repo} is not whole in devbox:{repo}/.git", moved.stdout)

    def test_a_merged_path_inside_a_mirrored_tree_is_copied(self) -> None:
        """The mirror leaves it to the merge, and the merge must not leave it out as well."""
        repo, there = self.native_clone_fixture()
        shared = repo / "shared"
        shared.mkdir()
        _ = (shared / "file").write_text("source\n", encoding="utf-8")
        there.mkdir(parents=True)
        moved = self.run_bash("".join([
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\nsay() { echo "$*"; }\n',
            f'move_to_copy_lists < <(printf "mirror\\t%s\\nmerge\\t%s\\n" "{repo}" "{shared}")\n',
            f'move_to_copy devbox first; [ -e "{there}/shared/file" ] || echo LEFT OUT; echo late >"{shared}/late"; move_to_copy devbox final',
        ]))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotIn("LEFT OUT", moved.stdout)
        self.assertEqual((there / "shared/late").read_text(encoding="utf-8"), "late\n")

    def test_the_modes_pass_does_not_replace_the_backup_of_a_shared_file(self) -> None:
        repo, there = self.native_clone_fixture()
        self.shared_clone(there)
        _ = (repo / "file").write_text("the moved session's edit\n", encoding="utf-8")
        _ = (there / "file").write_text("uncommitted work of another session\n", encoding="utf-8")
        write_stub(self.stubs, "rsync", "\n".join([
            '/usr/bin/rsync "$@" || exit $?',
            f'if [ ! -e "{self.root}/worked" ]; then touch "{self.root}/worked"; echo "more of it" >"{there}/file"; fi']))
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        kept = sorted(p.read_text(encoding="utf-8") for p in (self.cutover / "replaced/first").rglob("file"))
        self.assertEqual(kept, ["more of it\n", "uncommitted work of another session\n"])

    FINAL = ("move_to_git_native_push devbox && move_to_copy devbox final after"
             ' && move_to_git_native_finish devbox || { echo "MOVE FAILED: $MOVE_TO_WHY"; exit 1; }\n')

    def tree_state(self, *trees: Path) -> list[str]:
        """What a move may not change of a tree it does not take: HEAD, branches, index."""
        return [out for tree in trees for out in (
            (self.git_out(tree, "rev-parse", "--absolute-git-dir")),
            (Path(self.git_out(tree, "rev-parse", "--absolute-git-dir")) / "HEAD").read_text(encoding="utf-8"),
            self.git_out(tree, "for-each-ref", "refs/heads"), self.git_out(tree, "ls-files", "-s"))]

    def test_a_branch_that_another_tree_of_the_target_uses_refuses_the_move(self) -> None:
        # The target's tree is there already, detached: of its own, or left by a refused move.
        for i, left_by in enumerate(("another session", "a refused move")):
            with self.subTest(left_by=left_by):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                linked = repo / "linked"
                self.git("worktree", "add", "-q", "-b", "wt", str(linked), cwd=repo)
                self.shared_clone(there)
                self.git("branch", "wt", cwd=there)
                if left_by == "a refused move":
                    write_stub(self.stubs, "rsync", 'echo "rsync: connection unexpectedly closed" >&2; exit 12')
                    self.assertNotEqual(self.native_clone_run(linked).returncode, 0)
                    write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; exec /usr/bin/rsync "$@"')
                else:
                    self.git("worktree", "add", "-q", "--detach", str(there / "linked"), cwd=there)
                _ = self.target_commit(there, "wt")
                before = self.tree_state(there, there / "linked")
                moved = self.native_clone_run(linked, self.FINAL)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("wt is checked out in another tree there", moved.stderr)
                self.assertEqual(self.tree_state(there, there / "linked"), before)
                self.assertFalse((self.root / "RSYNC").exists(), "files were copied before the branch was checked")
                self.assertEqual(self.git_out(there, "for-each-ref", "refs/agentbox-move"), "")

    def two_linked_trees(self) -> tuple[Path, Path, Path]:
        """Trees one and two of the source, on their own branches; the target has its own of each."""
        repo, there = self.native_clone_fixture()
        for name in ("one", "two"):
            self.git("worktree", "add", "-q", "-b", name, str(repo / name), cwd=repo)
        self.shared_clone(there)
        return repo, there, there / "one"

    def two_tree_run(self, repo: Path, after: str) -> subprocess.CompletedProcess[str]:
        return self.run_bash("".join([
            'move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\n',
            'say() { echo "$*"; }\n',
            f"move_to_copy_lists < <(printf 'mirror\\t%s\\n' \"{repo}/one\" \"{repo}/two\")\n",
            "move_to_clone_missing devbox && move_to_git_native_plan devbox && move_to_git_native_push devbox preflight"
            ' && move_to_copy devbox first && move_to_git_native_finish devbox preflight || { echo "$MOVE_TO_WHY"; exit 9; }\n',
            after]))

    def test_moved_trees_may_have_each_other_s_branch_on_the_target(self) -> None:
        repo, there, _one = self.two_linked_trees()
        self.git("worktree", "add", "-q", "-b", "two", str(there / "one"), cwd=there)
        self.git("worktree", "add", "-q", "-b", "one", str(there / "two"), cwd=there)
        moved = self.two_tree_run(repo, self.FINAL)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        for name in ("one", "two"):
            self.assertEqual(self.git_out(there / name, "symbolic-ref", "--short", "HEAD"), name)
            self.assertEqual(self.git_out(there / name, "status", "--porcelain"), "")

    def test_an_attach_that_fails_puts_every_tree_back(self) -> None:
        # A lock is seen before a change. A reset that fails, or a TERM, comes in the middle of them.
        for i, how in enumerate(("index.lock", "reset fails", "TERM")):
            with self.subTest(how=how):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there, one = self.two_linked_trees()
                two = there / "two"
                self.git("worktree", "add", "-q", "-b", "one", str(one), cwd=there)
                self.git("worktree", "add", "-q", "--detach", str(two), cwd=there)
                _ = self.target_commit(one, "one")
                _ = (one / "file").write_text("staged by another session\n", encoding="utf-8")
                self.git("add", "file", cwd=one)
                before = self.tree_state(one, two)
                if how == "index.lock":
                    _ = (there / ".git/worktrees/two/index.lock").write_text("", encoding="utf-8")
                else:
                    act = "exit 1" if how == "reset fails" else 'kill -TERM "$PPID"; sleep 1; exit 0'
                    write_stub(self.stubs, "git", f'case "$*" in *"/two reset -q") touch "{self.root}/hit"; {act} ;; esac\n'
                                                  'exec /usr/bin/git "$@"')
                moved = self.two_tree_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, 1, moved.stdout + moved.stderr)
                self.assertEqual((self.root / "hit").exists(), how != "index.lock")
                self.assertEqual(self.tree_state(one, two), before)
                self.assertIn("MOVE FAILED: the branch, HEAD and index", moved.stdout)
                self.assertEqual([str(p) for p in (there / ".git").rglob("agentbox-attach*")], [])
                self.assertEqual([str(p) for p in (there / ".git").rglob("index.lock")],
                                 [str(there / ".git/worktrees/two/index.lock")] if how == "index.lock" else [])

    def test_another_session_s_git_during_the_attach_loses_nothing(self) -> None:
        # Tree one is changed, then the reset of tree two fails. Meanwhile somebody works in one: with
        # git, which the lock turns away; or as jj does, which moves the branch or HEAD without it.
        commit = 'c="$(/usr/bin/git -C "$ONE" commit-tree -p "$AT" -m theirs "HEAD^{tree}")"; echo "$c" >"$HIT"'
        cases = {
            "git add": ("*/two reset -q", 'env -u GIT_INDEX_FILE /usr/bin/git -C "$ONE" add file 2>"$HIT"; exit 1'),
            "git commit": ("*/two reset -q", 'env -u GIT_INDEX_FILE /usr/bin/git -C "$ONE" commit -qam theirs 2>"$HIT"; exit 1'),
            "jj on the branch, after the change": (
                "*/two reset -q", f'AT=refs/heads/one; {commit}; /usr/bin/git -C "$ONE" update-ref refs/heads/one "$c"; exit 1'),
            "jj on HEAD, before the change": (
                "*update-ref refs/heads/one *", f'AT=HEAD; {commit}; /usr/bin/git -C "$ONE" update-ref --no-deref HEAD "$c"'),
            "HEAD on another branch of that commit": (
                "*/two reset -q", '/usr/bin/git -C "$ONE" branch theirs refs/heads/one; echo hit >"$HIT"; '
                                  '/usr/bin/git -C "$ONE" symbolic-ref HEAD refs/heads/theirs; exit 1'),
            "TERM after the branch moved": (
                "*update-ref refs/heads/one *", 'echo hit >"$HIT"; /usr/bin/git "$@"; kill -TERM "$PPID"; sleep 1; exit 0'),
        }
        for i, (what, (when, act)) in enumerate(cases.items()):
            with self.subTest(what=what):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there, one = self.two_linked_trees()
                self.git("worktree", "add", "-q", "-b", "one", str(one), cwd=there)
                _ = self.target_commit(one, "one")
                if what.startswith("jj on HEAD"):
                    self.git("checkout", "-q", "--detach", cwd=one)
                before = self.tree_state(one)
                hit = self.root / "hit"
                identity = "".join(f"export GIT_{who}_{key}\n" for who in ("AUTHOR", "COMMITTER") for key in (
                    "NAME=t", "EMAIL=t@example.com"))
                write_stub(self.stubs, "git", f'ONE="{one}" HIT="{hit}"\nif [ ! -e "$HIT" ]; then case "$*" in\n'
                                              f'{when.replace(" ", chr(92) + " ")}) {identity}{act} ;;\nesac; fi\nexec /usr/bin/git "$@"')
                moved = self.two_tree_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, 1, moved.stdout + moved.stderr)
                self.assertTrue(hit.exists(), "the other session's command did not run")
                if what.startswith("jj"):
                    theirs = hit.read_text(encoding="utf-8").strip()
                    ref = "HEAD" if "HEAD" in what else "refs/heads/one"
                    self.assertEqual(self.git_out(one, "rev-parse", ref), theirs)
                elif what.startswith("HEAD"):
                    self.assertEqual(self.git_out(one, "symbolic-ref", "HEAD"), "refs/heads/theirs")
                else:
                    self.assertEqual(self.tree_state(one), before)
                    if what.startswith("git"):
                        self.assertIn("index.lock", hit.read_text(encoding="utf-8"))
                self.assertEqual([str(p) for p in (there / ".git").rglob("*") if p.name == "index.lock" or
                                  p.name.startswith("agentbox-attach")], [])

    def test_a_tree_on_its_branch_already_keeps_its_head_unwritten(self) -> None:
        """Another session may rename that branch meanwhile: HEAD follows the rename, and a write of
        the old name, by the attach or by its undo, would leave HEAD on a branch that is gone."""
        for i, fails in enumerate((False, True)):
            with self.subTest(fails=fails):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there, one = self.two_linked_trees()
                self.git("worktree", "add", "-q", "-b", "one", str(one), cwd=there)
                _ = self.target_commit(one, "one")
                calls = self.root / "git-calls"
                write_stub(self.stubs, "git", f'printf "%s\\n" "$*" >>"{calls}"\n'
                                              f'case "$*" in *"/two reset -q") {"exit 1" if fails else ":"} ;; esac\n'
                                              'exec /usr/bin/git "$@"')
                moved = self.two_tree_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, int(fails), moved.stdout + moved.stderr)
                writes = [c for c in calls.read_text(encoding="utf-8").splitlines()
                          if " symbolic-ref HEAD " in c or " update-ref --no-deref HEAD " in c]
                self.assertTrue(any("/two " in c for c in writes), "the log of git's calls misses the writes of HEAD")
                self.assertEqual([c for c in writes if "/one " in c], [])
                self.assertEqual(self.git_out(one, "symbolic-ref", "HEAD"), "refs/heads/one")

    def test_the_attach_leaves_no_lock_and_drops_no_index_it_could_not_put_back(self) -> None:
        for i, (what, code) in enumerate({"TERM as it unlocks": 0, "TERM as it undoes": 1, "no copy back": 1,
                                          "no unlock": 1}.items()):
            with self.subTest(what=what):
                if i:
                    self.tearDown()
                    self.setUp()
                repo, there, one = self.two_linked_trees()
                self.git("worktree", "add", "-q", "-b", "one", str(one), cwd=there)
                _ = self.target_commit(one, "one")
                before, hit = self.tree_state(one), self.root / "hit"
                gitdir = there / ".git/worktrees/one"
                saved = (gitdir / "index").read_bytes()
                if code and what != "no unlock":
                    write_stub(self.stubs, "git", 'case "$*" in *"/two reset -q") exit 1 ;; esac\nexec /usr/bin/git "$@"')
                if what == "no copy back":
                    write_stub(self.stubs, "cp", f'case "$*" in *" {gitdir}/index") touch "{hit}"; exit 1 ;; esac\nexec /usr/bin/cp "$@"')
                else:
                    act = "exit 1" if what == "no unlock" else 'kill -TERM "$PPID"'
                    write_stub(self.stubs, "rm", f'case "$*" in *"{gitdir}/index.lock") touch "{hit}"; {act} ;; esac\nexec /usr/bin/rm "$@"')
                moved = self.two_tree_run(repo, self.FINAL)
                self.assertEqual(moved.returncode, code, moved.stdout + moved.stderr)
                self.assertTrue(hit.exists(), "the fault was not reached")
                left = [q for q in (there / ".git").rglob("*") if q.name == "index.lock" or q.name.startswith("agentbox-attach")]
                if what == "no unlock":
                    self.assertIn(f"could not remove {gitdir}/index.lock", moved.stderr)
                elif what == "no copy back":
                    self.assertNotIn("index.lock", [q.name for q in left])
                    self.assertIn(saved, [(q / "index").read_bytes() for q in left if q.parent == gitdir])
                else:
                    self.assertEqual(left, [])
                    if code:
                        self.assertEqual(self.tree_state(one), before)

    def test_a_finished_git_move_keeps_what_the_target_had_staged(self) -> None:
        repo, there = self.native_clone_fixture()
        self.shared_clone(there)
        _ = (there / "file").write_text("only in the target's index\n", encoding="utf-8")
        self.git("add", "file", cwd=there)
        _ = (there / "file").write_text("the target's working copy\n", encoding="utf-8")
        moved = self.native_clone_run(repo, self.FINAL)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "status", "--porcelain"), "")
        [ref] = self.git_out(there, "for-each-ref", "refs/agentbox-replaced", "--format=%(refname)").splitlines()
        self.assertEqual(self.git_out(there, "show", ref + ":file"), "only in the target's index")
        self.assertIn(f"had staged changes; they are kept there as {ref}", moved.stdout)

    def test_an_unfinished_merge_on_the_target_refuses_the_move_before_the_copy(self) -> None:
        repo, there = self.native_clone_fixture()
        self.shared_clone(there)
        base = self.git_out(there, "rev-parse", "HEAD")
        _ = self.target_commit(there)
        self.git("checkout", "-q", "-b", "side", base, cwd=there)
        _ = (there / "file").write_text("the other side\n", encoding="utf-8")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "side", cwd=there)
        _ = subprocess.run(["/usr/bin/git", "-C", str(there), "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "merge", "-q", "main"], capture_output=True, check=False)
        before = self.tree_state(there)
        self.assertNotEqual(self.git_out(there, "ls-files", "-u"), "", "the fixture made no conflict")
        moved = self.native_clone_run(repo)
        self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("is in the middle of a merge", moved.stderr)
        self.assertEqual(self.tree_state(there), before)
        self.assertFalse((self.root / "RSYNC").exists())

    def test_a_signal_between_a_child_s_start_and_its_pid_ends_the_child(self) -> None:
        run = self.run_bash("\n".join([
            "trap 'move_to_child_stop; exit 143' TERM",
            """trap 'if [[ "$BASH_COMMAND" == '"'MOVE_TO_CHILD=\\$!'"' ]]; then trap - DEBUG; echo in-the-gap; kill -TERM $$; fi' DEBUG""",
            "set -T",
            f"move_to_fg bash -c 'echo $$ >\"{self.root}/pid\"; exec sleep 300'"]))
        self.assertEqual(run.returncode, 143, run.stdout + run.stderr)
        self.assertIn("in-the-gap", run.stdout)
        # The child is ended before it writes its pid, or after: no sleep of this test may be left.
        time.sleep(0.5)
        pid = self.root / "pid"
        if pid.exists() and pid.read_text(encoding="utf-8").strip():
            self.assertFalse(Path("/proc", pid.read_text(encoding="utf-8").strip()).exists(), "the child runs on")

    def git_refs(self, repo: Path, *namespaces: str) -> str:
        return subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "for-each-ref", "--format=%(refname) %(objectname)",
             *namespaces], capture_output=True, text=True, check=True).stdout

    def test_a_fresh_jj_move_keeps_unpushed_bookmarks_tags_and_jj_refs(self) -> None:
        repo, there, _commit, _operation = self.colocated_clone_fixture()
        _ = (repo / "feature-file").write_text("feature work\n", encoding="utf-8")
        _ = self.jj(repo, "commit", "-m", "feature work")
        _ = self.jj(repo, "bookmark", "create", "feature", "-r", "@-")
        _ = self.jj(repo, "status")
        self.git("tag", "local-tag", "feature", cwd=repo)
        self.git("update-ref", "refs/jj/local-ref", "feature", cwd=repo)
        refs = self.git_refs(repo, "refs/heads", "refs/tags", "refs/jj")
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_refs(there, "refs/heads", "refs/tags", "refs/jj"), refs)
        _ = self.jj(there, "status")
        self.assertIn("feature", self.jj(there, "bookmark", "list").stdout)
        self.assertEqual((there / "feature-file").read_text(encoding="utf-8"), "feature work\n")

    def test_a_retry_of_a_refused_jj_move_still_owns_its_clone(self) -> None:
        repo, there, commit, _operation = self.colocated_clone_fixture()
        loose = repo / ".git" / "objects" / commit[:2] / commit[2:]
        saved = loose.read_bytes()
        loose.unlink()
        refused = self.native_clone_run(repo)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertTrue((there / ".git/agentbox-move-incomplete").is_file())
        _ = loose.write_bytes(saved)
        (repo / "file").unlink()
        _ = (repo / "old-edit").write_text("source\n", encoding="utf-8")
        _ = (there / "old-edit").write_text("target\n", encoding="utf-8")
        _ = (there / "clone-only").write_text("not source work\n", encoding="utf-8")
        old = time.time() - 7200
        os.utime(repo / "old-edit", (old, old))
        before = {str(p.relative_to(repo)): p.read_bytes()
                  for p in repo.rglob("*") if p.is_file()}
        retried = self.native_clone_run(repo)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertFalse((there / "file").exists(), "the retry resurrected a source deletion")
        self.assertFalse((there / "clone-only").exists())
        self.assertEqual((there / "old-edit").read_text(encoding="utf-8"), "source\n")
        self.assertEqual({str(p.relative_to(repo)): p.read_bytes()
                          for p in repo.rglob("*") if p.is_file()}, before)
        _ = self.jj(there, "log")

    def test_native_finish_retains_the_pending_marker_until_the_move_completes(self) -> None:
        repo, there = self.native_clone_fixture()
        moved = self.native_clone_run(repo, "move_to_git_native_finish devbox final\n")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertTrue((there / ".git/agentbox-move-incomplete").is_file())
        # A linked tree must clear the common clone's marker, not look for a .git directory.
        completed = self.native_clone_run(repo, "".join([
            f'MOVE_TO_NATIVE=("{repo}/linked"$\'\\t\'"{repo}/.git")\n',
            'move_to_git_native_complete devbox\n']))
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertFalse((there / ".git/agentbox-move-incomplete").exists())

    def test_a_move_clears_pending_clones_only_after_all_late_guards_pass(self) -> None:
        for late_failure in (True, False):
            with self.subTest(late_failure=late_failure):
                if not late_failure:
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                _ = self.moving_session()
                self.set_pids(999999901)
                self.set_panes({999999900: ("%81", "agents:4.1")})
                self.target()
                self.assertEqual(self.move_to().returncode, 0)
                [job] = self.jobs()
                self.set_pids()
                cleared = self.root / "CLONES_COMPLETED"
                override = 'move_to_mark() { return 1; }\n' if late_failure else ""
                moved = self.run_bash("".join([
                    f'move_to_git_native_complete() {{ touch "{cleared}"; }}\n',
                    override, f'move_to_run "{job}"\n']),
                    {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
                self.assertEqual(moved.returncode, 1 if late_failure else 0, moved.stdout + moved.stderr)
                self.assertEqual(cleared.exists(), not late_failure, moved.stdout + moved.stderr)

    def test_a_shared_git_destination_gets_jj_objects_without_changing_its_refs(self) -> None:
        repo, there, commit, operation = self.colocated_clone_fixture()
        there.parent.mkdir(parents=True, exist_ok=True)
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(self.root / "origin.git"), str(there)], check=True)
        self.git("branch", "other-session", cwd=there)
        refs = self.git_refs(there)
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        history = self.jj(there, "--at-op", operation, "log", "--no-graph", "-r", "all()",
                          "-T", 'commit_id ++ "\\n"').stdout.splitlines()
        self.assertIn(commit, history)
        _ = self.jj(there, "status")
        self.assertEqual(self.git_refs(there), refs)

    def test_a_shared_git_destination_refuses_missing_jj_history(self) -> None:
        repo, there, commit, _operation = self.colocated_clone_fixture()
        there.parent.mkdir(parents=True, exist_ok=True)
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(self.root / "origin.git"), str(there)], check=True)
        (repo / ".git/objects" / commit[:2] / commit[2:]).unlink()
        before = {str(p.relative_to(repo)): p.read_bytes()
                  for p in repo.rglob("*") if p.is_file()}
        moved = self.native_clone_run(repo)
        self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("Jujutsu", moved.stdout + moved.stderr)
        self.assertEqual({str(p.relative_to(repo)): p.read_bytes()
                          for p in repo.rglob("*") if p.is_file()}, before)

    def test_fresh_delta_passes_do_not_rechecksum_the_tree_or_change_frozen_modes(self) -> None:
        repo, there = self.native_clone_fixture()
        frozen = repo / "frozen"
        frozen.mkdir()
        _ = (frozen / "proof").write_text("frozen\n", encoding="utf-8")
        frozen.chmod(0o555)
        moved = self.native_clone_run(repo, "".join([
            f'rm "{repo}/file"\n',
            f'printf later >"{repo}/later-file"\n',
            'move_to_copy devbox hold hold && move_to_copy devbox final after\n']))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        calls = (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
        whole = [call for call in calls if "--checksum" in call and "--files-from=" not in call]
        self.assertEqual(len(whole), 1, "only the first pass may read the whole tree")
        self.assertTrue(any("--files-from=" in call and "--delete-missing-args" in call for call in calls), calls)
        delta_modes = [call for call in calls if "--existing" in call and "--files-from=" in call]
        self.assertTrue(delta_modes, calls)
        for call in delta_modes:
            self.assertEqual(shlex.split(call)[0], "-lptgoH", "a delta modes pass must not recurse")
        self.assertEqual((there / "frozen").stat().st_mode & 0o777, 0o555)
        self.assertEqual(frozen.stat().st_mode & 0o777, 0o555)
        self.assertFalse((there / "file").exists())
        self.assertEqual((there / "later-file").read_text(encoding="utf-8"), "later")

    def test_unsupported_or_symlinked_jj_storage_is_refused_before_target_writes(self) -> None:
        for kind in ("opaque-index", "symlink"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                repo, there, _commit, _operation = self.colocated_clone_fixture()
                if kind == "opaque-index":
                    _ = (repo / ".jj/repo/index/type").write_text("opaque", encoding="utf-8")
                else:
                    _ = (repo / ".jj").rename(repo / ".jj-real")
                    (repo / ".jj").symlink_to(repo / ".jj-real", target_is_directory=True)
                before = {str(p.relative_to(repo)): p.read_bytes()
                          for p in repo.rglob("*") if p.is_file()}
                moved = self.native_clone_run(repo)
                self.assertNotEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("Jujutsu", moved.stdout + moved.stderr)
                self.assertFalse(there.exists(), "an unsupported source wrote the destination")
                self.assertEqual({str(p.relative_to(repo)): p.read_bytes()
                                  for p in repo.rglob("*") if p.is_file()}, before)

    def test_a_shared_jj_preflight_checks_logs_without_fsck_or_reindex(self) -> None:
        repo, there, _commit, _operation = self.colocated_clone_fixture()
        there.parent.mkdir(parents=True, exist_ok=True)
        _ = subprocess.run(["/usr/bin/git", "clone", "-q", str(self.root / "origin.git"), str(there)], check=True)
        calls = self.root / "HISTORY_CHECKS"
        write_stub(self.stubs, "jj",
                   f'printf "jj %s\\n" "$*" >>"{calls}"; exec "{self.env["STUB_JJ_BINARY"]}" "$@"')
        write_stub(self.stubs, "git", f'printf "git %s\\n" "$*" >>"{calls}"; exec /usr/bin/git "$@"')
        moved = self.native_clone_run(repo)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        checked = calls.read_text(encoding="utf-8")
        self.assertIn("op log", checked)
        self.assertIn("log --no-graph", checked)
        self.assertNotIn("fsck", checked)
        self.assertNotIn("debug reindex", checked)

    def test_an_owned_jj_clone_does_not_restore_deleted_refs_on_retry(self) -> None:
        repo, there, _commit, _operation = self.colocated_clone_fixture()
        _ = (repo / "feature-file").write_text("feature work\n", encoding="utf-8")
        _ = self.jj(repo, "commit", "-m", "feature work")
        _ = self.jj(repo, "bookmark", "create", "feature", "-r", "@-")
        _ = self.jj(repo, "status")
        self.git("tag", "deleted-tag", "feature", cwd=repo)
        self.git("update-ref", "refs/jj/deleted-ref", "feature", cwd=repo)
        first = self.native_clone_run(repo)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        _ = self.jj(repo, "bookmark", "delete", "feature")
        _ = self.jj(repo, "status")
        self.git("tag", "-d", "deleted-tag", cwd=repo)
        self.git("update-ref", "-d", "refs/jj/deleted-ref", cwd=repo)
        retried = self.native_clone_run(repo)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(self.git_refs(there, "refs/heads", "refs/tags", "refs/jj"),
                         self.git_refs(repo, "refs/heads", "refs/tags", "refs/jj"))
        _ = self.jj(there, "status")
        self.assertNotIn("feature", self.jj(there, "bookmark", "list").stdout)

    def test_jj_metadata_io_failures_always_explain_the_refusal(self) -> None:
        repo, there, _commit, _operation = self.colocated_clone_fixture()
        for failure in ("find", "git-target"):
            with self.subTest(failure=failure):
                stub = 'find() { return 1; }\n' if failure == "find" else (
                    'cat() { if [[ "$1" == */store/git_target ]]; then return 1; fi; command cat "$@"; }\n')
                moved = self.run_bash("".join([
                    stub, f'MOVE_TO_MIRROR=("{repo}")\nMOVE_TO_WHY=""\n',
                    'if move_to_clone_missing devbox; then exit 11; fi\n',
                    'printf "REFUSAL: %s\\n" "$MOVE_TO_WHY"\n']))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertIn("REFUSAL: Jujutsu", moved.stdout)
                self.assertFalse(there.exists(), "a metadata read failure wrote the destination")

    def test_a_repository_the_target_lacks_is_cloned_there_before_the_hang_up(self) -> None:
        """The object store is the big part of a tree, so the clone is made before the hang-up and
        the tree then goes through git."""
        _origin, repo, far = self.clone_fixture()
        cloned = self.clone_run(repo, far)
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        # The message names the path as the TARGET has it; the fixture maps that under far.
        self.assertRegex(cloned.stdout, rf"cloned https://github.com/x/cloneme into {repo} on devbox \(\d+s")
        self.assertTrue((far / "cloneme" / ".git" / "objects").is_dir())
        # Run again: the path is there now, so nothing is cloned over it.
        again = self.clone_run(repo, far)
        self.assertEqual(again.stdout, "", again.stdout)

    def test_a_path_that_exists_on_the_target_is_never_cloned_over(self) -> None:
        _origin, repo, far = self.clone_fixture()
        (far / "cloneme").mkdir()
        (far / "cloneme" / "someone-elses-file").write_text("keep\n", encoding="utf-8")
        result = self.clone_run(repo, far)
        self.assertIn("the path exists on the target already", result.stdout)
        self.assertIn(f"{repo} is copied with rsync", result.stdout)
        self.assertEqual((far / "cloneme" / "someone-elses-file").read_text(encoding="utf-8"), "keep\n")
        self.assertFalse((far / "cloneme" / ".git").exists())

    def test_a_clone_that_fails_leaves_the_tree_to_rsync(self) -> None:
        _origin, repo, far = self.clone_fixture()
        write_stub(self.stubs, "git", 'if [ "$1 $2" = "clone --quiet" ]; then echo "fatal: auth" >&2; exit 128; fi\nexec /usr/bin/git "$@"')
        failed = self.clone_run(repo, far)
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertIn("git clone failed", failed.stdout)
        self.assertIn(f"{repo} is copied with rsync", failed.stdout)
        # And one with no usable origin.
        self.git("remote", "set-url", "origin", "/some/local/path", cwd=repo)
        local = self.clone_run(repo, far)
        self.assertIn("which the target may not be able to clone", local.stdout)

    def test_a_mirrored_tree_with_no_commit_is_copied_not_pushed(self) -> None:
        """LINUX-1248, 2026-11-03: its omp's working directory ~/src/machcsl-riscv was on an UNBORN
        branch (everything staged), and once the target had a clone of that repository the push
        failed AFTER the hang-up and the move rolled back. Such a tree is mirrored instead; its
        .git is neither pushed nor merged over the target's clone, and a worktree of the same
        repository still goes through git."""
        self.target()  # the stub target has the repository (it is this machine)
        repo = self.checkout("unborn")
        self.git("checkout", "-q", "--orphan", "fresh", cwd=repo)
        (repo / "staged.txt").write_text("work\n", encoding="utf-8")
        self.git("add", "staged.txt", cwd=repo)
        self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", "HEAD"],
                                           capture_output=True).returncode, 0)
        worktree = repo / ".worktrees" / "wt"
        self.git("worktree", "add", "-q", "-b", "wtb", str(worktree), "main", cwd=repo)
        result = self.run_bash(
            f'MOVE_TO_MIRROR=("{repo}" "{worktree}")\nMOVE_TO_MERGE=("{repo}/.git")\n'
            'move_to_git_native_plan devbox\n'
            'printf "native %s\\n" "${MOVE_TO_NATIVE[@]}"\nprintf "unborn %s\\n" "${MOVE_TO_UNBORN[@]}"\n'
            'printf "merge %s\\n" ${MOVE_TO_MERGE[@]+"${MOVE_TO_MERGE[@]}"}\n'
            'printf "exclude %s\\n" "${MOVE_TO_EXCLUDE[@]}"\n'
            'move_to_git_native_push devbox || echo "PUSH FAILED: $MOVE_TO_WHY"')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("PUSH FAILED", result.stdout)
        self.assertIn(f"native {worktree}\t{repo}/.git\n", result.stdout)
        self.assertIn(f"unborn {repo}/.git\n", result.stdout)
        self.assertNotIn(str(repo), result.stdout.split("merge ")[1].split("\n")[0] + "x")
        self.assertIn(f"exclude {worktree}/.git\n", result.stdout)
        self.assertIn(f"exclude {repo}/.git\n", result.stdout)

    def test_a_tree_whose_repository_the_target_lacks_copies_its_storage(self) -> None:
        """Without a clone of the repository on the target there is nothing to push into, so rsync
        copies the tree's git storage, with the mirror: no other session works in it there."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        (self.remote / "MISSING").write_text(f"{self.src / 'repo/.git'}\n{self.src / 'other/.git'}\n", encoding="utf-8")
        self.set_pids()
        # The stub's target is this machine, so a second look finds the repositories that MISSING
        # hides from the plan. The tests with a second filesystem root cover that look.
        run = self.run_bash(f'move_to_lacked_claim() {{ :; }}\nmove_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("through git:", run.stdout)
        # The calls of the first pass that carry data: walks (no --files-from), and not the modes
        # passes (--size-only). The merge is the one that only updates.
        calls = [l for l in (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
                 if "--files-from" not in l and "--size-only" not in l]
        [merge] = [l for l in calls if "--update" in l]
        self.assertIn(f"{self.lane} sami@devbox:/", merge)
        # other is mirrored whole, its .git with it; of repo only a worktree is, so its .git is named.
        # Before it, the storage alone matches the source: what a stopped copy left goes.
        [storage] = [l for l in calls if f" {self.src / 'other/.git'} " in l]
        self.assertIn("--delete ", storage)
        self.assertNotIn(f" {self.src / 'other'} ", storage)
        [mirror] = [l for l in calls if f" {self.src / 'repo/.git'} " in l and l != storage]
        self.assertIn(f" {self.src / 'other'} ", mirror)
        self.assertNotIn("--update", mirror)
        self.assertNotIn("--delete ", mirror)
        self.assertNotIn(f"--exclude={self.src}", mirror)

    def test_a_tree_moved_through_git_keeps_its_branch_head_and_uncommitted_change(self) -> None:
        """On the target the tree is a worktree of the target's own clone, on the same branch at
        the same commit, with the change it had uncommitted. The stub's target is this machine,
        so the tree is checked where it is, after the move rebuilt its index from HEAD."""
        self.moving_session()
        head = subprocess.run(["git", "-C", str(self.worktree), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        git = lambda *a: subprocess.run(["git", "-C", str(self.worktree), *a], capture_output=True, text=True).stdout.strip()
        self.assertEqual(git("rev-parse", "HEAD"), head)
        self.assertEqual(git("symbolic-ref", "--short", "HEAD"), "wt")
        self.assertEqual(git("status", "--short"), "M file")
        refs = subprocess.run(["git", "-C", str(self.src / "repo"), "for-each-ref", "refs/agentbox-move"], capture_output=True, text=True).stdout
        self.assertEqual(refs, "")

    def test_a_move_in_flight_is_marked_active_and_unmarked_on_every_outcome(self) -> None:
        """The relauncher writes $MOVE_TO_JOBS/active/<sid> before the hang-up and removes
        it on every exit."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        active = self.root / "cache/omp/agentbox/move-to/active" / self.TO
        seen = self.root / "ACTIVE_DURING_COPY"
        # rsync, which runs after the hang-up, records the active file as it finds it.
        write_stub(self.stubs, "rsync", f'cat "{active}" >>"{seen}" 2>/dev/null || echo MISSING >>"{seen}"; printf "%s\\n" "$*" >>"$STUB_RSYNC"')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        moved = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        during = seen.read_text(encoding="utf-8")
        self.assertRegex(during, r"^pid=\d+\ntarget=devbox\nstart=\d+\n")
        self.assertFalse(active.exists())
        # Refused, before any hang-up: nothing left behind either.
        (self.cutover / "target-ready").unlink()
        refused = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(refused.returncode, 2)
        self.assertFalse(active.exists())

    def test_a_relauncher_stopped_by_a_signal_says_where_and_leaves_no_active_file(self) -> None:
        # One run for each signal the relauncher traps, each in a fixture of its own. Each run's
        # cleanups (its end_relauncher) run before the next fixture replaces its files, also
        # when the run fails.
        for i, (name, number) in enumerate((("TERM", signal.SIGTERM), ("INT", signal.SIGINT), ("HUP", signal.SIGHUP))):
            with self.subTest(signal=name):
                if i:
                    self.tearDown()
                    self.setUp()
                try:
                    self.relauncher_stopped_by(name, number)
                finally:
                    self.doCleanups()

    def relauncher_stopped_by(self, name: str, number: int) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        active = self.root / "cache/omp/agentbox/move-to/active" / self.TO
        # The pass AFTER the hang-up is the one whose backup directory carries the bare stamp;
        # every pass before it has a suffix (-before, -hold, -go). Only that one waits here.
        # The FIRST copy, before the hang-up: a signal there refuses the move with nothing hung
        # up, and that is still what a stop must do. (After the hang-up the relauncher no longer
        # stops; test_a_signal_after_the_hang_up_does_not_stop_the_relauncher covers that.)
        # `exec`: the TERM the relauncher sends its rsync reaches the sleep.
        write_stub(self.stubs, "rsync",
                   'case "$*" in *-before\\ *) ;; *) exit 0 ;; esac\n'
                   f'touch "{self.root}/IN_RSYNC"; exec sleep 60')
        changing = self.worktree / "written-during-the-hold.txt"
        self.assertEqual(self.move_to().returncode, 0)
        # What the plan run (`move --to`) left in TMPDIR; the relauncher must add nothing to it.
        before_relauncher = set(self.tmpdir.rglob("*"))
        [job] = self.jobs()
        self.set_pids()
        log = self.root / "relauncher.log"
        proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\n'
                                 f'move_to_hold() {{ printf x >"{changing}"; }}\n'
                                 f'move_to_run "{job}"'],
                                env=self.env, stdout=log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
        # A relauncher this test leaves behind runs on the real host (two of them waited in their
        # hold for an hour on 2026-11-03), so it dies with the test whatever happens here.
        self.addCleanup(self.end_relauncher, proc)
        # The first pass of the copy, which on a loaded host is minutes in, not seconds.
        for _ in range(int(self.TIMEOUT * 10)):
            if (self.root / "IN_RSYNC").exists():
                break
            time.sleep(0.1)
        self.assertTrue((self.root / "IN_RSYNC").exists(), log.read_text(encoding="utf-8"))
        self.assertTrue(active.exists())
        proc.send_signal(number)
        proc.wait(timeout=30)
        self.assert_group_ended(proc, name)
        text = log.read_text(encoding="utf-8")
        self.assertIn(f"stopped by signal {name}; state: copying to devbox, before the hang-up", text)
        self.assertNotIn("hung up after", text)
        self.assertFalse(active.exists())
        # The rsync's error file, which holds the signal line, goes with the relauncher.
        self.assertEqual([p.name for p in self.tmpdir.rglob("*") if p.is_file()
                          and "stopped by signal" in p.read_text(encoding="utf-8", errors="replace")], [])
        # Nothing else the relauncher made in its TMPDIR either: the rsync stats file and the
        # directory with merge.new, mirror.new and stamp.new. A stop by signal left both, for each
        # of TERM, INT and HUP (HOME-211 tester, at 25b90855).
        self.assertEqual(sorted(str(p.relative_to(self.tmpdir)) for p in set(self.tmpdir.rglob("*")) - before_relauncher),
                         [], f"left in the relauncher's TMPDIR after signal {name}")

    def test_a_plan_run_leaves_nothing_it_made_in_its_tmpdir(self) -> None:
        """`agentbox move --to` that prepares a job and exits 0 leaves no file it made in its
        TMPDIR: its EXIT trap (move_exit) removes the progress file (MOVE_PROGRESS_FILE). The
        move_to helper runs the real entry, cmd_move, so the test covers that trap."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(sorted(self.tmpdir.rglob("*")), [])
        planned = self.move_to()
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(sorted(str(p.relative_to(self.tmpdir)) for p in self.tmpdir.rglob("*")), [],
                         "left in the plan run's TMPDIR")

    def test_a_relauncher_stopped_before_its_error_writer_opens_leaves_no_error_file(self) -> None:
        """A signal that stops the relauncher before its error writer (tee) has opened its output
        leaves no rsync error file: the writer gets the file the relauncher opened, not its path."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        copying = self.root / "IN_RSYNC"
        tee_waiting = self.root / "TEE_WAITING"
        tee_go = self.root / "TEE_GO"
        tee_timeout = self.root / "TEE_TIMEOUT"
        write_stub(self.stubs, "rsync",
                   'case "$*" in *-before\\ *) ;; *) exit 0 ;; esac\n'
                   f'touch "{copying}"; exec sleep 60')
        self.assertEqual(self.move_to().returncode, 0)
        # Written after the plan run, so only the relauncher's tee meets it: the gate holds tee
        # until the test has seen the relauncher exit. A fixed delay let a late TERM come after
        # tee had opened its output, and then a writer given the path passed too.
        write_stub(self.stubs, "tee",
                   f'touch "{tee_waiting}"\n'
                   'for _ in {1..300}; do\n'
                   f'    [[ -e "{tee_go}" ]] && break\n'
                   '    sleep 0.1\n'
                   'done\n'
                   f'[[ -e "{tee_go}" ]] || touch "{tee_timeout}"\n'
                   'exec /usr/bin/tee "$@"')
        [job] = self.jobs()
        self.set_pids()
        log = self.root / "relauncher.log"
        with log.open("w") as out:
            proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\n'
                                     f'move_to_hold() {{ :; }}\n'
                                     f'move_to_run "{job}"'],
                                    env=self.env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(self.end_relauncher, proc)
        for _ in range(int(self.TIMEOUT * 10)):
            if copying.exists():
                break
            time.sleep(0.1)
        self.assertTrue(copying.exists(), log.read_text(encoding="utf-8"))
        for _ in range(int(self.TIMEOUT * 10)):
            if tee_waiting.exists():
                break
            time.sleep(0.1)
        self.assertTrue(tee_waiting.exists(), log.read_text(encoding="utf-8"))
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        tee_go.touch()
        self.assert_group_ended(proc, "TERM before the error writer opens")
        self.assertFalse(tee_timeout.exists(), log.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in self.tmpdir.rglob("*") if p.is_file()
                          and "stopped by signal" in p.read_text(encoding="utf-8", errors="replace")], [])
        self.assertIn("stopped by signal TERM; state: copying to devbox, before the hang-up",
                      log.read_text(encoding="utf-8"))

    def assert_group_ended(self, proc: subprocess.Popen[bytes], name: str) -> None:
        """No member of the exited relauncher's group alive within 10 s, before any cleanup; one
        line on stderr says so, since a passing subTest prints nothing."""
        start = time.monotonic()
        self.assertTrue(process_group_gone(proc, 10),
                        f"alive in the relauncher's group 10 s after it exited:\n{process_group_listing(proc.pid)}")
        print(f"signal {name}: the relauncher's group was empty {time.monotonic() - start:.1f} s after it exited",
              file=sys.stderr)

    def test_a_relauncher_stopped_while_it_sends_a_progress_notice_says_so_after_the_notice(self) -> None:
        """A signal while the progress subshell sends its notice waits for that send, which bash
        does not interrupt, and the line that the relauncher is gone comes after it: no notice
        reaches a session after that line. The envoy stub stays in its send until the TERM has
        stopped the rsync, so the signal lands during the send however late this test sends it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        log = self.root / "relauncher.log"
        sending = self.root / "IN_SEND"
        rsync_pid = self.root / "RSYNC_PID"
        write_stub(self.stubs, "rsync",
                   'case "$*" in *-before\\ *) ;; *) exit 0 ;; esac\n'
                   f'echo $$ >"{rsync_pid}"\nexec sleep 60')
        write_stub(self.stubs, "envoy",
                   f'{ENVOY_RECORD}\n'
                   f'if grep -q "your move goes on" "$STUB_ENVOY" && [[ ! -e "{sending}" ]]; then\n'
                   f'    touch "{sending}"\n'
                   f'    pid="$(cat "{rsync_pid}")"\n'
                   '    for _ in {1..300}; do\n'
                   '        kill -0 "$pid" 2>/dev/null || break\n'
                   '        sleep 0.1\n'
                   '    done\n'
                   '    if kill -0 "$pid" 2>/dev/null; then\n'
                   '        echo NOSIGNAL >>"$STUB_ENVOY"\n'
                   '    else\n'
                   '        for _ in {1..50}; do\n'
                   f'            if grep -q "The relauncher is gone" "{log}"; then\n'
                   '                echo LATE >>"$STUB_ENVOY"; break\n'
                   '            fi\n'
                   '            sleep 0.1\n'
                   '        done\n'
                   '    fi\n'
                   'fi\nexit 0')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        with log.open("w") as out:
            proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\nmove_to_hold() {{ :; }}\nmove_to_run "{job}"'],
                                    env={**self.env, "AGENTBOX_MOVE_RSYNC_TICK": "1"}, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(self.end_relauncher, proc)
        for _ in range(int(self.TIMEOUT * 10)):
            if sending.exists():
                break
            time.sleep(0.1)
        self.assertTrue(sending.exists(), log.read_text(encoding="utf-8"))
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        self.assert_group_ended(proc, "TERM during a progress notice")
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertEqual(sent.count("your move goes on"), 1, sent)
        self.assertNotIn("NOSIGNAL", sent)
        self.assertNotIn("LATE", sent)
        self.assertIn("stopped by signal TERM; state: copying to devbox, before the hang-up", log.read_text(encoding="utf-8"))

    def test_the_other_branches_are_pushed_before_the_hang_up(self) -> None:
        """LINUX-1248, 04:10Z: the push of every branch from a blob:none clone ran 3+ min after
        the hang-up. It now runs before; after the hang-up only HEAD goes."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # The stub's target is this machine, so its branches are there already: once per
        # repository, before the hang-up. Two worktrees of repo/.git (wt) and other/.git: two lines.
        lines = [l for l in run.stdout.splitlines() if "branch" in l and ".git" in l]
        self.assertEqual(len(lines), 2, run.stdout)
        self.assertTrue(all("are on devbox already" in l or "before the hang-up" in l for l in lines), lines)
        hangup = run.stdout.index("hung up after")
        self.assertLess(run.stdout.index(lines[-1]), hangup, run.stdout)

    def test_a_first_copy_runs_before_the_hang_up_and_each_pass_logs_its_cost(self) -> None:
        """LINUX-1248's copy was 3.69 GB in 178,633 files, 760 s of its downtime (2026-11-03). The
        same two rsyncs now run once before the hang-up and again after it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; '
                   'printf "Number of regular files transferred: 7\\nTotal transferred file size: 1,234 bytes\\nLiteral data: 1,000 bytes\\n"')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        before = run.stdout.index("rsync mirror before the hang-up: ")
        hangup = run.stdout.index("hung up after")
        after = run.stdout.index("rsync mirror after the hang-up: ")
        self.assertLess(before, hangup)
        self.assertLess(hangup, after)
        self.assertIn("rsync mirror before the hold", run.stdout)
        self.assertIn("rsync mirror at the go", run.stdout)
        self.assertIn("7 files transferred, 1,234 bytes transferred file size, 1,000 bytes literal data", run.stdout)

    def test_a_file_that_vanishes_while_it_is_copied_does_not_fail_the_move(self) -> None:
        """A session at work writes and removes temporary files, so a pass of the copy ends with
        rsync 24 ("some files vanished"). LANE-C's merge pass warned on
        `...packet.json_.gstmp` (2026-11-03 14:46Z). 24 is a warning: what the first pass missed
        the pass after the hang-up copies, and there a file the session no longer has is gone."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; '
                   'case "$*" in *--update*) echo \'file has vanished: "/w/x.json_.gstmp"\' >&2; exit 24;; esac; exit 0')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("1 file(s) vanished while they were copied; the move goes on (rsync exit 24)", run.stdout)
        self.assertNotIn("refused, nothing was hung up", run.stdout)
        self.assertEqual(self.move_log()[0][5], "moved")
        # Transient files are left out of both passes, so most of them never raise the warning.
        sent = (self.root / "RSYNC").read_text(encoding="utf-8")
        for pattern in ("--exclude=*.gstmp", "--exclude=.#*", "--exclude=*.tmp.*"):
            self.assertEqual(sent.count(pattern), len(sent.splitlines()),
                             f"{pattern} in every rsync of the move: {sent}")

    def test_a_long_copy_says_where_it_is_and_an_rsync_that_fails_refuses_with_a_notice(self) -> None:
        """LANE-C's pre-hang-up merge ran 76 minutes at 4 MB/s and logged nothing until it ended,
        so its owners read it as a dead move (2026-11-03). Each pass now says where it is every
        AGENTBOX_MOVE_RSYNC_TICK seconds, in the log and to each session that waits for it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; '
                   'printf "  1,048,576  37%%    4.50MB/s    0:01:23 (xfr#9, to-chk=11/20)\\r"; sleep 3')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "1"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertRegex(run.stdout, r"rsync mirror: before the hang-up for \d+s: 1,048,576 37% 4.50MB/s 0:01:23")
        self.assertIn("--info=progress2", (self.root / "RSYNC").read_text(encoding="utf-8"))
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertIn("your move goes on.", sent)
        self.assertIn(self.TO, sent)

    def test_a_copy_that_fails_before_the_hang_up_tells_the_lead_and_the_boxs_owner(self) -> None:
        """A move that stops before the hang-up leaves every session running, so none is DOWN and
        nobody watches the log. Only the sessions were told before (2026-11-03)."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; echo "rsync: connection unexpectedly closed" >&2; exit 12')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("refused, nothing was hung up", run.stdout)
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertIn("did NOT start and these sessions were not hung up", sent)
        sends, topics = envoy_targets(sent)
        # The session itself over Envoy, the box's owner in #fleet-alerts, and no Envoy role.
        self.assertEqual(topics, [], sent)
        self.assertEqual(set(sends), {self.TO}, sent)
        [post] = published(self.root)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]),
                         ("agentbox", f"agentbox/oldbox/move-refused/devbox/{self.TO}"))
        self.assertIn("did NOT start and these sessions were not hung up", notification["summary"])

    def refused_job(self) -> Path:
        """One session's move job whose first copy fails, so its move is refused before the hang-up."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        write_stub(self.stubs, "rsync", 'printf "%s\\n" "$*" >>"$STUB_RSYNC"; echo "rsync: connection unexpectedly closed" >&2; exit 12')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        return job

    def run_refused(self, job: Path, said: str) -> None:
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn(said, run.stdout)

    def test_an_ordinary_refusal_and_a_halt_the_same_day_are_two_notices(self) -> None:
        """The sink posts one line per key and UTC day, so an ordinary refusal that spent a key of
        the target alone hid that day's halt from the box's owner. A halt has a key of its own."""
        job = self.refused_job()
        self.run_refused(job, "refused, nothing was hung up")
        # Later that day the last two moves to the target have failed, so moves there are halted.
        (self.cutover / "move-log.tsv").write_text(
            "2026-11-02T10:10:00Z\ts2\tg-2\toldbox\tdevbox\tfailed: the copy to devbox\t/t2\n"
            "2026-11-02T10:20:00Z\ts4\tg-3\toldbox\tdevbox\tfailed: not resumed on devbox\t/t4\n",
            encoding="utf-8",
        )
        self.run_refused(job, "moves to devbox are halted")
        refused, halted = [post["notification"]["key"] for post in published(self.root)]
        self.assertEqual(refused, f"agentbox/oldbox/move-refused/devbox/{self.TO}")
        self.assertTrue(halted.startswith("agentbox/oldbox/move-halted/devbox"), halted)

    def test_two_sessions_whose_ids_share_their_first_eight_characters_are_two_notices(self) -> None:
        """A move's group is cut from the first eight characters of a session id, and TO and TO2
        share them (g-01a19700): a refusal keyed by the group hid the second session's refusal
        that day behind the first's."""
        job = self.refused_job()
        other = self.root / "job-of-to2.json"
        doc = json.loads(job.read_text(encoding="utf-8"))
        doc["members"][0]["sid"] = self.TO2
        other.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(doc["group"], "g-01a19700")
        self.run_refused(job, "refused, nothing was hung up")
        self.run_refused(other, "refused, nothing was hung up")
        self.assertEqual([post["notification"]["key"] for post in published(self.root)],
                         [f"agentbox/oldbox/move-refused/devbox/{self.TO}",
                          f"agentbox/oldbox/move-refused/devbox/{self.TO2}"])

    def test_a_halt_after_a_clear_the_same_day_is_a_notice_of_its_own(self) -> None:
        """`--clear-halt` ends a halt; one that starts later that day needs the box's owner again,
        so it must not share the first halt's key. While one halt lasts its key stays the same."""
        job = self.refused_job()
        log = self.cutover / "move-log.tsv"
        log.write_text(
            "2026-11-02T10:10:00Z\ts2\tg-2\toldbox\tdevbox\tfailed: the copy to devbox\t/t2\n"
            "2026-11-02T10:20:00Z\ts4\tg-3\toldbox\tdevbox\tfailed: not resumed on devbox\t/t4\n",
            encoding="utf-8",
        )
        self.run_refused(job, "moves to devbox are halted")
        self.run_refused(job, "moves to devbox are halted")
        with log.open("a", encoding="utf-8") as out:
            out.write("2026-11-02T10:30:00Z\t-\t-\toldbox\tdevbox\thalt-cleared\t-\n"
                      "2026-11-02T11:10:00Z\ts5\tg-4\toldbox\tdevbox\tfailed: the copy to devbox\t/t5\n"
                      "2026-11-02T11:20:00Z\ts6\tg-5\toldbox\tdevbox\tfailed: not resumed on devbox\t/t6\n")
        self.run_refused(job, "moves to devbox are halted")
        first, same, second = [post["notification"]["key"] for post in published(self.root)]
        self.assertNotEqual(first, second)
        self.assertEqual(first, same)
        for key in (first, second):
            self.assertTrue(key.startswith("agentbox/oldbox/move-halted/devbox/"), key)

    def test_a_both_machines_halt_after_a_clear_the_same_day_is_a_notice_of_its_own(self) -> None:
        """A session found on both machines halts every move to the target. A retry while that halt
        lasts is the same notice; once the box's owner clears it, the same session found on both
        machines again that day is a new hazard, and a key without the halt's episode hid it."""
        job = self.refused_job()
        self.set_pids(999999901)  # the session runs here
        proc = self.remote / "proc/4000000099"
        (proc / "fd").mkdir(parents=True)
        (proc / "cmdline").write_text(f"omp\0--resume\0{self.TO}\0", encoding="utf-8")
        (self.remote / "PGREP").write_text("4000000099\n", encoding="utf-8")  # and on the target
        self.run_refused(job, "one session is running on both machines")
        self.assertEqual(self.move_log()[-1][5], "both-machines")
        self.run_refused(job, f"moves to devbox are halted: session {self.TO}")
        with (self.cutover / "move-log.tsv").open("a", encoding="utf-8") as out:
            out.write("2026-11-02T10:30:00Z\t-\t-\toldbox\tdevbox\thalt-cleared\t-\n")
        self.run_refused(job, "one session is running on both machines")
        found, retry, again = [post["notification"]["key"] for post in published(self.root)]
        self.assertNotEqual(again, found)
        # The control: the retry in the same halt is the same notice.
        self.assertEqual(retry, found)
        self.assertEqual((found, again), ("agentbox/oldbox/move-halted/devbox/halt-0",
                                          "agentbox/oldbox/move-halted/devbox/halt-1"))

    def test_a_refused_move_is_keyed_by_its_condition_and_its_sessions(self) -> None:
        def key(halt: str, *sids: str, episode: str = "") -> str:
            r = self.run_bash(f'MOVE_TO_HALT="{halt}" MOVE_TO_HALT_EPISODE="{episode}"\n'
                              f'move_refused_key devbox {" ".join(sids)}')
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()

        self.assertEqual(key("", self.TO), f"move-refused/devbox/{self.TO}")
        both = key("", self.TO, self.TO2)
        self.assertTrue(both.startswith("move-refused/devbox/2-sessions-"), both)
        self.assertEqual(key("", self.TO2, self.TO), both)
        # A halt is one notice per episode, whichever way it started and whichever sessions retry.
        self.assertEqual(key("halted", self.TO, episode="2"), "move-halted/devbox/halt-2")
        self.assertEqual(key("both-machines", self.TO2, episode="2"), "move-halted/devbox/halt-2")
        self.assertEqual(key("halted", self.TO, episode="3"), "move-halted/devbox/halt-3")

    def test_the_move_log_names_the_halt_episode(self) -> None:
        self.target()
        log = self.cutover / "move-log.tsv"
        failed = ("2026-11-02T10:10:00Z\ts2\tg-2\toldbox\tdevbox\tfailed: the copy to devbox\t/t2\n"
                  "2026-11-02T10:20:00Z\ts4\tg-3\toldbox\tdevbox\tfailed: not resumed on devbox\t/t4\n")
        cleared = "2026-11-02T10:30:00Z\t-\t-\toldbox\tdevbox\thalt-cleared\t-\n"
        two_failed = "the last two moves failed (group g-2 at 2026-11-02T10:10:00Z, group g-3 at 2026-11-02T10:20:00Z)"
        for text, want in (("", ["0", ""]), (failed, ["0", two_failed]), (failed + cleared, ["1", ""]),
                           (failed + cleared + failed, ["1", two_failed])):
            with self.subTest(want=want):
                log.write_text(text, encoding="utf-8")
                r = self.run_bash("move_to_halted devbox")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.rstrip("\n").split("\t"), want)

    def test_a_moved_session_keeps_the_name_of_the_window_it_came_from(self) -> None:
        """A stream's windows are named for the stream and pilot.py counts a stream's sessions by
        that name, which `session:index.pane` does not carry. The job, the move log, the box's
        environment (AGENTBOX_MOVED_FROM_WINDOW) and the target window's @stream option hold it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        # This machine's tmux answers the window query with the stream's name.
        write_stub(self.stubs, "tmux", "\n".join([
            'case " $* " in',
            '  *" list-panes "*) cat "$STUB_TMUX" 2>/dev/null; exit 0 ;;',
            "esac",
            f'printf "%s\\n" "$*" >>"{self.local_tmux}"',
            'case " $* " in',
            '  *"#{session_name}:#{window_name}"*) printf "agents:lane-c\\n" ;;',
            '  *" display-message "*) printf "42507\\n" ;;',
            "esac",
            "exit 0",
        ]))
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.assertEqual(json.loads(job.read_text(encoding="utf-8"))["members"][0]["window"], "agents:lane-c")
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # The target: the box's environment carries it, and the window it runs in keeps it.
        started = (self.remote / "TMUX").read_text(encoding="utf-8")
        # The launcher line is in the file tmux is given, not in the tmux command (a long spec
        # was "command too long", 2026-11-03).
        [window_line] = [c for c in started.splitlines() if c.startswith("new-")]
        launcher = Path(window_line.rsplit(" ", 1)[1]).read_text(encoding="utf-8")
        self.assertIn("-e AGENTBOX_MOVED_FROM_WINDOW=agents:lane-c", launcher)
        self.assertIn("set-option -w -t", started)
        self.assertIn("@stream lane-c", started)
        self.assertEqual(self.move_log()[0][7], "agents:lane-c")

    def test_a_read_only_source_tree_arrives_twice_and_keeps_its_modes(self) -> None:
        """LANE-C freezes its verification sets (0555 directories, 0444 files, checked against
        sha256 manifests). rsync gives a directory its final mode BEFORE it fills it, so the
        0555 directory of the first pass stopped the second with "mkdir: Permission denied"
        (rsync 23, 16:19Z and 16:30Z on 2026-11-03). Real rsync here, over the stub ssh, with the
        target's root under the fixture: both passes land and the modes end as the source's."""
        self.target()
        # Real rsync on this side; on the "target" side the stub puts every absolute path under
        # one root, so the copy is observable and nothing outside the fixture is written.
        write_stub(self.stubs, "rsync", 'exec /usr/bin/rsync "$@"')
        far = self.remote / "root"
        far.mkdir()
        write_stub(self.remote / "bin", "rsync", "\n".join([
            'args=("$@")',
            'args[$(( ${#args[@]} - 1 ))]="$STUB_REMOTE/root/"',
            'exec /usr/bin/rsync "${args[@]}"',
        ]))
        frozen = self.root / "frozen"
        (frozen / "repro").mkdir(parents=True)
        (frozen / "repro" / "evidence.txt").write_text("one\n", encoding="utf-8")
        for path, mode in ((frozen / "repro" / "evidence.txt", 0o444), (frozen / "repro", 0o555), (frozen, 0o555)):
            path.chmod(mode)
        # The fixture's tearDown removes the root, so a frozen directory must be writable again
        # whatever the test does.
        def thaw() -> None:
            for p in (frozen, frozen / "repro", frozen / "repro" / "gr17"):
                if p.exists():
                    p.chmod(0o755)
        self.addCleanup(thaw)
        run = self.run_bash(f'MOVE_TO_MIRROR=("{frozen}")\nMOVE_TO_MERGE=()\nmove_to_copy devbox st1',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        there = Path(str(far) + str(frozen))
        self.assertEqual((there / "repro/evidence.txt").read_text(encoding="utf-8"), "one\n")
        self.assertEqual(oct((there / "repro").stat().st_mode)[-3:], "555")
        self.assertEqual(oct((there / "repro/evidence.txt").stat().st_mode)[-3:], "444")
        # A second pass, as every move runs one after the hang-up, with a directory and a file
        # the first lacked: the target must mkdir inside a 0555 directory of the first pass.
        (frozen / "repro").chmod(0o755)
        (frozen / "repro" / "gr17").mkdir()
        (frozen / "repro" / "gr17" / "evidence.txt").write_text("two\n", encoding="utf-8")
        (frozen / "repro" / "gr17" / "evidence.txt").chmod(0o444)
        (frozen / "repro" / "gr17").chmod(0o555)
        (frozen / "repro").chmod(0o555)
        self.addCleanup(lambda: (frozen / "repro" / "gr17").exists() and (frozen / "repro" / "gr17").chmod(0o755))
        again = self.run_bash(f'MOVE_TO_MIRROR=("{frozen}")\nMOVE_TO_MERGE=()\nmove_to_copy devbox st2',
                              {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual((there / "repro/gr17/evidence.txt").read_text(encoding="utf-8"), "two\n")
        self.assertEqual(oct((there / "repro/gr17").stat().st_mode)[-3:], "555")
        self.assertEqual(oct((there / "repro").stat().st_mode)[-3:], "555")

    def test_a_merge_pass_never_writes_over_a_newer_file_on_the_target(self) -> None:
        """A MERGE path is shared with other sessions on the target, so the copy carries
        --update. The modes pass that follows it did not: `--existing --size-only` calls two
        files of one size identical and wrote the source's older mtime over the newer target
        file, and for a file of another size it sent the source's older CONTENT. Job g-01a19e63
        rewrote another session's evidence files on sami-devbox at 02:58-03:02Z and
        03:24-03:25Z on 2026-11-04."""
        self.target()
        write_stub(self.stubs, "rsync", 'exec /usr/bin/rsync "$@"')
        far = self.remote / "root"
        far.mkdir()
        write_stub(self.remote / "bin", "rsync", "\n".join([
            'args=("$@")',
            'args[$(( ${#args[@]} - 1 ))]="$STUB_REMOTE/root/"',
            'exec /usr/bin/rsync "${args[@]}"',
        ]))
        shared = self.root / "shared-evidence"
        shared.mkdir()
        (shared / "same-size.txt").write_text("old\n", encoding="utf-8")
        (shared / "other-size.txt").write_text("old\n", encoding="utf-8")
        old = time.time() - 7200
        for name in ("same-size.txt", "other-size.txt"):
            os.utime(shared / name, (old, old))
        # What the OTHER session has on the target: both files newer, one of the same size and
        # one of another.
        there = Path(str(far) + str(shared))
        there.mkdir(parents=True)
        (there / "same-size.txt").write_text("new\n", encoding="utf-8")
        (there / "other-size.txt").write_text("a much longer newer line\n", encoding="utf-8")
        before = {p.name: (p.read_text(encoding="utf-8"), p.stat().st_mtime) for p in there.iterdir()}
        run = self.run_bash(f'MOVE_TO_MIRROR=()\nMOVE_TO_MERGE=("{shared}")\nmove_to_copy devbox st1',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        after = {p.name: (p.read_text(encoding="utf-8"), p.stat().st_mtime) for p in there.iterdir()}
        self.assertEqual(after["other-size.txt"][0], before["other-size.txt"][0],
                         "the merge wrote older content over a newer file another session owns")
        self.assertEqual(after["same-size.txt"][0], before["same-size.txt"][0])
        for name in ("same-size.txt", "other-size.txt"):
            self.assertAlmostEqual(after[name][1], before[name][1], places=0,
                                   msg=f"{name}: the modes pass set the source's older mtime")

    def test_a_path_gone_since_the_job_is_dropped_before_the_hang_up(self) -> None:
        """A move holds for the session's `agentbox move --go`, and a session at work removes a
        tree meanwhile: the librarian removed ~/src/legion-turnfix during the hold, and the native
        push failed AFTER the hang-up with "has no commit to push", rolling the group back
        (17:27:06Z, 2026-11-03). Every path is re-checked right before the hang-up."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        gone = doc["mirror"][0]
        self.set_pids()
        # The session removes it between the job and the hang-up, as a lane does during the hold.
        run = self.run_bash(f'orig_move_to_hold() {{ :; }}\nmove_to_hold() {{ rm -rf "{gone}"; }}\nmove_to_run "{job}"',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f"gone since the job: not copied: {gone}", run.stdout)
        self.assertEqual(self.move_log()[0][5], "moved")
        # Every pass AFTER the hang-up: the dropped path is in none of them.
        after = run.stdout.index("hung up after")
        for line in (self.root / "RSYNC").read_text(encoding="utf-8").splitlines():
            if "--files-from" not in line:
                continue
            self.assertNotIn(f" {gone} ", f" {line} ", "a path that is gone is in no later pass")
        self.assertLess(run.stdout.index(f"gone since the job: not copied: {gone}"), after)

    def test_only_one_relauncher_runs_for_a_session(self) -> None:
        """Two `move --to-run` for the librarian ran at once at 17:32-17:34Z on 2026-11-03: the
        first had not yet written its claim, so the stop found no pid. The relauncher takes a
        per-session lock before any check and says who holds it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        locks = self.root / "cache/omp/agentbox/move-to/locks"
        locks.mkdir(parents=True, exist_ok=True)
        lock = locks / f"{self.TO}.lock"
        lock.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn(f"another move of {self.TO} runs (pid {os.getpid()}); nothing was hung up", refused.stderr)
        self.assertFalse((self.root / "RSYNC").exists(), "the second relauncher copies nothing")
        # A lock whose holder is GONE is taken, not obeyed: a killed relauncher's children keep
        # its open file, and six moves were refused by such locks (00:37-00:40Z, 2026-11-03).
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.write_text("pid=999999999\n", encoding="utf-8")
            stale = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertIn("which is gone; taking it", stale.stdout + stale.stderr)
        self.assertNotIn("another move of", stale.stderr)
        # The lock is gone with the run that took it, so the next move of this session takes it.
        self.assertFalse([line for line in stale.stderr.splitlines() if "another move of" in line])

    def test_after_the_first_pass_only_what_changed_is_copied(self) -> None:
        """The pass after the hang-up re-walked every tree in full: 14 mirrored and 192 merged
        paths, ~49 GB, 5.8 GB read in 14 min with the librarian down (18:19-18:37Z, 2026-11-03).
        Every pass after the first sends a --files-from list of what changed since the pass
        before it, with what went since in it too, which rsync deletes on the target."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        tree = next(Path(p) for p in doc["mirror"] if Path(p).is_dir())
        gone = tree / "removed-during-the-move.txt"
        gone.write_text("old\n", encoding="utf-8")
        self.set_pids()
        # The session works while the move holds: it writes one file and removes another.
        run = self.run_bash(
            f'move_to_hold() {{ printf x >"{tree}/written-during-the-move.txt"; rm -f "{gone}"; }}\n'
            f'move_to_run "{job}"', {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        passes = [line for line in (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
                  if "--files-from" not in line and "--existing" not in line]
        # The first pass walks: the mirror of this session's own paths, the mirror of the shared
        # ones (no --delete), and the merge. Every pass after it is a delta.
        self.assertLessEqual(len(passes), 3, f"only the first pass walks everything: {passes}")
        deltas = [line for line in (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
                  if "--files-from" in line]
        self.assertTrue(deltas, "every later pass is a delta")
        for line in deltas:
            self.assertNotIn(f"{tree} ", line, "a delta names no whole tree, only its list")
        # The mirror delta deletes on the target what the session removed here.
        self.assertTrue([line for line in deltas if "--delete-missing-args" in line], deltas)
        # Three delta rounds while the session works or stops: before the hold, at the go, after
        # the hang-up.
        for label in ("before the hold", "at the go", "after the hang-up"):
            self.assertIn(label, run.stdout, run.stdout)

    def test_a_moved_session_s_services_are_stopped_on_the_machine_it_left(self) -> None:
        """omp's worker broker is parented to init and outlives the omp, so a moved session's
        services keep running on the source: the chief's six loops ran twice for five hours after
        its move (two sweeps, two ticks, two pilot schedulers, 2026-11-03). After the session is
        confirmed on the target, each service of its own and each of its scopes is stopped here,
        and whatever will not stop is said to the session and in #fleet-alerts."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        # The broker's layout: <omp run>/daemons/<broker>/daemons/<name>/meta.json.
        run = self.root / "omp-run"
        broker = run / "daemons" / "22b63d2a564ee63e"
        (broker / "daemons" / "Sweep").mkdir(parents=True)
        (broker / "daemons" / "Ticks").mkdir(parents=True)
        (broker / "daemons" / "Gone").mkdir(parents=True)
        (broker / "scope.json").write_text(json.dumps({"projectDir": str(self.lane)}), encoding="utf-8")
        for name, owner, state in (("Sweep", self.TO, "running"), ("Ticks", self.TO, "ready"),
                                   ("Gone", self.TO, "exited"), ):
            (broker / "daemons" / name / "meta.json").write_text(
                json.dumps({"daemon": {"name": name, "owner": owner, "state": state}}), encoding="utf-8")
        other = broker / "daemons" / "SomeoneElse"
        other.mkdir()
        (other / "meta.json").write_text(
            json.dumps({"daemon": {"name": "SomeoneElse", "owner": self.TO2, "state": "running"}}), encoding="utf-8")
        calls = self.root / "OMP_PS"
        write_stub(self.stubs, "omp", f'printf "%s\\n" "$*" >>"{calls}"; case "$*" in *Ticks*) exit 1 ;; esac; exit 0')
        write_stub(self.stubs, "systemctl", "\n".join([
            f'printf "%s\\n" "$*" >>"{self.root}/SYSTEMCTL"',
            'case " $* " in',
            f'  *" list-units "*) echo "run-c{self.TO}.scope loaded active running" ;;',
            "esac",
            "exit 0",
        ]))
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run_out = self.run_bash(f'move_to_run "{job}"',
                                {"AGENTBOX_MOVE_RSYNC_TICK": "0", "OMP_RUN_DIR": str(run)})
        self.assertEqual(run_out.returncode, 0, run_out.stdout + run_out.stderr)
        asked = calls.read_text(encoding="utf-8")
        self.assertIn(f"ps --dir {self.lane} stop Sweep --timeout 10", asked)
        self.assertIn(f"ps --dir {self.lane} stop Ticks --timeout 10", asked)
        self.assertNotIn("Gone", asked, "a service that has exited is not stopped again")
        self.assertNotIn("SomeoneElse", asked, "another session's service is left alone")
        self.assertIn(f"stop run-c{self.TO}.scope", (self.root / "SYSTEMCTL").read_text(encoding="utf-8"))
        self.assertIn(f"{self.TO}: service Sweep ({self.lane}) stopped here", run_out.stdout)
        self.assertIn(f"{self.TO}: service Ticks ({self.lane}) would NOT stop here", run_out.stdout)
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertIn("these background services stay on oldbox", sent)
        sends, topics = envoy_targets(sent)
        # The session itself over Envoy, the box's owner in #fleet-alerts, and no Envoy role.
        self.assertEqual(topics, [], sent)
        self.assertEqual(set(sends), {self.TO}, sent)
        [post] = published(self.root)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]),
                         ("agentbox", f"agentbox/oldbox/services-left/{self.TO}"))
        self.assertIn("these background services stay on oldbox", notification["summary"])

    def test_an_omp_is_the_session_only_when_it_holds_or_resumes_it(self) -> None:
        """A lane's prompt held another session's id, so an argv substring match hung up the wrong
        omp: CAS's lane R17Pin was hung up and CAS was resumed on the target while the real CAS
        kept running (20:57Z, 2026-11-03). An omp is a session's when it holds that session's
        transcript or its command line resumes it."""
        sid = self.TO
        other = self.TO2
        cases = [
            (f"/x/bin/omp --resume /home/sami/.omp/agent/sessions/-w/2026-11-03T00-00-00-000Z_{sid}.jsonl", "", True),
            (f"/x/bin/omp --resume {sid}", "", True),
            (f"/x/bin/omp --session={sid} -p hi", "", True),
            ("/x/bin/omp -p", f"/home/sami/.omp/agent/sessions/-w/2026-11-03T00-00-00-000Z_{sid}.jsonl", True),
            (f"/x/bin/omp -p Review the work of session {sid} and report", "", False),
            (f"/x/bin/omp --resume {other}", f"/w/2026-11-03T00-00-00-000Z_{other}.jsonl", False),
            (f"/x/bin/omp --model gpt --resume {other} --dir /mnt/nvme/{sid}-lane", "", False),
            # A subagent's transcript lives UNDER its parent's directory, so the parent's id is in
            # the path of every child: only the file's own name says whose it is. agentbox halted
            # FRAC's move for a pid that was BET-64's session in a transcript under FRAC's
            # directory (22:57Z, 2026-11-03).
            (f"/x/bin/omp --resume /home/sami/.omp/agent/sessions/-w/2026-10-14T17-14-49-559Z_{sid}/"
             f"2026-10-25T02-17-36-102Z_{other}.jsonl", "", False),
            (f"/x/bin/omp -p", f"/home/sami/.omp/agent/sessions/-w/2026-10-14T17-14-49-559Z_{sid}/"
             f"2026-10-25T02-17-36-102Z_{other}.jsonl", False),
            (f"/x/bin/omp --resume /home/sami/.omp/agent/sessions/-w/2026-10-14T17-14-49-559Z_{other}/"
             f"2026-10-25T02-17-36-102Z_{sid}.jsonl", "", True),
        ]
        for cmd, fds, expected in cases:
            result = self.run_bash(f'move_omp_is_session {sid} {shlex.quote(cmd)} {shlex.quote(fds)} && echo YES || echo NO')
            self.assertEqual(result.stdout.strip(), "YES" if expected else "NO", f"{cmd!r} {fds!r}: {result.stdout}")

    def test_a_commit_github_has_is_fetched_by_the_target_not_pushed_into_its_clone(self) -> None:
        """Pushes into sami-devbox's blob:none partial clone of oss-verify-proofs-internal-src
        (~11k packs) failed for three moves on 2026-11-03: non-fast-forward, exhausted file
        descriptors, promisor fetches. A commit the repository's GitHub origin has already is
        fetched there from origin; only a commit GitHub lacks is pushed."""
        self.target()
        repo = self.checkout("fetchme")
        self.git("worktree", "add", "-q", "-b", "w1", str(self.root / "w1"), cwd=repo)
        log = self.root / "GITLOG"
        # `git branch -r --contains` says the commit is on origin; everything else is the real git.
        write_stub(self.stubs, "git", f'echo "$*" >>"{log}"\n'
                   'case " $* " in\n'
                   '  *" branch -r --contains "*) echo "  origin/main"; exit 0 ;;\n'
                   '  *" push "*) echo "push refused" >&2; exit 1 ;;\n'
                   '  *" fetch "*" origin "*) exit 0 ;;\n'
                   'esac\nexec /usr/bin/git "$@"')
        result = self.run_bash(
            f'MOVE_TO_NATIVE=("{self.root}/w1\t{repo}/.git")\n'
            'move_to_git_native_push devbox')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        asked = log.read_text(encoding="utf-8")
        self.assertIn(f"--git-dir={repo}/.git fetch --quiet --no-write-fetch-head origin", asked)
        self.assertFalse([line for line in asked.splitlines() if " push " in f" {line} "],
                         f"a commit GitHub has is never pushed: {asked}")

    def test_the_new_box_binds_every_path_the_move_carries(self) -> None:
        """SCIENCE landed on sami-devbox with its working directory alone and none of the trees
        the move had copied (2026-11-03), so its session could not read its own work. Every
        directory a member carries and no --dir of its spec covers becomes one, except a path
        every box has anyway (a checkout under ~/src, the home paths) and a git directory."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        carried = self.root / "carried-tree"
        (carried / "work").mkdir(parents=True)
        inside = self.src / "repo"
        # The scan fills MT_ROW, MT_DIRS and MT_COPY; this test adds carried paths to the member's
        # copy list and asks for the member the relauncher's job would hold.
        result = self.run_bash(
            "move_to_scan_processes\n"
            f'MT_ROW[{self.TO}]="${{MT_ROW_OF[{self.TO}]}}"\n'
            f'MT_DIRS[{self.TO}]="{self.worktree}"\n'
            f'MT_COPY[{self.TO}]="mirror\t{carried}"$\'\\n\'"merge\t{inside}"$\'\\n\'"merge\t{self.src}/repo/.git"\n'
            f'move_to_member {self.TO} devbox')
        self.assertEqual(result.returncode, 0, result.stderr)
        spec = json.loads(result.stdout)["spec"]
        dirs = [spec[i + 1] for i, word in enumerate(spec) if word == "--dir"]
        self.assertIn(str(carried), dirs, f"a carried directory outside the box's own paths is bound: {dirs}")
        self.assertNotIn(f"{self.src}/repo/.git", dirs, "a git directory is not bound; the tree brings its storage")
        self.assertNotIn(str(inside), dirs, "a checkout every box clones for itself is not bound")

    def test_go_refuses_when_the_relauncher_that_would_hang_up_is_gone(self) -> None:
        """`--go` only removes the hold file; the relauncher does the hang-up. One started from a
        box died while it waited in the queue (LANE-E, twice on 2026-11-03), and a session that
        ran --go then waited for a hang-up that never came."""
        self.target()
        hold = self.root / "cache/omp/agentbox/move-to/hold"
        hold.mkdir(parents=True, exist_ok=True)
        (hold / self.TO).write_text("target=devbox\ndeadline=99999999999\npid=999999999\n", encoding="utf-8")
        # The hold's own heartbeat decides, never `kill -0`: a boxed session cannot see the
        # host's pids (every boxed --go answered "GONE", LANE-E 03:38Z 2026-11-04) and a
        # SIGSTOPped relauncher passes `kill -0` while it touches nothing.
        os.utime(hold / self.TO, (time.time() - 600, time.time() - 600))
        gone = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(gone.returncode, 1, gone.stdout + gone.stderr)
        self.assertIn("has not touched its hold for", gone.stderr)
        self.assertIn("agentbox move --to devbox", gone.stderr)
        # A hold the relauncher is still touching goes through, and the file is spent. The pid is
        # one no process has, to show the heartbeat alone decides.
        (hold / self.TO).write_text("target=devbox\ndeadline=99999999999\npid=999999999\n", encoding="utf-8")
        ok = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("hangs this session up within seconds", ok.stdout)
        self.assertFalse((hold / self.TO).exists())

    def test_a_mirror_into_a_tree_many_sessions_share_never_deletes(self) -> None:
        """BP's mirror of /mnt/nvme/sami/worktrees deleted 72,862 files of other sessions on the
        target, and one of /theorem/knives-ws deleted 457,862 (2026-11-03/04). A path under a
        shared root is mirrored without --delete; a session's own path still gets it."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        shared = self.home / "Code" / "personal" / "theorem"
        shared.mkdir(parents=True, exist_ok=True)
        private = self.root / "lane-private"
        private.mkdir(exist_ok=True)
        run = self.run_bash(f'MOVE_TO_MIRROR=("{shared}" "{private}")\nMOVE_TO_MERGE=()\n'
                            'move_to_copy devbox st1 "before the hang-up"',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls = (self.root / "RSYNC").read_text(encoding="utf-8").splitlines()
        deleting = [c for c in calls if "--delete " in f"{c} "]
        self.assertTrue(deleting, calls)
        for call in deleting:
            self.assertIn(str(private), call)
            self.assertNotIn(str(shared), call, "a shared tree is never mirrored with --delete")
        self.assertTrue([c for c in calls if str(shared) in c and "--delete" not in c],
                        "the shared tree is still copied, without --delete")
        self.assertIn("mirrored WITHOUT --delete", run.stdout)

    def test_another_session_s_transcript_in_the_directory_is_not_carried(self) -> None:
        """A subagent that became a session of its own keeps its transcript under its parent's
        directory. A --delete mirror of FRAC's directory removed METARQ's live 203 MB transcript
        on sami-devbox, where METARQ runs (01:54:30Z, 2026-11-04)."""
        transcript = self.moving_session()
        other = f"2026-11-03T10-00-00-000Z_{self.TO2}"
        (transcript.with_suffix("") / f"{other}.jsonl").write_text("{}\n", encoding="utf-8")
        (transcript.with_suffix("") / other).mkdir()
        (transcript.with_suffix("") / "Sub.jsonl").write_text("{}\n", encoding="utf-8")
        run = self.run_bash(f'say() {{ :; }}\nMOVE_TO_MIRROR=("{transcript.with_suffix("")}")\nMOVE_TO_EXCLUDE=()\n'
                            f'move_to_exclude_other_sessions {self.TO}\n'
                            'printf "%s\\n" ${MOVE_TO_EXCLUDE[@]+"${MOVE_TO_EXCLUDE[@]}"}')
        self.assertEqual(run.returncode, 0, run.stderr)
        excluded = run.stdout.splitlines()
        self.assertIn(str(transcript.with_suffix("") / f"{other}.jsonl"), excluded)
        self.assertIn(str(transcript.with_suffix("") / other), excluded)
        self.assertFalse([e for e in excluded if e.endswith("Sub.jsonl")],
                         "this session's own subagent transcript still goes")
        # And the session directory itself is never mirrored with --delete.
        shared = self.run_bash(f'move_path_shared "{transcript.with_suffix("")}" && echo SHARED || echo own')
        self.assertEqual(shared.stdout.strip(), "SHARED")

    def test_a_resume_leaves_out_a_dir_the_launcher_would_refuse(self) -> None:
        """R3A's rollback respawned its pane with the box's old --dir list, which held /tmp;
        `agentbox new` refused the launch and the pane sat at a shell (01:44-01:50Z, 2026-11-04).
        The first --dir is where the box works, so it is kept whatever it is."""
        self.moving_session()
        gone = self.root / "gone-since"
        run = self.run_bash(f'move_spec_usable --dir "{self.lane}" -e X=1 --dir /tmp --dir "{gone}" --dir "{self.worktree}"')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["--dir", str(self.lane), "-e", "X=1", "--dir", str(self.worktree)])
        self.assertIn("--dir /tmp is left out of this resume", run.stderr)
        first = self.run_bash('move_spec_usable --dir /tmp -e X=1')
        self.assertEqual(first.stdout.split(), ["--dir", "/tmp", "-e", "X=1"],
                         "the first --dir is the session's own working directory and is kept")

    def test_an_offloaded_transcript_travels_as_its_target_not_as_the_link(self) -> None:
        """An offloaded transcript in ~/.omp/agent/sessions is a symlink into /mnt/durable, and a
        link's own mtime never changes when its target is appended to. The delta passes listed the
        link, so they carried none of the session's new lines: 29 of 99 sessions moved on
        2026-11-03/04 landed with a transcript 500-2,000 lines short."""
        self.moving_session()
        real = self.root / "durable-store" / "offloaded.jsonl"
        real.parent.mkdir(exist_ok=True)
        real.write_text("{}\n", encoding="utf-8")
        link = self.root / "linked.jsonl"
        link.symlink_to(real)
        run = self.run_bash(
            f'MOVE_TO_DELTA_DIR="$(mktemp -d)"\n'
            f'move_to_delta_record mirror "{link}"\n'
            f'cat "$MOVE_TO_DELTA_DIR/mirror.new"\n'
            f'cp "$MOVE_TO_DELTA_DIR/mirror.new" "$MOVE_TO_DELTA_DIR/mirror.list"\n'
            f'touch -d "2 seconds ago" "$MOVE_TO_DELTA_DIR/stamp"\n'
            f'printf more >>"{real}"\n'
            f'move_to_delta_record mirror "{link}"\n'
            f'move_to_delta_files mirror "$MOVE_TO_DELTA_DIR/stamp" "{link}" >/dev/null\n'
            f'cat "$MOVE_TO_DELTA_DIR/mirror.files"')
        self.assertEqual(run.returncode, 0, run.stderr)
        # The link is selected because its TARGET changed: `find -H` follows a path named on the
        # command line, so -newer reads the target's mtime, not the link's own (which never
        # changes when the target is appended to).
        self.assertIn(str(link), run.stdout.splitlines()[-1], run.stdout)
        # And the move lists the real file as a mirror path of its own, so rsync carries bytes.
        paths = self.run_bash(f'move_to_transcript_paths "{link}"')
        self.assertIn(f"mirror\t{real}", paths.stdout, paths.stdout)

    def test_nothing_starts_on_the_target_until_each_transcript_matches(self) -> None:
        """The source omp has exited by the time the final copy runs, so its transcript is final
        here; a target copy that differs means the session would resume on a short history. It is
        copied again, and after the last try the move fails with nothing started."""
        transcript = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        # The target's sha256 answers for another file, so every try mismatches.
        # On the TARGET only (the ssh stub repoints AGENTBOX_PROC at the remote fixture), the
        # digest answers for another file, so every try mismatches.
        write_stub(self.stubs, "sha256sum",
                   'if [ "${AGENTBOX_PROC:-}" = "$STUB_REMOTE/proc" ]; then echo "deadbeef  $1"; else exec /usr/bin/sha256sum "$@"; fi')
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0", "AGENTBOX_MOVE_TRANSCRIPT_TRIES": "2"})
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("is still not the same on devbox", run.stdout)
        self.assertIn("nothing was started on devbox", run.stdout)
        self.assertNotIn("started in window", run.stdout)
        self.assertIn("rolled back", run.stdout)

    def test_the_box_started_on_the_target_never_carries_a_dir_it_refuses(self) -> None:
        """R3A's forward starts all ended as "not resumed within 300 s": its spec held --dir /tmp,
        which `agentbox new` refuses, so the launcher on the target refused the whole start. A path
        merely absent here is NOT dropped: the target decides that against its own disk."""
        self.moving_session()
        absent = self.root / "not-here"
        run = self.run_bash(f'MOVE_SPEC_KEEP_GONE=1 move_spec_usable --dir "{self.lane}" --dir /tmp --dir "{absent}"')
        self.assertEqual(run.stdout.split(), ["--dir", str(self.lane), "--dir", str(absent)])
        self.assertIn("--dir /tmp is left out", run.stderr)

    def test_a_signal_after_the_hang_up_does_not_stop_the_relauncher(self) -> None:
        """Before the hang-up a TERM refuses the move with nothing hung up. After it the sessions
        run nowhere until the relauncher finishes, so one stopped mid-start left its session down
        on both machines (03:06:44Z, 2026-11-04). From the hang-up the handler only says so."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        # The start on the target waits, so the TERM lands after the hang-up.
        log = self.root / "relauncher.log"
        proc = subprocess.Popen(
            ["bash", "-c", f'source "{AGENTBOX}"\n'
             f'orig() {{ :; }}\nmove_to_start() {{ touch "{self.root}/STARTING"; sleep 3; echo "@9"; }}\n'
             f'move_to_run "{job}"'],
            env={**self.env, "AGENTBOX_MOVE_RSYNC_TICK": "0"},
            stdout=log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(self.end_relauncher, proc)
        for _ in range(int(self.TIMEOUT * 10)):
            if (self.root / "STARTING").exists():
                break
            time.sleep(0.1)
        self.assertTrue((self.root / "STARTING").exists(), log.read_text(encoding="utf-8"))
        proc.send_signal(15)
        proc.wait(timeout=self.TIMEOUT)
        text = log.read_text(encoding="utf-8")
        self.assertIn("NOT stopping: the move finishes or rolls the group back", text)
        self.assertNotIn("The relauncher is gone", text)
        # It ran to an end that leaves the session somewhere: on the target, or back here. Never
        # stopped in the middle with the session down on both machines.
        self.assertTrue("moved:" in text or "rolled back:" in text, text)
        self.assertNotIn("DOWN:", text)

    def test_a_job_that_lists_only_a_symlink_still_carries_its_target(self) -> None:
        """A job built by another tool listed the sessions/ symlink and not its target; rsync -a
        copies a link as a link, so the target's older copy stayed and the session resumed short
        (29 of 99 sessions, 2026-11-03/04). The relauncher resolves the lists itself."""
        self.moving_session()
        real = self.root / "durable-store" / "offloaded.jsonl"
        real.parent.mkdir(exist_ok=True)
        real.write_text("{}\n", encoding="utf-8")
        link = self.root / "sessions-link.jsonl"
        link.symlink_to(real)
        inside = self.root / "tree"
        inside.mkdir()
        (inside / "file").write_text("x\n", encoding="utf-8")
        covered = self.root / "tree-link"
        covered.symlink_to(inside / "file")
        run = self.run_bash(
            f'say() {{ echo "$*"; }}\nMOVE_TO_MIRROR=("{link}" "{inside}" "{covered}")\nMOVE_TO_MERGE=()\n'
            'move_to_add_link_targets\nprintf "%s\\n" "${MOVE_TO_MIRROR[@]}"')
        self.assertEqual(run.returncode, 0, run.stderr)
        carried = run.stdout.splitlines()
        self.assertIn(str(real), carried, "the unlisted target is added")
        self.assertEqual(carried.count(str(inside / "file")), 0,
                         "a link whose target a listed tree already covers is not added again")

    def test_a_resume_spec_never_carries_a_bare_path(self) -> None:
        """`agentbox new` reads a word that is not a flag or a flag's value as a repository and
        refuses the launch ("no checkout /home/sami/src//mnt/nvme/sami/gate-briefs"): LANE-E's
        rollback pane held `--dir A B C`, its box exited at once, and the session was down on both
        machines until a person respawned it (03:57:42Z, 2026-11-04). A --dir is dropped with its
        value, and any stray word is dropped and named."""
        self.moving_session()
        keep = self.root / "keep"
        tmp_like = self.root / "x" / "tmp-like-path"
        for d in (keep, tmp_like):
            d.mkdir(parents=True)
        # --dir /tmp and a path that only LOOKS like tmp; an odd number of path words between two
        # --dir words; a trailing --dir with no value.
        run = self.run_bash(
            f'move_spec_usable --dir "{self.lane}" --dir /tmp --dir "{tmp_like}" '
            f'"{keep}" /stray/one /stray/two --dir "{keep}" -e K=v --dir')
        self.assertEqual(run.returncode, 0, run.stderr)
        words = run.stdout.split()
        self.assertEqual(words, ["--dir", str(self.lane), "--dir", str(tmp_like),
                                 "--dir", str(keep), "-e", "K=v"], run.stdout)
        # Every path in the output is the value of a --dir.
        for k, word in enumerate(words):
            if word.startswith("/"):
                self.assertEqual(words[k - 1], "--dir", f"bare path {word}: {words}")
        self.assertIn("--dir /tmp is left out", run.stderr)
        self.assertIn("/stray/one is left out of this resume: it is not a flag", run.stderr)
        self.assertIn("a --dir with no path is left out", run.stderr)
        # The same through the pane command a rollback writes.
        pane = self.run_bash(f'move_pane_command {self.TO} /t.jsonl --dir "{self.lane}" /stray/one --dir "{keep}"')
        self.assertNotIn("/stray/one", pane.stdout)
        self.assertIn(f"--dir {self.lane} --dir {keep} -- omp --resume /t.jsonl", pane.stdout)

    def test_a_dir_with_no_path_before_another_flag_never_takes_the_next_path(self) -> None:
        """LANE-E's job spec held `--dir --dir /mnt/nvme/sami/gate-briefs` three times (a hand
        edit at 00:26Z on 2026-11-04 cut three paths and left their --dir words). The parser took
        the second --dir as the first one's path and then dropped gate-briefs and midrun as bare
        words, so the session's box lacked both. A --dir followed by a flag is dropped alone."""
        self.moving_session()
        briefs = self.root / "gate-briefs"
        midrun = self.root / "midrun"
        for d in (briefs, midrun):
            d.mkdir(parents=True)
        run = self.run_bash(
            f'move_spec_usable --dir "{self.lane}" --dir --dir "{briefs}" '
            f'--dir -e K=v --dir --dir "{midrun}"')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["--dir", str(self.lane), "--dir", str(briefs),
                                              "-e", "K=v", "--dir", str(midrun)], run.stderr)
        self.assertEqual(run.stderr.count("a --dir with no path is left out"), 3, run.stderr)
        self.assertNotIn("not a flag", run.stderr)

    def test_a_rolled_back_session_is_told_it_rolled_back_and_where_it_is(self) -> None:
        """S3 was told "the move is done: this session was resumed in its agent box" at 03:57:58Z
        on 2026-11-04 by a ROLLBACK, which had resumed it on the machine it started on. The
        notice names the machine, and a rollback says it rolled back."""
        self.moving_session()
        # The waker fills in the machine it runs on.
        self.assertIn("%HOST%", self.run_bash('printf %s "$MOVE_WAKE_NOTICE"').stdout)
        # A rollback hands its own notice to the pane command, which passes it to the waker.
        pane = self.run_bash(f'MOVE_PANE_WAKE_NOTICE="rolled back still on oldbox" '
                             f'move_pane_command {self.TO} /t.jsonl --dir "{self.lane}"')
        self.assertEqual(pane.returncode, 0, pane.stderr)
        self.assertIn(f"move --wake {self.TO} " + r"rolled\ back\ still\ on\ oldbox </dev/null", pane.stdout)
        # Without one, the waker's own notice (with the host) is used.
        plain = self.run_bash(f'move_pane_command {self.TO} /t.jsonl --dir "{self.lane}"')
        self.assertIn(f"move --wake {self.TO} </dev/null", plain.stdout)
        # And a real rollback writes "ROLLED BACK" with this machine's name into the pane.
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        # A start that never opens a window on the target, so the group is rolled back AFTER the
        # hang-up and each member is resumed here.
        run = self.run_bash(f'move_to_start() {{ return 1; }}\nmove_to_run "{job}"',
                            {"AGENTBOX_MOVE_RSYNC_TICK": "0", "AGENTBOX_MOVE_RETRY_WAIT": "0"})
        self.assertIn("rolled back", run.stdout, run.stdout[-1500:])
        panes = list((self.root / "cache/omp/agentbox/move-to/panes").glob("*.sh"))
        respawned = (self.local_tmux.read_text(encoding="utf-8") if self.local_tmux.exists() else "")
        written = " ".join(p.read_text(encoding="utf-8") for p in panes) + respawned
        self.assertTrue(panes or "respawn-pane" in respawned, "the rollback respawned no pane")
        self.assertIn("ROLLED\\ BACK", written, written[:2000])
        self.assertIn("oldbox", written)
        self.assertNotIn("the\\ move\\ is\\ done", written)

    def test_a_path_that_lives_only_in_this_box_refuses_the_move(self) -> None:
        """A box's own layer and its disk image are not host paths: /var/tmp and the rest of the
        box's filesystem die with the container and reach no other machine. SPEC-skills' move
        carried /var/tmp/sc-head and sc-ablate and lost both (2026-11-04). The test is the device:
        a bind of a host path has its own, a box-only path shares the device of `/`."""
        # The script's own read of the device of `/`, not the fixture's stand-in.
        del self.env["AGENTBOX_ROOT_DEV"]
        self.moving_session()
        own = self.root / "box-only"
        own.mkdir()
        run = self.run_bash(f'MOVE_TO_MIRROR=("{own}")\nMOVE_TO_MERGE=()\nmove_to_box_only_paths')
        same_device = Path("/").stat().st_dev == own.stat().st_dev
        if same_device:
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn("live in THIS BOX only", run.stderr)
            self.assertIn(str(own), run.stderr)
            self.assertIn("Nothing was hung up", run.stderr)
        else:
            # The fixture root is on another filesystem here, which is the passing case.
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # A path on a device of its own is never refused, whatever the box holds.
        root_only = self.run_bash('MOVE_TO_MIRROR=(/proc/self)\nMOVE_TO_MERGE=()\nmove_to_box_only_paths')
        self.assertEqual(root_only.returncode, 0, root_only.stderr)

    def test_a_tree_that_stops_going_through_git_is_copied_whole(self) -> None:
        """A tree whose HEAD no longer resolves at the hang-up becomes a plain copy, but no pass
        has carried it: every pass after the first sends only what changed since the one before,
        so the target would get the few files written since the move began and nothing else
        (item 49, 2026-11-04)."""
        self.moving_session()
        tree = self.root / "late-plain"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "old.txt").write_text("written long ago\n", encoding="utf-8")
        os.utime(tree / "sub" / "old.txt", (1000, 1000))
        # The stamp is NEWER than every file, so nothing has "changed": the only reason this
        # tree's files travel is that no pass has carried it.
        run = self.run_bash(
            f'say() {{ :; }}\nMOVE_TO_DELTA_DIR="$(mktemp -d)"\nMOVE_TO_DELTA_FULL=("{tree}")\n'
            f'touch "$MOVE_TO_DELTA_DIR/stamp"\n'
            f'move_to_delta_record mirror "{tree}"\ncp "$MOVE_TO_DELTA_DIR/mirror.new" "$MOVE_TO_DELTA_DIR/mirror.list"\n'
            f'move_to_delta_files mirror "$MOVE_TO_DELTA_DIR/stamp" "{tree}" >/dev/null\n'
            f'cat "$MOVE_TO_DELTA_DIR/mirror.files"')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(str(tree / "sub" / "old.txt"), run.stdout,
                      "a file older than the stamp still goes, because this tree was never copied")
        # A tree that is NOT in that list keeps the normal delta: only what changed.
        other = self.run_bash(
            f'say() {{ :; }}\nMOVE_TO_DELTA_DIR="$(mktemp -d)"\nMOVE_TO_DELTA_FULL=()\n'
            f'touch "$MOVE_TO_DELTA_DIR/stamp"\n'
            f'move_to_delta_record mirror "{tree}"\ncp "$MOVE_TO_DELTA_DIR/mirror.new" "$MOVE_TO_DELTA_DIR/mirror.list"\n'
            f'move_to_delta_files mirror "$MOVE_TO_DELTA_DIR/stamp" "{tree}" >/dev/null || true\n'
            f'cat "$MOVE_TO_DELTA_DIR/mirror.files" 2>/dev/null')
        self.assertNotIn(str(tree / "sub" / "old.txt"), other.stdout)

    def test_a_git_tree_that_loses_its_commits_during_the_move_leaves_the_target_s_storage(self) -> None:
        """Its files go, as for a tree that had no commit from the start. The target's .git holds other
        sessions' branches, and a linked tree's pointer names its registration there, not here."""
        for linked in (False, True):
            with self.subTest(linked=linked):
                if linked:
                    self.tearDown()
                    self.setUp()
                repo, there = self.native_clone_fixture()
                self.shared_clone(there)
                tree, far = repo, there
                if linked:
                    tree, far = repo / "linked", there / "linked"
                    self.git("worktree", "add", "-q", "-b", "linked", str(tree), cwd=repo)
                    (there / "other").mkdir()
                    self.git("worktree", "add", "-q", "-b", "theirs", str(there / "other/linked"), cwd=there)
                there_before = self.root / "there-before"
                moved = self.native_clone_run(tree, "\n".join([
                    f'cat "{far}/.git" "{there}/.git/config" >"{there_before}" 2>/dev/null || true',
                    f'/usr/bin/git -C "{tree}" switch -q --orphan unborn; echo late >"{tree}/late"',
                    f'/usr/bin/git -C "{repo}" config agentbox.test source; echo x >"{repo}/.git/only-here"',
                    'move_to_drop_gone; move_to_copy devbox go && ' + self.FINAL]))
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                self.assertEqual((far / "late").read_text(encoding="utf-8"), "late\n")
                self.assertFalse((there / ".git/only-here").exists())
                now = ((far / ".git").read_text(encoding="utf-8") if linked else "") + (there / ".git/config").read_text(encoding="utf-8")
                self.assertEqual(now, there_before.read_text(encoding="utf-8"))
                self.assertIn(f"{tree} has no commit to push any more", moved.stdout)

    def test_a_tree_that_gets_its_first_commit_during_the_move_brings_it(self) -> None:
        repo, there = self.native_clone_fixture()
        self.git("checkout", "-q", "--orphan", "first", cwd=repo)
        self.shared_clone(there)
        theirs = self.target_commit(there)
        moved = self.native_clone_run(repo, "\n".join([
            f'/usr/bin/git -C "{repo}" -c user.name=t -c user.email=t@example.com commit -qam first',
            'move_to_drop_gone; move_to_copy devbox go && ' + self.FINAL]))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git_out(there, "rev-parse", "HEAD"), self.git_out(repo, "rev-parse", "HEAD"))
        self.assertEqual(self.git_out(there, "symbolic-ref", "--short", "HEAD"), "first")
        self.assertEqual(self.git_out(there, "status", "--porcelain"), "")
        self.assertEqual(self.git_out(there, "rev-parse", "main"), theirs, "the target's own branch moved")

    def test_a_later_pass_whose_list_fails_does_not_pass_for_one_with_no_change(self) -> None:
        """Nor for one after everything went: what is not on a pass's list is deleted on the target."""
        for tool, call in (("awk", 1), ("awk", 2), ("sort", 1), ("sort", 2), ("comm", 1), ("mv", 1), ("mv", 3)):
            with self.subTest(tool=tool, call=call):
                self.tearDown()
                self.setUp()
                repo, there = self.native_clone_fixture()
                calls = self.root / "CALLS"
                write_stub(self.stubs, tool, "\n".join([
                    f'if [ -e "{calls}" ]; then echo >>"{calls}"; [ "$(wc -l <"{calls}")" != {call} ] || exit 1; fi',
                    f'exec /usr/bin/{tool} "$@"']))
                moved = self.native_clone_run(repo, "; ".join([
                    f'echo late >"{repo}/late"', f': >"{calls}"', 'move_to_copy devbox final after || echo COPY FAILED',
                    f'rm "{calls}"', 'move_to_copy devbox again && echo AGAIN\n']))
                self.assertIn("COPY FAILED", moved.stdout, moved.stderr)
                self.assertNotIn("nothing changed since the last pass", moved.stdout)
                self.assertIn("AGAIN", moved.stdout, moved.stderr)
                self.assertEqual((there / "late").read_text(encoding="utf-8"), "late\n")
                self.assertTrue((there / "file").exists())

    def test_go_before_the_hold_says_the_move_is_running_not_that_none_exists(self) -> None:
        """A move can be running and not at its hold yet: waiting for a flight slot, cloning, or
        in a first copy that is hours for a big tree. Telling such a session "run move --to
        first" sends it to ask for a second move of itself (item 42, 2026-11-04)."""
        self.target()
        active = self.root / "cache/omp/agentbox/move-to/active"
        active.mkdir(parents=True, exist_ok=True)
        (active / self.TO).write_text(
            f"pid=1\ntarget=devbox\nstart={int(time.time()) - 900}\njob=/x/j.json\n", encoding="utf-8")
        running = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(running.returncode, 1, running.stdout + running.stderr)
        self.assertRegex(running.stderr, r"is RUNNING \(started 9\d\ds ago\) and has not reached its hold yet")
        self.assertIn("--go is not needed yet", running.stderr)
        self.assertNotIn("run `agentbox move --to", running.stderr)
        (active / self.TO).unlink()
        # A job a box left in the QUEUE for the host to start reads as queued, not as "no move".
        # Only the queue counts: a finished move's job file stays in the jobs directory, and
        # reading those would call every ended move queued.
        jobs = self.root / "cache/omp/agentbox/move-to"
        (jobs / "g-old-and-done.json").write_text(
            json.dumps({"to": "devbox", "members": [{"sid": self.TO}]}), encoding="utf-8")
        ended = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertIn("run `agentbox move --to <machine>` first", ended.stderr)
        (jobs / "queue").mkdir(parents=True, exist_ok=True)
        (jobs / "queue" / "g-queued.json").write_text(
            json.dumps({"to": "devbox", "members": [{"sid": self.TO}]}), encoding="utf-8")
        queued = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(queued.returncode, 1, queued.stdout + queued.stderr)
        self.assertIn("is QUEUED", queued.stderr)
        # With neither, the old message stands.
        (jobs / "queue" / "g-queued.json").unlink()
        none = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertIn("run `agentbox move --to <machine>` first", none.stderr)

    def test_git_storage_the_target_already_has_is_not_copied(self) -> None:
        """INFRA-1018, 2026-11-03: --leave of ~/src/machcsl-riscv sent its 8.96 GB object store to a
        target that had the clone. A merged common dir whose objects the target has is dropped
        from the copy, with the store its objects link to."""
        self.target()
        repo = self.checkout("held")
        store = self.root / "objects-elsewhere"
        shutil.move(str(repo / ".git" / "objects"), str(store))
        os.symlink(store, repo / ".git" / "objects")
        plan = (f'MOVE_TO_MIRROR=()\nMOVE_TO_MERGE=("{repo}/.git" "{store}" "{self.root}/lane")\n'
                'move_to_git_native_plan devbox\nprintf "merge %s\\n" "${MOVE_TO_MERGE[@]}"')
        (self.root / "lane").mkdir()
        held = self.run_bash(plan)
        self.assertEqual(held.stdout.splitlines(), [f"merge {self.root}/lane"], held.stderr)
        # The store merged on its own, without its checkout's .git (PROCS, 06:53Z): it counts as
        # the checkout under $SRC whose .git/objects resolves to it.
        alone = self.run_bash(f'MOVE_TO_MIRROR=()\nMOVE_TO_MERGE=("{store}" "{self.root}/lane")\n'
                              'move_to_git_native_plan devbox\nprintf "merge %s\\n" "${MOVE_TO_MERGE[@]}"')
        self.assertEqual(alone.stdout.splitlines(), [f"merge {self.root}/lane"], alone.stderr)
        # A repository the target lacks is no other session's there: it is mirrored. With no answer
        # from the target it stays in the merge, which deletes nothing.
        plan += '\nprintf "mirror %s\\n" ${MOVE_TO_MIRROR[@]+"${MOVE_TO_MIRROR[@]}"}'
        for answer, kind in ((1, "mirror"), (255, "merge")):
            with self.subTest(answer=answer):
                lacked = self.run_bash(f'move_remote() {{ return {answer}; }}\n' + plan)
                self.assertEqual(sorted(line for line in lacked.stdout.splitlines() if line != "mirror "),
                                 sorted([f"{kind} {repo}/.git", f"merge {store}", f"merge {self.root}/lane"]))

    def test_a_member_resumes_in_its_transcript_header_s_cwd_not_the_shell_s(self) -> None:
        """omp adopts the transcript header's cwd on every resume. LINUX-1248's box worked in its
        worktree while omp went back to the header's ~/src/machcsl-riscv (2026-11-03)."""
        transcript = self.moving_session()
        header_cwd = self.src / "repo"
        transcript.write_text(json.dumps({"type": "session", "id": self.TO, "cwd": str(header_cwd)}) + "\n", encoding="utf-8")
        self.target()
        env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
               "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81"}
        moved = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\ncd "{self.lane}"\ncmd_move_to --to devbox --accept-orphans', env)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        self.assertEqual(json.loads(job.read_text(encoding="utf-8"))["members"][0]["cwd"], str(header_cwd))

    def test_cwd_re_roots_the_transcript_on_the_target_with_one_file_for_the_id(self) -> None:
        """--cwd: the transcript moves to that directory's bucket with omp's own pack and unpack,
        which rewrite the header and remove the copy in the old bucket; the subagents' transcripts,
        which pack does not carry, are put back beside the new file. The stub omp does what omp
        does to the file."""
        self.target()
        old = self.home / ".omp/agent/sessions/-old" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        old.with_suffix("").mkdir(parents=True)
        old.write_text(json.dumps({"type": "session", "id": self.TO, "cwd": "/old"}) + "\n", encoding="utf-8")
        (old.with_suffix("") / "Sub.jsonl").write_text("{}\n", encoding="utf-8")
        new_cwd = self.root / "newcwd"
        new_cwd.mkdir()
        sessions = self.home / ".omp/agent/sessions"
        write_stub(self.remote / "bin", "omp", "\n".join([
            'case "$2" in',
            '  pack) printf "%s" "$3" >"$4" ;;',
            '  unpack) src="$(cat "$3")"; d="$5"; b="' + str(sessions) + '/-$(echo "$d" | tr / -)"; mkdir -p "$b"; '
            'new="$b/$(basename "$src")"; jq -c --arg c "$d" ".cwd = \\$c" "$src" >"$new"; rm -f "$src"; rm -rf "${src%.jsonl}"; '
            'echo "Replaced the local copy"; echo "$new" ;;',
            'esac']))
        result = self.run_bash(f'move_to_reroot devbox "{old}" "{new_cwd}"')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        new = Path(result.stdout.strip().splitlines()[-1])
        self.assertNotEqual(new, old)
        self.assertEqual(json.loads(new.read_text(encoding="utf-8"))["cwd"], str(new_cwd))
        self.assertTrue((new.with_suffix("") / "Sub.jsonl").exists())
        self.assertFalse(old.exists())
        self.assertEqual(len(list(sessions.glob(f"*/*_{self.TO}.jsonl"))), 1)

    def test_an_archived_transcript_is_found_through_its_open_file(self) -> None:
        """SPEEDCOACH's 01a16c67 (2026-11-03): its transcript is open at its target under
        /mnt/durable/<user>/omp-sessions-moved, a path with no `sessions/` part."""
        archived = self.root / "durable" / "omp-sessions-moved" / "-lane" / f"2026-11-01T09-00-00-000Z_{self.TO}.jsonl"
        archived.parent.mkdir(parents=True)
        archived.write_text("{}\n", encoding="utf-8")
        self.make_proc(999999993, ppid=1, cwd=self.root, writes=(archived,))
        found = self.run_bash(f"move_transcript 999999993 {self.TO}")
        self.assertEqual(found.stdout.strip(), str(archived), found.stderr)

    def test_a_dry_run_prints_progress_each_second_and_gives_up_at_its_bound(self) -> None:
        """Two leads' dry runs printed nothing for 600 and 900 s (2026-11-03). A line a second
        names the step, and past AGENTBOX_MOVE_SCAN_LIMIT the command gives up and says where."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.env["AGENTBOX_MOVE_SCAN_LIMIT"] = "3"
        slow = self.run_bash('move_own_omp() { echo 999999901; }\n'
                             'eval "orig_$(declare -f move_to_find_group)"\n'
                             'move_to_find_group() { sleep 30; orig_move_to_find_group "$@"; }\n'
                             'cmd_move --to devbox --dry-run --accept-orphans')
        self.assertNotEqual(slow.returncode, 0)
        # The step it names is whichever one the bound caught, which under load may be an
        # earlier one than the group; what matters is a line a second and a named step.
        self.assertRegex(slow.stderr, r"agentbox: \d+s: \S")
        self.assertRegex(slow.stderr, r"move --to gave up after \d+s \(AGENTBOX_MOVE_SCAN_LIMIT\) in: \S")
        self.assertNotIn("no message of its own", slow.stderr)

    def test_branches_are_pushed_once_per_repository(self) -> None:
        """S3, 2026-11-03: 50 worktrees each pushed every branch of the same repository, 40 min
        before its hang-up. Two worktrees of one repository make one push of the branches the
        target lacks."""
        self.target()
        repo = self.checkout("onerepo")
        for name in ("w1", "w2"):
            self.git("worktree", "add", "-q", "-b", name, str(self.root / name), cwd=repo)
        (self.remote / "MISSING").write_text("", encoding="utf-8")
        log = self.root / "GITLOG"
        write_stub(self.stubs, "git", f'echo "$*" >>"{log}"\n'
                   'case " $* " in *" ls-remote "*) exit 0 ;; *" push "*) exit 0 ;; esac\nexec /usr/bin/git "$@"')
        result = self.run_bash(
            f'MOVE_TO_NATIVE=("{self.root}/w1\t{repo}/.git" "{self.root}/w2\t{repo}/.git")\n'
            'move_to_git_native_prepush devbox')
        self.assertEqual(result.returncode, 0, result.stderr)
        pushes = [l for l in log.read_text(encoding="utf-8").splitlines() if " push " in f" {l} "]
        self.assertEqual(len(pushes), 1, pushes)
        self.assertIn("refs/heads/w1:refs/heads/w1", pushes[0])
        self.assertIn("refs/heads/w2:refs/heads/w2", pushes[0])
        # Only the two branches these worktrees have checked out: the repository's other branches
        # belong to other sessions and other machines, and pushing them all took 55+ min of two
        # moves of oss-verify-proofs-internal-src (17:05-18:05Z, 2026-11-03).
        self.assertNotIn("refs/heads/main", pushes[0], pushes[0])
        self.assertIn(f"pushed 2 branch(es) of {repo}/.git before the hang-up", result.stdout)
        # And a second move of the same repository to the same target within the hour makes none.
        again = self.run_bash(
            f'MOVE_TO_NATIVE=("{self.root}/w1\t{repo}/.git")\n'
            'move_to_git_native_prepush devbox')
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("less than 60 min ago (another move); not pushed again", again.stdout)
        self.assertEqual(len([l for l in log.read_text(encoding="utf-8").splitlines()
                              if " push " in f" {l} "]), 1)

    def test_a_move_holds_before_the_hang_up_until_the_session_runs_go(self) -> None:
        """S3 restarted its 14 lanes during a 66-minute first copy (2026-11-03). The relauncher now
        holds after everything before the hang-up, tells the session, and hangs up only after the
        session's own `agentbox move --go`."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.env["AGENTBOX_MOVE_HOLD_WAIT"] = "120"
        self.env["AGENTBOX_MOVE_POLL"] = "1"
        held = self.move_to()
        self.assertIn("run `agentbox move --go` at your safe point", held.stdout)
        [job] = self.jobs()
        self.set_pids()
        log = self.root / "relauncher.log"
        proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\nmove_to_run "{job}"'],
                                env=self.env, stdout=log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(self.end_relauncher, proc)
        hold = self.root / "cache/omp/agentbox/move-to/hold" / self.TO
        for _ in range(1200):
            if hold.exists():
                break
            time.sleep(0.1)
        self.assertTrue(hold.exists(), log.read_text(encoding="utf-8"))
        time.sleep(2)
        self.assertNotIn("hung up after", log.read_text(encoding="utf-8"))
        self.assertIn("ready to hang you up", (self.root / "STUB_ENVOY").read_text(encoding="utf-8"))
        go = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(go.returncode, 0, go.stderr)
        self.assertIn("hangs this session up within seconds", go.stdout)
        self.assertEqual(proc.wait(timeout=600), 0, log.read_text(encoding="utf-8"))
        text = log.read_text(encoding="utf-8")
        self.assertLess(text.index("ran `agentbox move --go`"), text.index("hung up after"))
        self.assertIn("moved:", text)

    def test_a_hold_that_gets_no_go_refuses_with_nothing_hung_up(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        self.env["AGENTBOX_MOVE_HOLD_WAIT"] = "2"
        self.env["AGENTBOX_MOVE_POLL"] = "1"
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("refused, nothing was hung up: no `agentbox move --go` from", run.stdout)
        self.assertNotIn("hung up after", run.stdout)
        self.assertFalse((self.root / "cache/omp/agentbox/move-to/hold" / self.TO).exists())
        self.assertFalse((self.root / "cache/omp/agentbox/move-to/active" / self.TO).exists())
        # Nothing was moved, so the move log counts no failed attempt toward a halt.
        self.assertFalse(any("refused" in line[5] for line in self.move_log()), self.move_log())
        no_hold = self.run_bash("cmd_move --go", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(no_hold.returncode, 1)
        self.assertIn("is waiting for --go", no_hold.stderr)

    def test_an_inferred_directory_over_the_limit_is_not_copied_unless_named(self) -> None:
        """PROCS, 2026-11-03 07:09Z: its copy held all of /mnt/nvme/sami/wt, 323 GB of every
        session's worktrees, for one file and one worktree of its own there. An inferred directory
        in no git tree over the limit leaves the copy and is listed; a named one stays. The gate
        and the lists are tested as functions, so the test takes the same seconds at any load."""
        big = self.root / "wt"
        big.mkdir()
        (big / "big.bin").write_bytes(b"x" * (1 << 20))
        small = self.root / "lane-small"
        small.mkdir()
        (small / "f").write_text("x", encoding="utf-8")
        tree = self.checkout("kept")
        script = (f'MOVE_TO_MIRROR=("{tree}")\nMOVE_TO_MERGE=("{big}" "{small}")\nMOVE_TO_MKDIR=()\n'
                  'move_to_gate {asked}\n'
                  f'move_to_print_lists devbox "$(printf \'%s\\t%s\\n\' /proc/1/cwd "{big}" /proc/1/cwd "{tree}" | move_to_not_carried)"')
        env = {"AGENTBOX_MOVE_GATE_BYTES": "100000"}
        listed = self.run_bash(script.replace("{asked}", ""), env)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("WOULD COPY, NOT ASKED FOR", listed.stdout)
        self.assertIn(f"  {big} (", listed.stdout)
        self.assertIn(f"  mirror  {tree}\n", listed.stdout)
        self.assertIn(f"  merge   {small}\n", listed.stdout)
        self.assertNotIn(f"  merge   {big}\n", listed.stdout)
        self.assertIn(f"\n  {big}\n", listed.stdout.split("NOT CARRIED")[1])
        self.assertNotIn(str(tree), listed.stdout.split("NOT CARRIED")[1])
        named = self.run_bash(script.replace("{asked}", f'"{big}"'), env)
        self.assertIn(f"  merge   {big}\n", named.stdout)
        self.assertNotIn("WOULD COPY, NOT ASKED FOR", named.stdout)

    def test_a_relauncher_waits_while_two_other_moves_are_in_flight(self) -> None:
        """~35 sessions move themselves tonight: at most two moves run at once from a host. The
        wait is tested as a function, on claims held by processes the test ends itself once the
        wait is seen, so it takes the same steps at any load."""
        active = self.root / "cache/omp/agentbox/move-to/active"
        active.mkdir(parents=True)
        holders = [subprocess.Popen(["sleep", "600"]) for _ in range(2)]
        self.addCleanup(lambda: [h.kill() for h in holders])
        for k, h in enumerate(holders):
            (active / f"01a1aaaa-0000-7000-8000-00000000000{k}").write_text(
                f"pid={h.pid}\ntarget=devbox\nstart=0\njob=/x/g-other{k}-20261103T070000Z-1.json\n", encoding="utf-8")
        # A claim of the mover's own group never counts.
        (active / "01a1aaaa-0000-7000-8000-000000000009").write_text(
            f"pid={os.getpid()}\ntarget=devbox\nstart=0\njob=/x/g-mine-20261103T070000Z-1.json\n", encoding="utf-8")
        proc = subprocess.Popen(["bash", "-c", f'source "{AGENTBOX}"\nsay() {{ echo "$*"; }}\nmove_to_wait_flight g-mine\necho DONE'],
                                env={**self.env, "AGENTBOX_MOVE_FLIGHT_POLL": "0.2", "XDG_CACHE_HOME": str(self.root / "cache")},
                                stdout=subprocess.PIPE, text=True)
        assert proc.stdout is not None
        first = proc.stdout.readline()
        self.assertIn("waiting: 2 moves in flight:", first)
        self.assertIn("g-other0", first)
        self.assertNotIn("g-mine", first)
        holders[0].kill()
        holders[0].wait()
        rest = proc.communicate(timeout=600)[0]
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(rest.strip(), "DONE")

    def test_a_gone_pane_is_not_retried_and_a_session_left_down_is_alerted(self) -> None:
        """R3A, 2026-11-03: its rollback retried a gone pane 40 times over 10 minutes, never took
        the new-window path, logged "rolled back … resume here" while the session was down, and
        alerted nobody. A pane its server does not have is not retried; a member that did not come
        back is logged DOWN and the session and the lead are told, and #fleet-alerts."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=False)
        lead = "01a1aaaa-0000-7000-8000-00000000a001"
        self.env["AGENTBOX_MOVE_LEAD"] = lead
        # The real budget, to show a gone pane is tried once and not 40 times.
        self.env["AGENTBOX_RESPAWN_TRIES"] = "40"
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        # Its pane is gone from the server, and no window can be opened either.
        tries = self.root / "RESPAWN_TRIES"
        write_stub(self.stubs, "tmux", "\n".join([
            'case " $* " in',
            '  *" list-panes "*) cat "$STUB_TMUX" 2>/dev/null; exit 0 ;;',
            f'  *" respawn-pane "*) echo "$*" >>"{tries}"; echo "no such pane: %81" >&2; exit 1 ;;',
            '  *" new-window "*) echo "no window" >&2; exit 1 ;;',
            '  *" display-message "*) printf "42507\\n" ;;',
            "esac",
            f'printf "%s\\n" "$*" >>"{self.local_tmux}"',
            "exit 0",
        ]))
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(tries.read_text(encoding="utf-8").splitlines()), 1, tries.read_text(encoding="utf-8"))
        self.assertIn("is gone from its server; not retried", run.stdout)
        self.assertIn(f"{self.TO}: DOWN: pane %81 would not respawn", run.stdout)
        self.assertIn("NOT rolled back, DOWN:", run.stdout)
        self.assertNotIn("rolled back: ", run.stdout)
        [line] = self.move_log()
        self.assertTrue(line[5].startswith("DOWN after failed:"), line)
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8")
        self.assertIn("the session is DOWN on", sent)
        sends, topics = envoy_targets(sent)
        # The session and the lead the job names over Envoy, the box's owner in #fleet-alerts, and
        # no Envoy role.
        self.assertEqual(topics, [], sent)
        self.assertEqual(set(sends), {self.TO, lead}, sent)
        [post] = published(self.root)
        notification = post["notification"]
        self.assertEqual((notification["program"], notification["key"]),
                         ("agentbox", f"agentbox/oldbox/move-down/{self.TO}"))
        self.assertIn("the session is DOWN on", notification["summary"])

    def test_a_rollback_cancels_the_target_s_pending_box_start(self) -> None:
        """PUB and PEER, 2026-11-03: a rollback killed the target's windows, and four `agentbox
        new` launchers waited behind a stuck umount until a person ended them. The rollback now
        kills each launcher's process group, removes a box it made, and refuses to resume the
        session here while one will not die."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=False)
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        # The launcher the start left behind on the target, and the box it made.
        starting = self.cutover / "starting"
        starting.mkdir(parents=True, exist_ok=True)
        launcher = subprocess.Popen(["sleep", "600"], start_new_session=True)
        self.addCleanup(launcher.kill)
        (starting / self.TO).write_text(f"pid={launcher.pid}\nbox=agentbox-stuck\nwindow=%7\n", encoding="utf-8")
        docker = self.root / "DOCKER"
        # The box whose command names the session and the box the launcher recorded are two
        # names, so each of the two removals is seen on its own (one name for both let either one
        # lose its `-v` unseen).
        write_stub(self.stubs, "docker", f'echo "$*" >>"{docker}"; case "$1" in ps) echo agentbox-made ;; inspect) echo "[\\"omp\\",\\"--resume\\",\\"{self.TO}\\"]" ;; esac; exit 0')
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(launcher.poll(), -15, "the launcher was not ended")
        removals = [line for line in docker.read_text(encoding="utf-8").splitlines() if line.startswith("rm ")]
        self.assertEqual({line.split()[-1] for line in removals}, {"agentbox-made", "agentbox-stuck"}, removals)
        self.assertEqual([line for line in removals if not line.startswith("rm -fv ")], [], "each removal takes the volume")
        self.assertFalse((starting / self.TO).exists())
        self.assertIn("rolled back:", run.stdout)

    def test_a_pending_box_start_that_will_not_die_stops_the_rollback(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=False)
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        starting = self.cutover / "starting"
        starting.mkdir(parents=True, exist_ok=True)
        # The target stops answering while the rollback tries to cancel the start.
        (starting / self.TO).write_text("pid=999999999\nbox=\nwindow=%7\n", encoding="utf-8")
        (self.remote / "CANCEL_FAIL").write_text("", encoding="utf-8")
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("could not be cancelled", run.stdout)
        self.assertIn("is NOT resumed here", run.stdout)
        self.assertIn("DOWN", run.stdout)
        self.assertEqual(self.move_log()[-1][5], "both-machines")

    def test_a_respawn_that_leaves_two_omp_of_one_session_is_refused(self) -> None:
        """`tmux respawn-pane -k` did not always end the old omp at once (the INFRA-681 double
        loop). A respawn waits for the old omp by pid and, when two remain, says so and does not
        report the session resumed."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=False)
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        # The old omp outlives the respawn: two of them hold the session while the rollback runs.
        self.make_proc(999999902, ppid=1, cwd=self.worktree, session=self.TO)
        self.set_pids(999999901, 999999902)
        run = self.run_bash(f'move_to_run "{job}"', {"AGENTBOX_ONE_OMP_WAIT": "1"})
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("TWO omp processes hold this session after the respawn", run.stdout + run.stderr)
        self.assertIn(f"{self.TO}: DOWN: two omp processes hold this session here", run.stdout)
        self.assertNotIn("rolled back:", run.stdout)

    def test_a_resume_that_fails_on_the_target_puts_the_session_back_here(self) -> None:
        transcript = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target(resume=False)
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("rolled back", run.stdout)
        self.assertIn("kill-window -t @7", (self.remote / "TMUX").read_text(encoding="utf-8"))
        self.assertFalse((transcript.with_suffix("") / "agentbox-moved").exists())
        self.assertFalse((self.home / ".omp/agentbox-moved" / self.TO).exists())
        self.assertTrue((transcript.with_suffix("") / "Sub.jsonl").exists())
        respawn = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertEqual(len(respawn), 1, respawn)
        self.assertIn(f"agentbox new --drop-gone-dirs -e OMP_PROFILE=pbc --dir {self.worktree} --dir {self.lane} -- omp --resume {transcript}",
                      self.pane_command(respawn[0]))
        [line] = self.move_log()
        # "twice": a start that fails is tried once more before the group rolls back.
        self.assertTrue(line[5].startswith("failed: not resumed on devbox within 0s"), line)
        self.assertIn(self.TO, line[5])

    def test_a_working_directory_missing_on_the_target_puts_the_session_back_here(self) -> None:
        """The box on the target cannot start without its first --dir, which --drop-gone-dirs never
        drops, so the move checks it after the copy and rolls back before any window starts."""
        transcript = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.assertEqual(self.move_to().returncode, 0)
        [job] = self.jobs()
        (self.remote / "MISSING").write_text(f"{self.worktree}\n", encoding="utf-8")
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("new-session", (self.remote / "TMUX").read_text(encoding="utf-8"))
        self.assertFalse((transcript.with_suffix("") / "agentbox-moved").exists())
        [line] = self.move_log()
        self.assertEqual(line[5], f"failed: the working directory {self.worktree} of {self.TO} is not on devbox")
        respawn = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "respawn-pane" in c]
        self.assertIn(f"-- omp --resume {transcript}", self.pane_command(respawn[0]))

    def test_a_working_directory_the_move_does_not_copy_and_the_target_lacks_is_refused_first(self) -> None:
        """A session working in a root of many sessions' trees (here the fixture's ~/tmp) gets no
        copy of it, so the target must have it already; when it does not, the session is refused
        while it still runs, from its own command and again by the relauncher."""
        root = self.home / "tmp"
        root.mkdir()
        self.make_proc(999999940, comm="bash", ppid=1, cwd=root)
        self.make_proc(999999941, ppid=999999940, cwd=root, session=self.TO)
        self.set_pids(999999941)
        self.set_panes({999999940: ("%85", "agents:8.1")})
        self.target()
        (self.remote / "MISSING").write_text(f"{root}\n", encoding="utf-8")
        refused = self.move_to(own=999999941)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"nothing was hung up: these working directories are not on devbox", refused.stderr)
        self.assertIn(f" {root} ", refused.stderr)
        self.assertEqual(self.jobs(), [])
        (self.remote / "MISSING").unlink()
        self.assertEqual(self.move_to(own=999999941).returncode, 0)
        [job] = self.jobs()
        (self.remote / "MISSING").write_text(f"{root}\n", encoding="utf-8")
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("refused, nothing was hung up: these working directories are not on", run.stdout)
        self.assertFalse((self.root / "RSYNC").exists())

    def test_a_dry_run_lists_the_copy_while_the_target_is_not_ready(self) -> None:
        """S3 and LINUX-1248, 2026-11-03: with sami-devbox's target-ready gone, a dry run stopped
        at that refusal and showed nothing of what a move would copy."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        (self.cutover / "target-ready").unlink()
        dry = self.move_to("--to devbox --dry-run")
        self.assertEqual(dry.returncode, 1, dry.stdout)
        self.assertIn(f"  mirror  {self.worktree}\n", dry.stdout)
        self.assertIn("the move would REFUSE now, before any hang-up: devbox has no", dry.stderr)
        self.assertNotIn("stopped with exit", dry.stderr)
        self.assertEqual(self.jobs(), [])

    def test_a_copy_destination_the_target_will_not_let_it_write_refuses_before_the_hang_up(self) -> None:
        """LINUX-1248's first move (2026-11-03 02:48Z) hung up, then rsync failed on a directory
        on the target it could not write (an empty one owned by root, left by docker), and the
        group rolled back. The move now asks first. The stub's target is this machine, so an
        unwritable directory here stands in for one there."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        self.lane.chmod(0o555)
        try:
            refused = self.move_to()
            dry = self.move_to("--to devbox --dry-run")
        finally:
            self.lane.chmod(0o755)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"nothing was hung up: the copy cannot write on devbox: {self.lane} ({self.lane} is not writable by", refused.stderr)
        self.assertEqual(self.jobs(), [])
        self.assertEqual(dry.returncode, 1)
        self.assertIn("the move would REFUSE now, before any hang-up: the copy cannot write on devbox", dry.stderr)

    def test_a_move_waits_for_a_health_check_in_flight_and_says_so_when_it_gives_up(self) -> None:
        """devbox/sami-devbox-check deletes target-ready when it starts and writes it again only
        after a run with no failure, and a run takes about 6 min, so a missing marker usually means
        a check is in flight (DevboxProvision, 2026-11-03)."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        ready = self.cutover / "target-ready"
        ready.unlink()
        # It comes back while the move waits. The writer waits for the move's first check of the
        # marker to reach the target (the ssh stub logs every remote command), not for a fixed
        # time: under load the session scan alone can outlast any fixed sleep.
        ssh_log = self.remote / "SSH"
        writer = subprocess.Popen(["bash", "-c", (
            f'for i in $(seq 1 1200); do grep -q "test.*target-ready" "{ssh_log}" 2>/dev/null && break; sleep 0.1; done; '
            f'sleep 0.5; date -u +%FT%TZ >"{ready}"')])
        self.addCleanup(writer.wait)
        self.env["AGENTBOX_MOVE_READY_WAIT"] = "30"
        self.env["AGENTBOX_MOVE_POLL"] = "1"
        waited = self.move_to()
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertIn("its health check deletes it while it runs (about 6 min), so this waits up to", waited.stderr)
        self.assertIn(f"{ready} is back on devbox after", waited.stderr)
        self.assertEqual(len(self.jobs()), 1)
        # Still missing when the wait runs out: the refusal says what to do.
        ready.unlink()
        self.env["AGENTBOX_MOVE_READY_WAIT"] = "2"
        gone = self.move_to()
        self.assertEqual(gone.returncode, 1)
        self.assertIn("has written no log there", gone.stderr)
        # With the check's log: when it started, and whether its last run failed.
        (self.cutover / "a2-20261103T082250Z.log").write_text("ok   one\nok   two\n", encoding="utf-8")
        running = self.move_to()
        self.assertIn("started at 2026-11-03 08:22:50Z deletes it while it runs and writes it again when it passes, usually 8-13 min", running.stderr)
        (self.cutover / "a2-20261103T091000Z.log").write_text("ok   one\nFAIL two\n", encoding="utf-8")
        failed = self.move_to()
        self.assertIn("started 2026-11-03 09:10:00Z) FAILED", failed.stderr)
        # A dry run never waits.
        self.env["AGENTBOX_MOVE_READY_WAIT"] = "600"
        start = time.time()
        dry = self.move_to("--to devbox --dry-run")
        self.assertLess(time.time() - start, 120)
        self.assertEqual(dry.returncode, 1)
        self.assertIn("the move would REFUSE now, before any hang-up: devbox has no", dry.stderr)

    def test_nothing_is_hung_up_when_the_target_is_not_ready_or_does_not_answer(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        (self.cutover / "target-ready").unlink()
        refused = self.move_to()
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"devbox has no {self.cutover}/target-ready", refused.stderr)
        self.assertIn("nothing was hung up", refused.stderr)
        (self.remote / "DOWN").write_text("", encoding="utf-8")
        refused = self.move_to()
        self.assertIn("devbox does not answer `ssh -o BatchMode=yes -o ConnectTimeout=20 sami@devbox`", refused.stderr)
        self.assertEqual(self.jobs(), [])
        self.assertFalse((self.root / "SETSID").exists())

    def test_a_session_already_running_on_the_target_halts_every_move(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        proc = self.remote / "proc/4000000099"
        (proc / "fd").mkdir(parents=True)
        (proc / "cmdline").write_text(f"omp\0--resume\0{self.TO}\0", encoding="utf-8")
        (self.remote / "PGREP").write_text("4000000099\n", encoding="utf-8")
        refused = self.move_to()
        self.assertEqual(refused.returncode, 1)
        self.assertIn("one session is running on both machines", refused.stderr)
        [line] = self.move_log()
        self.assertEqual(line[1], self.TO)
        self.assertEqual(line[5], "both-machines")
        (self.remote / "PGREP").write_text("", encoding="utf-8")
        again = self.move_to("--to devbox --dry-run")
        self.assertIn(f"moves to devbox are halted: session {self.TO}", again.stderr)
        self.assertEqual(self.move_to("--to devbox --clear-halt").returncode, 0)
        self.assertEqual(self.move_to("--to devbox --dry-run").returncode, 0)

    def test_two_failed_moves_in_a_row_halt_the_next_until_the_lead_clears_it(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        (self.cutover / "move-log.tsv").write_text(
            "2026-11-02T10:00:00Z\ts1\tg-1\toldbox\tdevbox\tmoved\t/t1\n"
            "2026-11-02T10:10:00Z\ts2\tg-2\toldbox\tdevbox\tfailed: the copy to devbox\t/t2\n"
            "2026-11-02T10:20:00Z\ts3\tg-3\toldbox\tdevbox\tmoved\t/t3\n"
            "2026-11-02T10:20:00Z\ts4\tg-3\toldbox\tdevbox\tfailed: not resumed on devbox\t/t4\n",
            encoding="utf-8",
        )
        halted = self.move_to("--to devbox --dry-run")
        self.assertEqual(halted.returncode, 1)
        self.assertIn("the last two moves failed (group g-2 at 2026-11-02T10:10:00Z, group g-3 at 2026-11-02T10:20:00Z)", halted.stderr)
        self.assertEqual(self.move_to("--to devbox --clear-halt").returncode, 0)
        self.assertEqual(self.move_log()[-1][5], "halt-cleared")
        allowed = self.move_to("--to devbox --dry-run")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("--dry-run: nothing was hung up, copied or sent", allowed.stdout)

    def test_a_group_moves_once_every_session_sharing_its_tree_is_at_its_safe_point(self) -> None:
        transcript = self.moving_session()
        # A second session works in the same worktree: one group.
        self.make_proc(999999910, comm="bash", ppid=1, cwd=self.worktree)
        self.make_proc(999999911, ppid=999999910, cwd=self.worktree, session=self.TO2)
        self.set_pids(999999901, 999999911)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999910: ("%82", "agents:5.1")})
        self.target()
        first = self.move_to()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn(f"the group moves when {self.TO2} run(s) `agentbox move --to devbox` too", first.stdout)
        self.assertEqual(self.jobs(), [])
        sent = (self.root / "STUB_ENVOY").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sent[:4], ["send", "--message-file", "-", self.TO2])
        self.assertIn("run `agentbox move --to devbox` from your bash tool", sent[4])
        # The second session says it is ready (its own `move --to`); the first one's run moves both.
        self.run_bash(f"move_to_ready_mark {self.TO2} devbox")
        both = self.move_to()
        self.assertEqual(both.returncode, 0, both.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["sid"] for m in doc["members"]), [self.TO, self.TO2])
        self.assertEqual(doc["group"], "g-01a19700")
        self.assertIn(str(transcript), doc["mirror"])
        self.assertIn(str(self.session_file(self.TO2)), doc["mirror"])

    def test_a_session_working_in_src_itself_shares_no_tree_with_the_others(self) -> None:
        """A lead whose working directory is $SRC (or another root of many sessions' trees) would
        otherwise contain every tree there, and its copy would be all of ~/src."""
        self.moving_session()
        self.make_proc(999999920, comm="bash", ppid=1, cwd=self.src)
        self.make_proc(999999921, ppid=999999920, cwd=self.src, session=self.TO2)
        self.set_pids(999999901, 999999921)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999920: ("%83", "agents:6.1")})
        self.target()
        moved = self.move_to()
        self.assertEqual(moved.returncode, 0, moved.stderr)
        [job] = self.jobs()
        self.assertEqual([m["sid"] for m in json.loads(job.read_text(encoding="utf-8"))["members"]], [self.TO])
        self.assertNotIn(str(self.src), json.loads(job.read_text(encoding="utf-8"))["mirror"])

    def test_sessions_that_share_only_a_directory_in_no_git_tree_move_apart(self) -> None:
        """Caches, a tool's run directory and a lead root are written by many sessions; on
        2026-11-02 they put 45 of this host's 46 sessions in one group. Such a directory is merged
        into the target, never mirrored, and puts no two sessions in one group."""
        self.moving_session()
        self.make_proc(999999930, comm="bash", ppid=1, cwd=self.lane)
        self.make_proc(999999931, ppid=999999930, cwd=self.lane, session=self.TO2)
        self.set_pids(999999901, 999999931)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999930: ("%84", "agents:7.1")})
        self.target()
        moved = self.move_to()
        self.assertEqual(moved.returncode, 0, moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual([m["sid"] for m in doc["members"]], [self.TO])
        self.assertIn(str(self.lane), doc["merge"])
        self.assertNotIn(str(self.lane), doc["mirror"])

    def test_a_move_reads_the_paths_of_its_own_group_only(self) -> None:
        """The group is found from the sessions' processes: a session whose processes are in none
        of the group's trees is never inferred, since inferring every session on the host took
        221 s before the hang-up on 2026-11-02."""
        self.moving_session()
        self.make_proc(999999910, comm="bash", ppid=1, cwd=self.worktree)
        self.make_proc(999999911, ppid=999999910, cwd=self.worktree, session=self.TO2)
        apart = self.root / "apart"
        apart.mkdir()
        third = "01a19700-0000-7000-8000-0000000e0003"
        self.make_proc(999999950, comm="bash", ppid=1, cwd=apart)
        self.make_proc(999999951, ppid=999999950, cwd=apart, session=third)
        self.set_pids(999999901, 999999911, 999999951)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999910: ("%82", "agents:5.1"),
                        999999950: ("%86", "agents:9.1")})
        self.target()
        log = self.root / "PATHS"
        result = self.run_bash(
            'eval "orig_$(declare -f move_to_session_paths)"\n'
            f'move_to_session_paths() {{ echo "$2" >>"{log}"; orig_move_to_session_paths "$@"; }}\n'
            "move_own_omp() { echo 999999901; }\ncmd_move_to --to devbox --dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"group g-01a19700, 2 session(s): {self.TO} {self.TO2}", result.stdout)
        self.assertEqual(sorted(log.read_text(encoding="utf-8").split()), [self.TO, self.TO2])

    def orphan_session(self) -> None:
        """A session at its safe point that still has what its tool calls started: a background
        `sleep` (KNOTCURVE's dashboard was such a child, and died with its move on 2026-11-02),
        omp's own worker broker and python runner, and a server the runner started."""
        lane = self.root / "lane"
        lane.mkdir(exist_ok=True)
        self.make_proc(1100, comm="bash", ppid=1, cwd=lane)
        self.make_proc(1101, ppid=1100, cwd=lane, session="01a19700-0000-7000-8000-0000000f0001")
        self.make_proc(1102, comm="sleep", ppid=1101, cwd=lane, cmdline="sleep 1000")
        self.make_proc(1103, ppid=1101, cwd=lane, cmdline="/x/bin/omp __omp_worker_daemon_broker")
        self.make_proc(1104, comm="python3", ppid=1101, cwd=lane,
                       cmdline="/usr/bin/python3 -u /t/omp-python-runner-1000/runner-ab12.py")
        # A subagent's own tool call: its environment says which session started it, so the lead
        # that must stop it is named, not left to be found by hand (sami-rocqperf, 2026-11-03).
        self.make_proc(1105, comm="python3", ppid=1104, cwd=lane, cmdline="python3 serve.py",
                       environ={"OMP_SESSION_ID": "01a19700-0000-7000-8000-0000000f0009"})
        # A watcher the session started with plain `setsid`, and what that watcher started: its
        # own session leader, but the omp is still its parent, so omp's hang-up teardown reaches
        # both. One row, with its child counted under it.
        self.make_proc(1106, comm="python3", ppid=1101, cwd=lane, cmdline="python3 watch.py", session_leader=True)
        self.make_proc(1107, comm="python3", ppid=1106, cwd=lane, cmdline="python3 watch-child.py")
        self.set_pids(1101)
        self.set_panes({1100: ("%90", "agents:9.1")})

    def test_a_move_lists_and_refuses_what_dies_with_the_hang_up(self) -> None:
        self.orphan_session()
        env = 'move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\nmove_hand_off() { echo HANDED-OFF; }\n'
        refused = self.run_bash(env + "cmd_move_self")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertNotIn("HANDED-OFF", refused.stdout)
        self.assertIn("nothing was hung up: these processes of this session die with the hang-up", refused.stderr)
        self.assertIn("sleep 1000 (pid 1102)", refused.stderr)
        self.assertIn("python3 serve.py (pid 1105, of session 01a19700-0000-7000-8000-0000000f0009)",
                      refused.stderr)
        self.assertIn("sleep 1000 (pid 1102)", refused.stderr)  # no environment of its own, no session named
        self.assertNotIn("__omp_worker", refused.stderr)
        self.assertNotIn("runner-ab12", refused.stderr)
        self.assertIn("python3 watch.py (pid 1106, 1 under it)", refused.stderr)
        self.assertNotIn("watch-child.py", refused.stderr)
        # The advice must not send the reader back to plain `setsid`: omp's hang-up teardown
        # signals what is reachable from it by parent link, and setsid changes the session and
        # the process group but not the parent, so such a child dies within about 2 s of the
        # hang-up (measured 2026-11-05; scripts/agentbox, move_orphans_gate). A message that
        # recommends the failing move is worse than no message.
        self.assertIn("Plain `setsid` does NOT save them", refused.stderr)
        self.assertNotIn("which outlives the pane", refused.stderr)
        self.assertIn("a systemd user unit", refused.stderr)
        self.assertNotIn("stream-jobs", refused.stderr)
        self.assertNotIn("systemd-run", refused.stderr)
        dry = self.run_bash(env + "cmd_move_self --dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("the move would refuse: these processes", dry.stdout)
        accepted = self.run_bash(env + "cmd_move_self --accept-orphans")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("HANDED-OFF", accepted.stdout)
        self.assertIn("--accept-orphans: the hang-up of the move ends sleep 1000 (pid 1102)", accepted.stderr)
        # From outside too, and the plan lists them for the session's row.
        now = self.run_bash(env + "cmd_move_notify 01a19700-0000-7000-8000-0000000f0001 --now")
        self.assertNotIn("HANDED-OFF", now.stdout)
        self.assertIn("cannot be moved now, nothing hung up: these processes", now.stderr)
        plan = self.run_bash('move_image_bytes() { echo 280000000; }\nmove_free_bytes() { echo 900000000000; }\ncmd_move_plan --json')
        [row] = json.loads(plan.stdout)["sessions"]
        self.assertIn("DIES WITH THE MOVE", row["note"])
        self.assertIn("sleep 1000 (pid 1102)", row["note"])

    def test_a_plain_setsid_child_is_an_orphan_and_a_forked_one_is_not(self) -> None:
        """omp's hang-up teardown signals what is still reachable from it BY PARENT LINK, and plain
        `setsid` changes the session but not the parent: 19 of 26 plain-setsid children were killed
        within about 2 s of the hang-up, and 4 of 4 `setsid --fork` children lived (measured
        2026-11-05; scripts/agentbox, move_orphans_gate). So a child that leads its own session
        and still has the omp for parent dies with the move, with what it started; one that
        `setsid --fork` started has init for parent and lives. The gate counted every session
        leader as safe, and the notice told the session to start its children with plain
        `setsid`, so it passed a move that then killed them."""
        lane = self.root / "lane"
        lane.mkdir()
        sid = "01a19700-0000-7000-8000-0000000f0001"
        self.make_proc(1100, comm="bash", ppid=1, cwd=lane)
        self.make_proc(1101, ppid=1100, cwd=lane, session=sid)
        # `setsid python3 watch.py` from a tool call: a session of its own, the omp its parent.
        self.make_proc(1106, comm="python3", ppid=1101, cwd=lane, cmdline="python3 watch.py", session_leader=True)
        self.make_proc(1107, comm="python3", ppid=1106, cwd=lane, cmdline="python3 watch-child.py")
        # `setsid --fork python3 forked.py` from the same session: a session of its own, init its
        # parent. Its environment and directory are the session's, so only its parent decides.
        self.make_proc(1108, comm="python3", ppid=1, cwd=lane, cmdline="python3 forked.py", session_leader=True,
                       environ={"OMP_SESSION_ID": sid})
        self.make_proc(1109, comm="python3", ppid=1108, cwd=lane, cmdline="python3 forked-child.py")
        self.set_pids(1101)
        self.set_panes({1100: ("%90", "agents:9.1")})
        rows = self.run_bash("move_orphans 1101")
        self.assertEqual(rows.returncode, 0, rows.stderr)
        self.assertEqual(rows.stdout, "1106\t1\tpython3 watch.py\t\n")
        env = 'move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\nmove_hand_off() { echo HANDED-OFF; }\n'
        refused = self.run_bash(env + "cmd_move_self")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertNotIn("HANDED-OFF", refused.stdout)
        self.assertIn("python3 watch.py (pid 1106, 1 under it)", refused.stderr)
        self.assertNotIn("forked", refused.stderr)
        accepted = self.run_bash(env + "cmd_move_self --accept-orphans")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("HANDED-OFF", accepted.stdout)
        self.assertIn("--accept-orphans: the hang-up of the move ends python3 watch.py (pid 1106", accepted.stderr)
        # The notice a lead sends gives the advice the gate accepts: `setsid --fork`, never plain
        # `setsid`, and not an omp background job, which is a child of the omp too.
        notice = self.run_bash(env + f"cmd_move_notify {sid} --dry-run")
        self.assertEqual(notice.returncode, 0, notice.stderr)
        self.assertIn("python3 watch.py (pid 1106, 1 under it)", notice.stdout)
        self.assertIn("`setsid --fork <command>", notice.stdout)
        self.assertNotIn("`setsid <command>", notice.stdout)
        self.assertNotIn("or as an omp background job", notice.stdout)
        usage = self.run_bash('printf "%s\\n" "$MOVE_USAGE"')
        self.assertIn("setsid --fork", usage.stdout)

    def test_a_move_to_another_machine_refuses_what_dies_with_the_hang_up(self) -> None:
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        refused = self.move_to(accept=False)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("nothing was hung up: these processes of this session die with the hang-up", refused.stderr)
        self.assertEqual(self.jobs(), [])

    def test_a_member_s_readiness_lapses_after_ten_minutes(self) -> None:
        """A member that ran `move --to` and went back to work is not hung up by a later run: its
        ready file counts for 10 minutes, and after that it is asked again."""
        self.moving_session()
        self.make_proc(999999910, comm="bash", ppid=1, cwd=self.worktree)
        self.make_proc(999999911, ppid=999999910, cwd=self.worktree, session=self.TO2)
        self.set_pids(999999901, 999999911)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999910: ("%82", "agents:5.1")})
        self.target()
        ready = self.root / "cache/omp/agentbox/move-to/ready"
        ready.mkdir(parents=True)
        (ready / self.TO2).write_text(f"devbox\t{int(time.time()) - 11 * 60}\n", encoding="utf-8")
        stale = self.move_to()
        self.assertEqual(stale.returncode, 0, stale.stderr)
        self.assertIn(f"the group moves when {self.TO2} run(s)", stale.stdout)
        self.assertEqual(self.jobs(), [])
        (ready / self.TO2).write_text(f"devbox\t{int(time.time()) - 9 * 60}\n", encoding="utf-8")
        fresh = self.move_to()
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.assertEqual(len(self.jobs()), 1)

    def test_a_session_resumes_in_its_own_worktree_and_leaves_a_shared_checkout(self) -> None:
        """LINUX-1248's shape (2026-11-03): its omp's working directory is a checkout three other
        sessions work in, and its work is in a worktree of its own. With --cwd and --leave it
        moves alone, resumes in the worktree, and the shared checkout is not mirrored."""
        shared = self.src / "shared" if (self.src / "shared").exists() else self.checkout("shared")
        own = self.root / "wt" / "mine"
        self.git("worktree", "add", "-q", "-b", "mine", str(own), cwd=shared)
        (own / "file").write_text("my uncommitted work\n", encoding="utf-8")
        transcript = self.home / ".omp/agent/sessions/-src-shared" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        self.make_proc(999999960, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999961, ppid=999999960, cwd=shared, writes=(transcript,))
        self.make_proc(999999962, comm="bash", ppid=999999961, cwd=shared)  # its tool shell
        self.make_proc(999999970, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999971, ppid=999999970, cwd=shared, session=self.TO2)
        self.set_pids(999999961, 999999971)
        self.set_panes({999999960: ("%91", "agents:9.1"), 999999970: ("%92", "agents:9.2")})
        self.target()
        grouped = self.move_to("--to devbox --dry-run", own=999999961)
        self.assertIn("2 session(s)", grouped.stdout, grouped.stderr)
        alone = self.move_to(f'--to devbox --cwd "{own}" --leave "{shared}"', own=999999961)
        self.assertEqual(alone.returncode, 0, alone.stdout + alone.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        [member] = doc["members"]
        self.assertEqual((member["sid"], member["cwd"]), (self.TO, str(own)))
        self.assertEqual(member["spec"][:2], ["--dir", str(own)])
        self.assertIn(str(own), doc["mirror"])
        self.assertNotIn(str(shared), doc["mirror"])
        # The worktree's git storage still travels (merged), or the tree would have no repository.
        self.assertTrue(any(p.startswith(str(shared / ".git")) for p in doc["merge"]), doc["merge"])
        # A process of its own still writing in the left tree refuses the move.
        (self.root / "cache/omp/agentbox/move-to").mkdir(parents=True, exist_ok=True)
        for j in self.jobs():
            j.unlink()
        self.make_proc(999999963, comm="python3", ppid=999999961, cwd=own, writes=(shared / "out.log",))
        busy = self.move_to(f'--to devbox --cwd "{own}" --leave "{shared}"', own=999999961)
        self.assertEqual(busy.returncode, 1)
        self.assertIn("still works in a tree it would --leave: pid 999999963", busy.stderr)

    def test_leave_with_a_process_writing_elsewhere_moves_and_every_exit_says_why(self) -> None:
        """LINUX-1248's dry run (2026-11-03) ended after its first progress line with no message:
        the --leave check's loop ended on a file outside the left tree, and under pipefail and
        set -e that ended the command. Its process writing elsewhere is no reason to refuse, and
        an exit no refusal explains now says so."""
        shared = self.checkout("shared2")
        own = self.root / "wt" / "mine2"
        self.git("worktree", "add", "-q", "-b", "mine2", str(own), cwd=shared)
        transcript = self.home / ".omp/agent/sessions/-src-shared2" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.make_proc(999999980, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999981, ppid=999999980, cwd=shared, writes=(transcript,))
        self.make_proc(999999982, comm="python3", ppid=999999981, cwd=own, writes=(elsewhere / "log",))
        self.set_pids(999999981)
        self.set_panes({999999980: ("%93", "agents:9.3")})
        self.target()
        dry = self.move_to(f'--to devbox --cwd "{own}" --leave "{shared}" --dry-run', own=999999981)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("group g-01a19700, 1 session(s)", dry.stdout)
        broken = self.run_bash("move_own_omp() { echo 999999981; }\nmove_to_scan_processes() { false; }\n"
                               "cmd_move --to devbox --dry-run")
        self.assertEqual(broken.returncode, 1)
        self.assertIn("move --to stopped with exit 1 and no message of its own", broken.stderr)

    def test_leave_drops_the_left_tree_s_object_store_wherever_it_lives(self) -> None:
        """INFRA-1018's move (2026-11-03 05:32Z) --leave'd ~/src/machcsl-riscv, whose objects are
        a symlink to /mnt/nvme/<user>/git-objects/machcsl-riscv, and carried that 8.96 GB store.
        A left tree is left out of the group's trees, so its storage is never taken either; this
        holds that. A store a tree the move KEEPS borrows - a worktree of the left checkout -
        still goes, since that tree needs it."""
        shared = self.checkout("shared9")
        store = self.root / "git-objects" / "shared9"
        store.parent.mkdir(exist_ok=True)
        shutil.move(str(shared / ".git/objects"), str(store))
        os.symlink(store, shared / ".git/objects")
        mine = self.checkout("mine9")
        transcript = self.home / ".omp/agent/sessions/-src-shared9" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        self.make_proc(999999960, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999961, ppid=999999960, cwd=shared, writes=(transcript,))
        self.set_pids(999999961)
        self.set_panes({999999960: ("%97", "agents:9.7")})
        self.target()
        run = self.run_bash(f'cd "{mine}"\nmove_own_omp() {{ echo 999999961; }}\n'
                            f'cmd_move_to --to devbox --cwd "{mine}" --leave "{shared}" --dry-run --accept-orphans')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertFalse([line for line in run.stdout.splitlines() if str(store) in line],
                         f"the left tree's object store is not copied either: {run.stdout}")
        self.assertIn(f"{shared} is not copied: it is in a tree this session --leave's", run.stderr)
        # A worktree of the left checkout that the session keeps needs that store, so it goes.
        own = self.root / "wt" / "mine9b"
        self.git("worktree", "add", "-q", "-b", "mine9b", str(own), cwd=shared)
        self.make_proc(999999962, comm="python3", ppid=999999961, cwd=own, writes=(own / "log",))
        kept = self.run_bash(f'cd "{own}"\nmove_own_omp() {{ echo 999999961; }}\n'
                             f'cmd_move_to --to devbox --cwd "{own}" --leave "{shared}" --dry-run --accept-orphans')
        self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
        self.assertNotIn(f"{store} is not copied", kept.stderr)

    def test_a_pipe_of_the_session_is_not_work_in_a_left_tree(self) -> None:
        """LINUX-1248, 2026-11-03: run from inside the checkout it leaves, its dry run was refused
        for its own pipe: `pipe:[…]` resolved against the working directory landed in the tree."""
        shared = self.checkout("shared3")
        own = self.root / "wt" / "mine3"
        self.git("worktree", "add", "-q", "-b", "mine3", str(own), cwd=shared)
        transcript = self.home / ".omp/agent/sessions/-src-shared3" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        self.make_proc(999999984, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999985, ppid=999999984, cwd=shared, writes=(transcript,))
        self.make_proc(999999986, comm="bash", ppid=999999985, cwd=shared, writes=(Path("pipe:[1910247]"),))
        self.set_pids(999999985)
        self.set_panes({999999984: ("%94", "agents:9.4")})
        self.target()
        dry = self.run_bash(f'cd "{shared}"\nmove_own_omp() {{ echo 999999985; }}\n'
                            f'cmd_move_to --to devbox --cwd "{own}" --leave "{shared}" --dry-run --accept-orphans')
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("group g-01a19700, 1 session(s)", dry.stdout)

    def test_a_worktree_of_the_session_s_own_under_a_root_every_box_has_is_copied(self) -> None:
        """LINUX-1248, 2026-11-03: its worktree is /mnt/nvme/sami/wt/linux-1248-eval, reached as
        ~/src/linux-1248-eval, so every box here has it, and the move refused it as "not copied;
        the target must have it already". The target has no such tree; the move re-creates it."""
        repo = self.checkout("big")
        own = self.root / "wt" / "eval"
        self.git("worktree", "add", "-q", "-b", "eval", str(own), cwd=repo)
        (own / "file").write_text("uncommitted\n", encoding="utf-8")
        os.symlink(own, self.src / "eval")
        transcript = self.home / ".omp/agent/sessions/-src-eval" / f"2026-11-03T00-00-00-000Z_{self.TO}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        self.make_proc(999999990, comm="bash", ppid=1, cwd=own)
        self.make_proc(999999991, ppid=999999990, cwd=own, writes=(transcript,))
        self.set_pids(999999991)
        self.set_panes({999999990: ("%95", "agents:9.5")})
        self.target()
        moved = self.move_to(own=999999991)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertNotIn("is not copied", moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        self.assertIn(str(own), doc["mirror"])
        self.assertEqual(doc["members"][0]["spec"][:2], ["--dir", str(own)])
        self.assertTrue(any(p.startswith(str(repo / ".git")) for p in doc["merge"]), doc["merge"])

    def test_a_move_to_another_machine_copies_what_the_session_used_not_its_shared_parent(self) -> None:
        """LINUX-1248, 2026-11-03: its inference became the whole shared /mnt/nvme/sami/tmp/
        verified-linux (other agents' trees, unreadable paths) for a session that worked in
        verified-linux/LINUX-1248 and read one brief in verified-linux/voice-1102. A move to
        another machine copies the deepest directories used and the files read, as themselves."""
        verified = self.home / "tmp" / "verified-linux"
        mine = verified / "LINUX-1248"
        mine.mkdir(parents=True)
        (mine / "notes.md").write_text("mine\n", encoding="utf-8")
        (verified / "other" / "pod").mkdir(parents=True)
        brief = verified / "voice-1102" / "brief-LINUX-1248.md"
        brief.parent.mkdir()
        brief.write_text("brief\n", encoding="utf-8")
        (brief.parent / "someone-elses.md").write_text("x\n", encoding="utf-8")
        # The omp holds its own transcript open, as a live omp does; the record is read from it.
        record = self.transcript(self.TO, [("read", {"path": str(brief)})], slug="-work")
        self.make_proc(999999996, comm="bash", ppid=1, cwd=mine)
        self.make_proc(999999997, ppid=999999996, cwd=mine, writes=(record,))
        self.set_pids(999999997)
        self.set_panes({999999996: ("%96", "agents:9.6")})
        self.target()
        moved = self.move_to(own=999999997)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        copied = doc["mirror"] + doc["merge"]
        self.assertIn(str(mine), copied)
        self.assertIn(str(brief), copied)
        self.assertNotIn(str(verified), copied)
        self.assertNotIn(str(brief.parent), copied)
        spec = doc["members"][0]["spec"]
        self.assertEqual(spec[:2], ["--dir", str(mine)])
        self.assertIn(str(brief.parent), spec)
        self.assertNotIn(str(verified), spec)
        # A box on THIS host is still given the bounded directory.
        here = self.run_bash(f'move_dirs_why "{mine}" 999999997 {self.TO}')
        self.assertIn(f"{verified}\t", here.stdout)

    def test_sibling_dir_paths_are_copied_exactly_never_their_parent(self) -> None:
        """S3, 2026-11-03: --dir …/frac-verify/s3, …/shared/tools and …/bet257/s3/p5e2e, with
        its record naming files in s3, became all of /mnt/nvme/sami/frac-verify, whose S4 trees
        it cannot read. Each --dir is copied as itself, and nothing joins them to their parent."""
        fv = self.home / "tmp" / "frac-verify"
        dirs = [fv / "s3", fv / "shared" / "tools", fv / "bet257" / "s3" / "p5e2e"]
        for d in dirs:
            d.mkdir(parents=True)
            (d / "f").write_text("x\n", encoding="utf-8")
        closed = fv / "s4" / "tmp" / "pytest-of-root"
        closed.mkdir(parents=True)
        closed.chmod(0)
        try:
            self.check_siblings(fv, dirs)
        finally:
            closed.chmod(0o700)

    def check_siblings(self, fv: Path, dirs: list[Path]) -> None:
        code = self.home / "Code"
        code.mkdir(exist_ok=True)
        self.make_proc(999999998, comm="bash", ppid=1, cwd=code)
        self.make_proc(999999999, ppid=999999998, cwd=code, session=self.TO, writes=(fv / "s3" / "report.md",))
        self.transcript(self.TO, [("read", {"path": str(fv / "s3" / "f")}),
                                  ("read", {"path": str(fv / "bet257" / "s3" / "p5e2e" / "f")})], slug="-work")
        self.set_pids(999999999)
        self.set_panes({999999998: ("%97", "agents:9.7")})
        self.target()
        args = " ".join(f'--dir "{d}"' for d in dirs)
        moved = self.move_to(f"--to devbox {args}", own=999999999)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        copied = doc["mirror"] + doc["merge"]
        for d in dirs:
            self.assertIn(str(d), copied)
        for wide in (fv, fv / "bet257", fv / "shared", fv / "s4"):
            self.assertNotIn(str(wide), copied)
            self.assertNotIn(str(wide), doc["members"][0]["spec"])

    def test_a_dir_naming_a_checkout_others_work_in_groups_nobody(self) -> None:
        """S3, 2026-11-03: its --dir of a checkout many sessions work in grew a group whose listing
        ran past 900 s. A tree the session only names is copied (through git when the target has a
        clone); only trees its own live processes work in group it."""
        shared = self.checkout("shared-repo")
        self.moving_session()
        self.make_proc(999999970, comm="bash", ppid=1, cwd=shared)
        self.make_proc(999999971, ppid=999999970, cwd=shared, session=self.TO2)
        self.set_pids(999999901, 999999971)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999970: ("%92", "agents:9.2")})
        self.target()
        moved = self.move_to(f'--to devbox --dir "{shared}"')
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual([m["sid"] for m in doc["members"]], [self.TO])
        self.assertIn(str(shared), doc["mirror"])

    def test_a_working_directory_that_holds_other_trees_is_made_empty_not_copied(self) -> None:
        """S3, 2026-11-03: its working directory ~/Code/personal/theorem holds 881 MiB of other
        sessions' worktrees, and the move would have copied all of it. The target gets it empty;
        only what the session used is copied."""
        theorem = self.home / "Code" / "personal" / "theorem"
        (theorem / "worktrees" / "other" / ".git").mkdir(parents=True)
        (theorem / "big.bin").write_text("x" * 1000, encoding="utf-8")
        mine = self.home / "tmp" / "frac-verify" / "s3"
        mine.mkdir(parents=True)
        self.make_proc(999999966, comm="bash", ppid=1, cwd=theorem)
        self.make_proc(999999967, ppid=999999966, cwd=theorem, session=self.TO)
        self.set_pids(999999967)
        self.set_panes({999999966: ("%98", "agents:9.8")})
        self.target()
        moved = self.move_to(f'--to devbox --dir "{mine}"', own=999999967)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn(f"{theorem} (session {self.TO}'s working directory) is made empty on the target", moved.stderr)
        [job] = self.jobs()
        doc = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual(doc["mkdir"], [str(theorem)])
        self.assertNotIn(str(theorem), doc["mirror"] + doc["merge"])
        self.assertIn(str(mine), doc["mirror"] + doc["merge"])
        self.assertEqual(doc["members"][0]["spec"][:2], ["--dir", str(theorem)])
        self.set_pids()
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        ssh = (self.remote / "SSH").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("mkdir" in line and str(theorem) in line for line in ssh), ssh[-3:])
        self.assertTrue(theorem.is_dir())
        self.assertNotIn(str(theorem), (self.root / "RSYNC").read_text(encoding="utf-8"))

    def test_a_box_whose_tmux_cannot_reach_the_host_queues_its_move(self) -> None:
        """A tmux client of another version cannot talk to the host's server (the image's 3.4
        against this host's 3.8), so a boxed move could not start its relauncher (2026-11-03). It
        takes the first client that the server answers, and queues the job when none does.
        The message names the host command needed to start that queued move."""
        self.moving_session()
        self.target()
        env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
               "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81", "AGENTBOX_HOST": "fixture-host"}
        # Every tmux here refuses the server, as a client of the wrong version does.
        write_stub(self.stubs, "tmux", 'echo "server exited unexpectedly" >&2; exit 1')
        queued = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\ncd "{self.lane}"\ncmd_move_to --to devbox --accept-orphans', env)
        self.assertEqual(queued.returncode, 0, queued.stdout + queued.stderr)
        self.assertIn("the job is queued at", queued.stderr)
        self.assertIn("run `agentbox move --run-queue` on host fixture-host", queued.stderr)
        self.assertIn("1 queued move(s) waiting", queued.stderr)
        self.assertNotIn("starts within a minute", queued.stderr)
        queue = self.root / "cache/omp/agentbox/move-to/queue"
        [link] = list(queue.glob("*.json"))
        [job] = self.jobs()
        self.assertEqual(link.resolve(), job.resolve())
        # The host runs it: the job starts and the queue is emptied.
        write_stub(self.stubs, "setsid", 'printf "%s\\n" "$*" >>"$STUB_SETSID"; exit 0')
        ran = self.run_bash("move_to_run_queue")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn(f"started the queued move of group g-01a19700", ran.stdout)
        self.assertEqual(list(queue.glob("*.json")), [])
        # The queue runner starts each job in the background; wait for the stub's record.
        record = Path(self.env["STUB_SETSID"])
        for _ in range(300):
            if record.exists():
                break
            time.sleep(0.1)
        self.assertIn(f"move --to-run {job}", record.read_text(encoding="utf-8"))

    def test_a_box_takes_the_tmux_client_the_host_server_answers(self) -> None:
        self.moving_session()
        self.target()
        good = self.root / "mise-tmux"
        good.mkdir()
        write_stub(good, "tmux", 'exit 0')
        write_stub(self.stubs, "tmux", 'echo "server exited unexpectedly" >&2; exit 1')
        picked = self.run_bash(f'AGENTBOX_TMUX_CLIENT={good}/tmux\nmove_box_tmux')
        self.assertEqual(picked.stdout.strip(), f"{good}/tmux", picked.stderr)
        none = self.run_bash("set +e; move_box_tmux; echo rc=$?")
        self.assertIn("rc=1", none.stdout, none.stderr)

    def test_move_self_fails_when_its_relauncher_does_not_start(self) -> None:
        """LANE-C, 2026-11-03: `agentbox move --self` returned 0 twice and nothing ever moved. The
        hand-off now waits for the relauncher's own first line and fails when it never comes."""
        self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        env = {"AGENTBOX_HAND_OFF_WAIT": "2"}
        write_stub(self.stubs, "setsid", 'exit 0')  # a relauncher that never runs
        quiet = self.run_bash(f'move_hand_off 999999901 {self.TO} %81 "{self.worktree}" /t/x.jsonl --dir "{self.lane}"', env)
        self.assertEqual(quiet.returncode, 1, quiet.stdout)
        self.assertIn("wrote nothing to", quiet.stderr)
        self.assertIn("the move did NOT start; nothing was hung up", quiet.stderr)
        self.assertNotIn("handed to a detached relauncher", quiet.stdout)
        log = self.root / "cache/omp/agentbox" / f"move-{self.TO}.log"
        write_stub(self.stubs, "setsid", f'echo "the relauncher is up" >>"{log}"; exit 0')
        started = self.run_bash(f'move_hand_off 999999901 {self.TO} %81 "{self.worktree}" /t/x.jsonl --dir "{self.lane}"', env)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertIn("handed to a detached relauncher", started.stdout)

    def test_a_named_dir_narrows_an_inferred_parent_and_kernel_paths_never_travel(self) -> None:
        """A `--dir <tree>/sub` must narrow the inferred <tree>, not widen to it, and /proc, /sys,
        /dev and /run are never copied."""
        tree = self.root / "lanework"
        sub = tree / "mine"
        sub.mkdir(parents=True)
        (sub / "f").write_text("x", encoding="utf-8")
        script = (f'MOVE_TO_MIRROR=()\nMOVE_TO_MERGE=("{tree}" "/proc/1/fd" "/run/user/1000")\nMOVE_TO_MKDIR=()\n'
                  f'MOVE_TO_NAMED=("{sub}")\nmove_to_gate "{sub}"\nprintf "merge %s\\n" ${{MOVE_TO_MERGE[@]+"${{MOVE_TO_MERGE[@]}}"}}\n'
                  'printf "unasked %s\\n" ${MOVE_TO_UNASKED[@]+"${MOVE_TO_UNASKED[@]}"}')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"merge {sub}\n", result.stdout)
        self.assertNotIn(f"merge {tree}\n", result.stdout)
        self.assertNotIn("merge /proc", result.stdout)
        self.assertNotIn("merge /run", result.stdout)
        self.assertIn("unasked /proc/1/fd (a kernel filesystem; never copied)", result.stdout)

    def test_a_target_git_clone_is_never_written_by_a_plain_directory(self) -> None:
        """N6Ready, 2026-11-03: rocqperf's ~/src/oss-verifier has no .git of its own (its GIT_DIR
        is elsewhere), so a move copied it as a plain directory into sami-devbox's clone and left
        272 untracked files there. The target's paths are mapped under `far`, as in the clone
        tests, since the stub's target machine is this one."""
        self.target()
        far = self.root / "target-root"
        plain = self.src / "ops"
        plain.mkdir(parents=True)
        (plain / "f").write_text("x", encoding="utf-8")
        (far / "ops" / ".git").mkdir(parents=True)
        check = ('move_remote() { local s="${2//$STUB_SRC/$STUB_FAR}"; bash -c "$s"; }\n'
                 f'MOVE_TO_MIRROR=("{plain}")\nMOVE_TO_MERGE=()\n'
                 'move_to_target_worktrees devbox || echo "WHY $MOVE_TO_WHY"')
        env = {"STUB_SRC": str(self.src), "STUB_FAR": str(far)}
        bad = self.run_bash(check, env)
        self.assertEqual(bad.returncode, 0, bad.stderr)
        self.assertIn(f"WHY devbox keeps a git clone at {plain}", bad.stdout)
        self.assertIn("would leave untracked files in the clone", bad.stdout)
        # A source that is its own work tree is this repository's, and is fine.
        (plain / ".git").mkdir()
        self.assertEqual(self.run_bash(check, env).stdout.strip(), "")

    def test_in_a_box_the_plan_is_this_session_s_own(self) -> None:
        """GRADE, boxed with `move --self`, got "no-pane (parent 96:bun …), which only a person can
        move" from `move --plan --to` (2026-11-03 13:30Z): inside a box the host census sees only
        the box's own processes and reads the omp's agentbox-run.ts parent as no pane. In a box the
        plan is the one its own move would carry, and it changes nothing."""
        transcript = self.moving_session()
        self.target()
        env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
               "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81"}
        plan = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\ncd "{self.lane}"\ncmd_move_plan --to devbox', env)
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        self.assertNotIn("only a person can move", plan.stdout + plan.stderr)
        self.assertIn(f"session {self.TO}, in box agentbox-0123456789ab, moves to devbox", plan.stdout)
        self.assertIn("CARRIED to devbox", plan.stdout)
        self.assertIn(str(transcript), plan.stdout)
        self.assertIn("--dry-run: nothing was hung up, copied or sent", plan.stdout)
        self.assertEqual(self.jobs(), [])
        for flag in ("--all", f"--group {self.TO}"):
            refused = self.run_bash(f'cd "{self.lane}"\ncmd_move_plan --to devbox {flag}', env)
            self.assertEqual(refused.returncode, 1, flag)
            self.assertIn("plans this session only", refused.stderr)

    def test_the_plan_of_a_move_is_the_caller_s_own_group_unless_told_otherwise(self) -> None:
        """By default the plan answers the question a session asks before it moves - its own
        group, found as `move --to` finds it - and reads no other session's paths; --group names
        another session, and --all plans every group."""
        self.moving_session()
        self.make_proc(999999910, comm="bash", ppid=1, cwd=self.worktree)
        self.make_proc(999999911, ppid=999999910, cwd=self.worktree, session=self.TO2)
        apart = self.root / "apart"
        apart.mkdir()
        third = "01a19700-0000-7000-8000-0000000e0003"
        self.make_proc(999999950, comm="bash", ppid=1, cwd=apart)
        self.make_proc(999999951, ppid=999999950, cwd=apart, session=third)
        self.set_pids(999999901, 999999911, 999999951)
        self.set_panes({999999900: ("%81", "agents:4.1"), 999999910: ("%82", "agents:5.1"),
                        999999950: ("%86", "agents:9.1")})
        self.target()
        log = self.root / "PATHS"
        wrap = ('eval "orig_$(declare -f move_to_session_paths)"\n'
                f'move_to_session_paths() {{ echo "$2" >>"{log}"; orig_move_to_session_paths "$@"; }}\n')
        own = self.run_bash(wrap + "cmd_move_plan --to devbox", {"OMP_SESSION_ID": self.TO})
        self.assertEqual(own.returncode, 0, own.stderr)
        self.assertIn("group g-01a19700: 2 session(s)", own.stdout)
        self.assertNotIn(third, own.stdout)
        self.assertEqual(sorted(log.read_text(encoding="utf-8").split()), [self.TO, self.TO2])
        other = self.run_bash("cmd_move_plan --to devbox --group 01a19700-0000-7000-8000-0000000e0003")
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertIn("1 group(s), 1 session(s)", other.stdout)
        self.assertIn(third, other.stdout)
        every = self.run_bash("cmd_move_plan --to devbox --all")
        self.assertIn("2 group(s), 3 session(s)", every.stdout)
        nobody = self.run_bash("cmd_move_plan --to devbox")
        self.assertEqual(nobody.returncode, 1)
        self.assertIn("name one with --group <session>, or plan every group with --all", nobody.stderr)

    def test_an_archived_session_directory_is_copied_once(self) -> None:
        """The archiver leaves one symlink per moved file of a session directory, all into one
        directory of the same name on the cold disk: that directory is one path to copy, not one
        per file (a lead's plan listed 330)."""
        own = self.home / ".omp/agent/sessions/-lane/2026-11-02T10-00-00-000Z_01a19700-0000-7000-8000-0000000e0009"
        own.mkdir(parents=True)
        own.with_suffix(".jsonl").write_text("{}\n", encoding="utf-8")
        cold = self.root / "durable/omp-sessions-moved/-lane" / own.name
        cold.mkdir(parents=True)
        for i in range(3):
            (cold / f"{i}.bash.log").write_text("x\n", encoding="utf-8")
            os.symlink(cold / f"{i}.bash.log", own / f"{i}.bash.log")
        lone = self.root / "elsewhere.jsonl"
        lone.write_text("{}\n", encoding="utf-8")
        os.symlink(lone, own / "Lone.jsonl")
        result = self.run_bash(f'move_to_transcript_paths "{own}.jsonl"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(result.stdout.splitlines()), sorted([
            f"mirror\t{own}.jsonl", f"mirror\t{own}", f"mirror\t{cold}", f"mirror\t{lone}"]))

    def test_the_plan_lists_each_group_s_copy_and_size_and_changes_nothing(self) -> None:
        transcript = self.moving_session()
        self.set_pids(999999901)
        self.set_panes({999999900: ("%81", "agents:4.1")})
        self.target()
        plan = self.run_bash("cmd_move_plan --to devbox --all")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("nothing is changed, copied or sent", plan.stdout)
        self.assertIn("group g-01a19700: 1 session(s)", plan.stdout)
        self.assertIn(f"resume on devbox: /target/agentbox new -e OMP_PROFILE=pbc --dir {self.worktree} --dir {self.lane} -- omp --resume {transcript}", plan.stdout)
        # The mirrored paths are measured; the merged ones are listed unmeasured, since rsync sends
        # only what is newer than the target's copy.
        for path in (transcript, self.durable, self.worktree, self.other):
            self.assertRegex(plan.stdout, rf"\s\d[\d.]*[KMG]?\s+{path}\n")
        for path in (self.lane, self.src / "repo/.git"):
            self.assertRegex(plan.stdout, rf"\s-\s+{path}\n")
        self.assertIn("1 group(s), 1 session(s), 0 refused", plan.stdout)
        self.assertFalse((self.remote / "SSH").exists())
        self.assertFalse(self.plan_dir.exists())
        # The plan writes no job and leaves no index behind (it makes one under the move cache).
        self.assertEqual(list((self.root / "cache/omp/agentbox/move-to").glob("*.json")), [])
        self.assertEqual(list((self.root / "cache/omp/agentbox/move-to/index").glob("run.*")), [])

    def test_a_session_in_a_box_hands_its_move_to_the_host(self) -> None:
        transcript = self.moving_session()
        self.target()
        env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
               "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81"}
        moved = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\ncd "{self.worktree}"\ncmd_move_to --to devbox --accept-orphans', env)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        [member] = json.loads(job.read_text(encoding="utf-8"))["members"]
        self.assertEqual((member["box"], member["pid"], member["resume"]), ("agentbox-0123456789ab", 0, str(transcript)))
        self.assertEqual(member["spec"], ["-e", "OMP_PROFILE=pbc", "--dir", str(self.lane)])
        [call] = [c for c in self.local_tmux.read_text(encoding="utf-8").splitlines() if "run-shell" in c]
        # setsid --fork, not setsid: without the fork the relauncher stays a child of the
        # run-shell job and dies with it as soon as it waits (LANE-E, 2026-11-03).
        self.assertIn(f"run-shell -b -t %81 setsid --fork {AGENTBOX} move --to-run {job}", call)
        # The host's relauncher hangs the box up with docker and moves it as any other.
        write_stub(self.stubs, "docker", '[[ "$1" == inspect ]] && exit 1; printf "%s\\n" "$*" >>"$STUB_DOCKER"; exit 0')
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("kill -s SIGHUP agentbox-0123456789ab", (self.root / "STUB_DOCKER").read_text(encoding="utf-8"))
        self.assertEqual(self.move_log()[0][5], "moved")

    def test_a_box_that_cannot_write_host_paths_moves_to_another_machine_into_one(self) -> None:
        """`move --to` from a --no-host-writes box writes the spec the target's launcher and a
        rollback here each run as `agentbox new <spec>`; without the flag in it the session came
        back with writable host paths on either machine."""
        transcript = self.moving_session()
        self.target()
        env = {"AGENTBOX_BOX": "agentbox-0123456789ab", "AGENTBOX_DIRS": str(self.lane),
               "OMP_SESSION_ID": self.TO, "TMUX_PANE": "%81", "AGENTBOX_NO_HOST_WRITES": "1"}
        # The copy to the other machine is made by a HOST process, which reads the transcript at
        # the name this box uses, so a record in the box's own session store is refused here.
        refused = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\ncd "{self.worktree}"\n'
                                'cmd_move_to --to devbox --accept-orphans', env)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("this box's own session store", refused.stderr)
        self.assertEqual(self.jobs(), [], "no job was written")
        # Under one of the box's --dir paths it moves, and the spec carries the flag.
        kept = self.lane / "sessions" / transcript.name
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(transcript.read_text(encoding="utf-8"), encoding="utf-8")
        transcript = kept
        env["PI_SESSION_FILE"] = str(kept)
        moved = self.run_bash(f'move_own_omp() {{ echo 999999901; }}\nmove_transcript() {{ echo "{kept}"; }}\n'
                              f'cd "{self.worktree}"\ncmd_move_to --to devbox --accept-orphans', env)
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        [job] = self.jobs()
        [member] = json.loads(job.read_text(encoding="utf-8"))["members"]
        self.assertEqual(member["resume"], str(transcript))
        spec = member["spec"]
        self.assertIn("--no-host-writes", spec, spec)
        self.assertNotIn("--", spec, "the spec holds no separator: the flag cannot land after it")
        # The target's launcher line, which the host's relauncher writes from that spec. The
        # flag must be an `agentbox new` option: after the `--` it would go to omp, which does
        # not know it, and the box would be an ordinary one.
        write_stub(self.stubs, "docker", '[[ "$1" == inspect ]] && exit 1; printf "%s\\n" "$*" >>"$STUB_DOCKER"; exit 0')
        run = self.run_bash(f'move_to_run "{job}"')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        [started] = [c for c in (self.remote / "TMUX").read_text(encoding="utf-8").splitlines() if c.startswith("new-")]
        launcher = Path(started.rsplit(" ", 1)[1]).read_text(encoding="utf-8")
        line = next(l for l in launcher.splitlines() if "agentbox new " in l or " new " in l)
        words = shlex.split(line[line.index(" new ") + 1:])
        self.assertIn("--no-host-writes", words[:words.index("--")], line)

    def test_each_move_form_refuses_a_path_that_is_not_a_file(self) -> None:
        """A relaunch of a transcript path that is gone ends the new box, and the end of a box now
        deletes everything in it (dispatch://INFRA-1720, R6). Before, a move could resume such a
        path: move_transcript returned a dangling symlink or a path from the import sweep's
        record where no file is, and in a box the move took PI_SESSION_FILE with no test. Each
        form now tests the path it chose with -f and refuses before it stops omp: on the host
        before the hand-off, in a box before the pane's respawn, and for `--to` before any job is
        written."""
        sid = "01a19700-0000-7000-8000-000000000d77"

        def bad_path(kind: str, where: Path) -> Path:
            path = where / f"2026-10-25T02-17-36-102Z_{sid if where.name != '-lane' else self.METARQ}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(path):
                shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
            if kind == "a dangling symlink":
                path.symlink_to(self.root / "gone.jsonl")
            elif kind == "a directory":
                path.mkdir()
            return path

        kinds = ("a dangling symlink", "a directory", "a path with no file")
        for kind in kinds:
            with self.subTest("move_transcript, on the host", kind=kind):
                held = bad_path(kind, self.home / ".omp/agent/sessions/-lane")
                shutil.rmtree(self.proc, ignore_errors=True)
                self.proc.mkdir()
                self.nested_session(held, cmdline="omp")
                found = self.run_bash(f"move_transcript 1101 {self.METARQ}")
                self.assertEqual((found.returncode, found.stdout), (1, ""), found.stderr)
                refused = self.run_bash('move_own_omp() { echo 1101; }\nmove_image_bytes() { echo 280000000; }\n'
                                        'move_hand_off() { echo HANDED-OFF; }\ncmd_move_self')
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertNotIn("HANDED-OFF", refused.stdout)
                self.assertIn("not a regular file", refused.stderr)
            with self.subTest("move <id> --now, on the host", kind=kind):
                outside = self.run_bash('move_image_bytes() { echo 280000000; }\n'
                                        f'move_hand_off() {{ echo HANDED-OFF; }}\ncmd_move_notify {self.METARQ} --now')
                self.assertNotIn("HANDED-OFF", outside.stdout)
                self.assertIn("cannot be moved", outside.stderr)
                self.assertIn("not a regular file", outside.stderr)
            with self.subTest("move --to, on the host", kind=kind):
                member = self.run_bash(
                    'move_image_bytes() { echo 280000000; }\nmove_to_scan_processes\n'
                    f'MT_ROW[{self.METARQ}]="${{MT_ROW_OF[{self.METARQ}]}}"\n'
                    f'MT_DIRS[{self.METARQ}]="{self.root / "lane"}"\n'
                    f'move_to_member {self.METARQ} devbox')
                self.assertEqual(member.returncode, 1, member.stdout + member.stderr)
                self.assertEqual(member.stdout, "")
                self.assertIn("not a regular file", member.stderr)
            with self.subTest("the --resume argument of an omp that holds no transcript", kind=kind):
                named = bad_path(kind, self.home / ".omp/agent/sessions/-lane")
                shutil.rmtree(self.proc, ignore_errors=True)
                self.proc.mkdir()
                self.nested_session(None, cmdline=f"omp --resume {named}")
                found = self.run_bash(f"move_transcript 1101 {self.METARQ}")
                self.assertEqual((found.returncode, found.stdout), (1, ""), found.stderr)

        self.target()
        in_box = self.home / ".omp/agent/sessions/-work"
        for kind in kinds:
            env = {"AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": f"{self.home}/lane",
                   "OMP_SESSION_ID": sid, "PI_SESSION_FILE": str(bad_path(kind, in_box)), "TMUX_PANE": "%7"}
            with self.subTest("move_self_in_box", kind=kind):
                self.local_tmux.write_text("", encoding="utf-8")
                refused = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', env)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("not a regular file", refused.stderr)
                self.assertIn("nothing was hung up", refused.stderr)
                self.assertNotIn("respawn-pane", self.local_tmux.read_text(encoding="utf-8"))
            with self.subTest("move_to_in_box", kind=kind):
                refused = self.run_bash('move_own_omp() { return 1; }\ncmd_move_to --to devbox --accept-orphans', env)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("not a regular file", refused.stderr)
                self.assertEqual(self.jobs(), [])
        # The control: the same in-box move with the file there respawns the pane.
        good = in_box / f"2026-10-25T02-17-36-102Z_{sid}.jsonl"
        shutil.rmtree(good, ignore_errors=True) if good.is_dir() else good.unlink(missing_ok=True)
        good.write_text("{}\n", encoding="utf-8")
        self.local_tmux.write_text("", encoding="utf-8")
        moved = self.run_bash('move_own_omp() { return 1; }\ncmd_move_self', {
            "AGENTBOX_BOX": "agentbox-aaaaaaaaaaaa", "AGENTBOX_DIRS": f"{self.home}/lane",
            "OMP_SESSION_ID": sid, "PI_SESSION_FILE": str(good), "TMUX_PANE": "%7"})
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("respawn-pane", self.local_tmux.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
