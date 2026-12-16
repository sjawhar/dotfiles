#!/usr/bin/env python3
"""devbox/devbox-reclaim: box-cleanup's daily step for the stale folders nobody claims.

Sami, 2026-12-16 in #fleet-alerts: stop deferring cleanup of files nobody claims; the box is the
agents' workspace. The step deletes a top-level folder of a workspace root only when nothing holds
it, it is no live session's directory, and nothing in it changed inside the age window; it saves
git work no remote has first.

The rules tested here:

  a stale folder is deleted, and the run reports its    test_a_stale_folder_is_deleted_and_reported
  bytes in one reclaimed-bytes line
  a folder a process stands in is kept                  test_a_folder_a_process_stands_in_is_kept
  a folder a process holds a file open in is kept       test_a_folder_a_process_holds_open_is_kept
  a live session's directory, and a folder holding      test_a_live_sessions_dir_is_kept
  one, are kept
  a Legion daemon's state directory and config          test_a_legion_daemons_paths_are_kept
  checkout are kept
  a folder changed inside the window is kept            test_a_folder_changed_inside_the_window_is_kept
  a clone with unpushed commits and uncommitted files   test_unpushed_work_is_bundled_and_tarred_first
  is bundled and tarred, then deleted
  a pushed, clean clone goes without a bundle           test_a_pushed_clean_clone_goes_without_a_bundle
  a container's bind mount of a folder keeps it         test_a_container_bind_mount_keeps_the_folder
  a filesystem mounted inside a folder keeps it         test_a_mount_inside_a_folder_keeps_it
  a dry run deletes nothing and reports zero            test_a_dry_run_deletes_nothing_and_reports_zero
  a session list that cannot be read deletes nothing    test_an_unreadable_session_list_deletes_nothing
  a bind mount's source and a folder with a mount in    test_mounts_in_a_namespace_keep_their_folders
  it are kept, in a real mount namespace
  box-cleanup runs it daily, with --apply               test_box_cleanup_runs_it_daily

Technique: the real script against scratch trees (DEVBOX_RECLAIM_SCRATCH, DEVBOX_RECLAIM_NVME and
HOME), with an age window of seconds (DEVBOX_RECLAIM_AGE_HOURS) that the trees are made older than
before the run, and a stand-in envoy CLI (DEVBOX_RECLAIM_ENVOY) that lists the live sessions. Real
processes hold folders through the real /proc. A container is played by a scratch /proc
(DEVBOX_RECLAIM_PROC) whose process has a mount table binding the folder at /work: another user's
process shows nothing else, so its mount table is what keeps the folder; the same /proc's pid 1
has a filesystem mounted inside another folder. The namespace test makes the same two mounts for
real, in a user and mount namespace of its own (`unshare -rm`). Every verdict is read from the
run's log in DEVBOX_RECLAIM_STATE.
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from typing import ClassVar, cast, final

DEVBOX = Path(__file__).resolve().parents[2] / "devbox"
SCRIPT = DEVBOX / "devbox-reclaim"
USER = pwd.getpwuid(os.getuid()).pw_name
WINDOW = 4  # the age window a run gets, in seconds
AGED = WINDOW + 2  # how long a tree waits after it is made, so it is older than the window
GIT = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
       "-c", "init.defaultBranch=main"]
HOLDER = """
import sys
f = open(sys.argv[1], "rb")
print("ready", flush=True)
sys.stdin.read()
"""


def unshare_works() -> bool:
    """Can this user mount a tmpfs in a user and mount namespace of its own?"""
    if shutil.which("unshare") is None:
        return False
    return subprocess.run(
        ["unshare", "-rm", "sh", "-c", 'd=$(mktemp -d) && mount -t tmpfs none "$d" && umount "$d" && rmdir "$d"'],
        capture_output=True, check=False,
    ).returncode == 0


def located(path: Path) -> tuple[str, str]:
    """(major:minor, path from its filesystem's root) of PATH, read from this process's mount table:
    what a container's mount table names as the source of a bind mount of PATH."""
    real = os.path.realpath(path)
    best: tuple[str, str, str] | None = None
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        mountpoint = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        if (mountpoint == "/" or real == mountpoint or real.startswith(mountpoint + "/")) and (
                best is None or len(mountpoint) >= len(best[0])):
            best = (mountpoint, fields[2], fields[3])
    assert best is not None
    mountpoint, dev, root = best
    rest = real if mountpoint == "/" else real[len(mountpoint):]
    return dev, "/" + "/".join(part for part in (root.strip("/"), rest.strip("/")) if part)


def git(*args: str, cwd: Path) -> None:
    result = subprocess.run([*GIT, *args], cwd=cwd, check=False, capture_output=True, text=True,
                            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    assert result.returncode == 0, f"git {' '.join(args)} exited {result.returncode}: {result.stdout}{result.stderr}"


@final
class World:
    """One scratch box: its two disks, a home, and a stand-in envoy CLI."""

    def __init__(self, base: Path, name: str) -> None:
        self.root = base / name
        self.home = self.root / "home"
        self.scratch = self.root / "scratch"
        self.nvme = self.root / "nvme"
        self.state = self.root / "state"
        self.saved = self.nvme / USER / "reclaimed-git"
        self.envoy = self.root / "envoy"
        for where in (self.home / "src", self.home / ".cache", self.scratch, self.nvme / USER / "worktrees"):
            where.mkdir(parents=True)
        self.sessions([])

    def folder(self, rel: str, files: dict[str, bytes] | None = None) -> Path:
        path = self.root / rel
        path.mkdir(parents=True)
        for name, data in (files or {"notes.txt": b"x" * 5000}).items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            _ = (path / name).write_bytes(data)
        return path

    def sessions(self, dirs: list[Path], fail: bool = False) -> None:
        """What the stand-in `envoy ps --json --local --sub-agents` prints, or a failure."""
        rows = ", ".join(f'{{"session_id": "s{i}", "dir": "{d}"}}' for i, d in enumerate(dirs))
        body = 'echo "envoy: the listener did not answer" >&2; exit 3' if fail else f"cat <<'EOF'\n[{rows}]\nEOF"
        _ = self.envoy.write_text(f'#!/bin/sh\n[ "$*" = "ps --json --local --sub-agents" ] || exit 9\n{body}\n',
                                  encoding="utf-8")
        self.envoy.chmod(0o755)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=300, check=False,
            cwd=self.root, stdin=subprocess.DEVNULL,
            env={**os.environ, "HOME": str(self.home), "DEVBOX_RECLAIM_SCRATCH": str(self.scratch),
                 "DEVBOX_RECLAIM_NVME": str(self.nvme), "DEVBOX_RECLAIM_STATE": str(self.state),
                 "DEVBOX_RECLAIM_ENVOY": str(self.envoy), "DEVBOX_RECLAIM_AGE_HOURS": f"{WINDOW / 3600:.6f}",
                 # This machine's own IO pressure must not decide a test.
                 "DEVBOX_RECLAIM_IO_PRESSURE_MAX": "100", **env})

    def verdicts(self) -> dict[str, tuple[str, int, str]]:
        """The last --apply run's log: each entry's path, with its action, bytes and reason."""
        logs = sorted(self.state.glob("*.tsv"))
        assert logs, f"no log in {self.state}"
        found: dict[str, tuple[str, int, str]] = {}
        for line in logs[-1].read_text(encoding="utf-8").splitlines():
            action, size, path, why = line.split("\t")
            found[path] = (action, int(size), why)
        return found


def reclaimed(out: str) -> int:
    lines = [line for line in out.splitlines() if "reclaimed-bytes:" in line]
    assert len(lines) == 1, out
    return int(lines[0].rsplit(":", 1)[1])


def stop(process: subprocess.Popen[str]) -> None:
    process.kill()
    _ = process.wait()


@final
class StaleStepTest(unittest.TestCase):
    """Three scratch boxes made together and aged once, then each run once."""

    base: ClassVar[Path]
    a: ClassVar[World]
    b: ClassVar[World]
    c: ClassVar[World]
    results: ClassVar[dict[str, subprocess.CompletedProcess[str]]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.base = Path(tempfile.mkdtemp(prefix="devbox-reclaim-test."))
        cls.addClassCleanup(shutil.rmtree, cls.base, ignore_errors=True)
        a = cls.a = World(cls.base, "a")
        _ = a.folder("home/src/stale-checkout")
        stander = a.folder("nvme/" + USER + "/worktrees/stood-in")
        opened = a.folder("nvme/" + USER + "/worktrees/held-open")
        _ = a.folder("home/src/live-session/sub")
        _ = a.folder("home/.cache/session-here")
        a.sessions([a.home / "src/live-session/sub", a.home / ".cache/session-here"])
        legion_state = a.folder("nvme/" + USER + "/legion-state")
        legion_config = a.folder("home/src/legion-config", {"config.yaml": b"name: test\n"})
        git("init", str(legion_config), cwd=a.root)
        registry = a.home / ".local/state/legion/legions.json"
        registry.parent.mkdir(parents=True)
        _ = registry.write_text(f'[{{"stateDir": "{legion_state}", "configPath": "{legion_config}/config.yaml"}}]',
                                encoding="utf-8")

        for name in ("unpushed", "pushed"):
            remote, clone = a.root / f"{name}.git", a.home / "src" / name
            git("init", "--bare", str(remote), cwd=a.root)
            git("clone", str(remote), str(clone), cwd=a.root)
            _ = (clone / "a.txt").write_text("one\n", encoding="utf-8")
            git("add", "a.txt", cwd=clone)
            git("commit", "-m", "one", cwd=clone)
            git("push", "origin", "main", cwd=clone)
        unpushed = a.home / "src/unpushed"
        _ = (unpushed / "b.txt").write_text("two\n", encoding="utf-8")
        git("add", "b.txt", cwd=unpushed)
        git("commit", "-m", "two, never pushed", cwd=unpushed)
        _ = (unpushed / "a.txt").write_text("changed\n", encoding="utf-8")
        _ = (unpushed / "c.txt").write_text("new\n", encoding="utf-8")

        b = cls.b = World(cls.base, "b")
        boxed = b.folder("nvme/" + USER + "/worktrees/boxed")
        _ = b.folder("home/src/control")
        mounted = b.folder("home/src/mounted", {"mnt/.keep": b""})
        proc = b.root / "proc"
        (proc / "1").mkdir(parents=True)
        # This box's own mount table, and a filesystem mounted inside one folder.
        _ = (proc / "1" / "mountinfo").write_text(
            Path("/proc/self/mountinfo").read_text(encoding="utf-8")
            + f"999 1 0:998 / {mounted / 'mnt'} rw,relatime - tmpfs none rw\n", encoding="utf-8")
        dev, rel = located(boxed)
        (proc / "4242").mkdir()
        _ = (proc / "4242" / "mountinfo").write_text(
            f"900 1 0:999 / / rw,relatime - overlay overlay rw\n901 900 {dev} {rel} /work rw,relatime - ext4 /dev/x rw\n",
            encoding="utf-8")

        c = cls.c = World(cls.base, "c")
        _ = c.folder("home/src/stale-checkout")
        c.sessions([], fail=True)

        stander_proc = subprocess.Popen(["sleep", "600"], cwd=stander, stdin=subprocess.DEVNULL, text=True)
        cls.addClassCleanup(stop, stander_proc)
        opener = subprocess.Popen([sys.executable, "-c", HOLDER, str(opened / "notes.txt")], cwd=a.root,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        cls.addClassCleanup(stop, opener)
        assert opener.stdout is not None
        ready = cast(str, opener.stdout.readline())
        assert ready.strip() == "ready"
        time.sleep(AGED)

        _ = a.folder("home/.cache/fresh")
        cls.results = {"a": a.run("--apply"), "b-dry": b.run("--dry-run", DEVBOX_RECLAIM_PROC=str(proc))}
        cls.results["b"] = b.run("--apply", DEVBOX_RECLAIM_PROC=str(proc))
        cls.results["c"] = c.run("--apply")

    def result(self, name: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        result = self.results[name]
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def kept(self, world: World, rel: str, reason: str) -> None:
        path = world.root / rel
        self.assertTrue(path.is_dir(), f"{path} was deleted:\n{self.results}")
        action, _, why = world.verdicts()[str(path)]
        self.assertTrue(action.startswith("keep"), (action, why))
        self.assertIn(reason, why)

    def test_a_stale_folder_is_deleted_and_reported(self) -> None:
        result = self.result("a")
        path = self.a.home / "src/stale-checkout"
        self.assertFalse(path.exists(), result.stdout)
        verdicts = self.a.verdicts()
        self.assertEqual(verdicts[str(path)][0], "deleted")
        deleted = sum(size for action, size, _ in verdicts.values() if action == "deleted")
        self.assertGreater(verdicts[str(path)][1], 0)
        self.assertEqual(reclaimed(result.stdout), deleted)

    def test_a_folder_a_process_stands_in_is_kept(self) -> None:
        _ = self.result("a")
        self.kept(self.a, f"nvme/{USER}/worktrees/stood-in", "cwd")

    def test_a_folder_a_process_holds_open_is_kept(self) -> None:
        _ = self.result("a")
        self.kept(self.a, f"nvme/{USER}/worktrees/held-open", "open")

    def test_a_live_sessions_dir_is_kept(self) -> None:
        _ = self.result("a")
        self.kept(self.a, "home/src/live-session", "the directory of a live Envoy session")
        self.kept(self.a, "home/.cache/session-here", "the directory of a live Envoy session")

    def test_a_legion_daemons_paths_are_kept(self) -> None:
        _ = self.result("a")
        self.kept(self.a, f"nvme/{USER}/legion-state", "the state directory of a Legion daemon")
        self.kept(self.a, "home/src/legion-config", "the config checkout of a Legion daemon")

    def test_a_folder_changed_inside_the_window_is_kept(self) -> None:
        _ = self.result("a")
        self.kept(self.a, "home/.cache/fresh", "window")

    def test_unpushed_work_is_bundled_and_tarred_first(self) -> None:
        result = self.result("a")
        clone = self.a.home / "src/unpushed"
        self.assertFalse(clone.exists(), result.stdout)
        action, _, why = self.a.verdicts()[str(clone)]
        self.assertEqual(action, "deleted")
        bundles = list(self.a.saved.glob("*unpushed*.bundle"))
        archives = list(self.a.saved.glob("*unpushed*.uncommitted.tgz"))
        self.assertEqual(len(bundles), 1, list(self.a.saved.iterdir()))
        self.assertEqual(len(archives), 1, list(self.a.saved.iterdir()))
        self.assertIn(str(bundles[0]), why)
        self.assertIn(str(archives[0]), why)

        restored = self.a.root / "restored"
        git("clone", str(bundles[0]), str(restored), cwd=self.a.root)
        log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=restored, capture_output=True, text=True,
                             check=True).stdout
        self.assertEqual(log.split("\n")[:2], ["two, never pushed", "one"])
        with tarfile.open(archives[0]) as tar:
            files = {member.name: tar.extractfile(member).read() for member in tar.getmembers()  # pyright: ignore[reportOptionalMemberAccess]
                     if member.isfile()}
        self.assertEqual(files, {"a.txt": b"changed\n", "c.txt": b"new\n"})

    def test_a_pushed_clean_clone_goes_without_a_bundle(self) -> None:
        result = self.result("a")
        clone = self.a.home / "src/pushed"
        self.assertFalse(clone.exists(), result.stdout)
        action, _, why = self.a.verdicts()[str(clone)]
        self.assertEqual((action, why), ("deleted", ""))
        self.assertEqual(list(self.a.saved.glob("*_src_pushed.*")), [])

    def test_a_container_bind_mount_keeps_the_folder(self) -> None:
        result = self.result("b")
        self.kept(self.b, f"nvme/{USER}/worktrees/boxed", "the source of a mount at /work")
        self.assertFalse((self.b.home / "src/control").exists(), result.stdout)
        self.assertGreater(reclaimed(result.stdout), 0)

    def test_a_mount_inside_a_folder_keeps_it(self) -> None:
        _ = self.result("b")
        self.kept(self.b, "home/src/mounted", f"a mount at {self.b.home / 'src/mounted/mnt'}")

    def test_a_dry_run_deletes_nothing_and_reports_zero(self) -> None:
        result = self.result("b-dry")
        self.assertEqual(reclaimed(result.stdout), 0)
        self.assertIn(f"would delete {self.b.home / 'src/control'} (", result.stdout)
        self.assertIn(f"keep {self.b.nvme / USER / 'worktrees/boxed'} (keep-held: in use: the source of a mount",
                      result.stdout)

    def test_an_unreadable_session_list_deletes_nothing(self) -> None:
        result = self.result("c", code=1)
        self.assertTrue((self.c.home / "src/stale-checkout").is_dir(), result.stdout)
        self.assertEqual(reclaimed(result.stdout), 0)
        self.assertIn("envoy ps exited 3: envoy: the listener did not answer", result.stdout)


@final
@unittest.skipUnless(unshare_works(), "needs a user and mount namespace (`unshare -rm`) to mount in")
class MountNamespaceTest(unittest.TestCase):
    def test_mounts_in_a_namespace_keep_their_folders(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="devbox-reclaim-test."))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        world = World(base, "w")
        bound = world.folder("home/src/bound")
        mounted = world.folder("home/src/mounted", {"mnt/.keep": b""})
        _ = world.folder("home/src/control")
        elsewhere = world.folder("elsewhere")
        time.sleep(AGED)
        script = 'mount --bind "$1" "$2" && mount -t tmpfs none "$3" && exec "$4" "$5" --apply'
        result = subprocess.run(
            ["unshare", "-rm", "sh", "-c", script, "sh", str(bound), str(elsewhere), str(mounted / "mnt"),
             sys.executable, str(SCRIPT)],
            capture_output=True, text=True, timeout=300, check=False, cwd=world.root, stdin=subprocess.DEVNULL,
            env={**os.environ, "HOME": str(world.home), "DEVBOX_RECLAIM_SCRATCH": str(world.scratch),
                 "DEVBOX_RECLAIM_NVME": str(world.nvme), "DEVBOX_RECLAIM_STATE": str(world.state),
                 "DEVBOX_RECLAIM_ENVOY": str(world.envoy), "DEVBOX_RECLAIM_AGE_HOURS": f"{WINDOW / 3600:.6f}",
                 "DEVBOX_RECLAIM_IO_PRESSURE_MAX": "100"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        verdicts = world.verdicts()
        self.assertEqual(verdicts[str(world.home / "src/control")][0], "deleted", result.stdout)
        self.assertTrue(bound.is_dir() and mounted.is_dir(), result.stdout)
        self.assertIn("the source of a mount at", verdicts[str(bound)][2])
        self.assertIn(f"a mount at {mounted / 'mnt'}", verdicts[str(mounted)][2])


@final
class BoxCleanupStepTest(unittest.TestCase):
    def test_box_cleanup_runs_it_daily(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root),
               "XDG_STATE_HOME": str(root / "xdg-state"), "XDG_CONFIG_HOME": str(root / "xdg-config"),
               "BOX_CLEANUP_STATE": str(root / "state.json"), "BOX_CLEANUP_LOG": str(root / "log.jsonl"),
               "BOX_CLEANUP_DF": f"echo {root} 500000000000 1000000000000",
               "BOX_CLEANUP_ENVOY_URL": "http://127.0.0.1:9"}
        result = subprocess.run(["bash", str(DEVBOX / "box-cleanup"), "--dry-run", "--only", "devbox-reclaim"],
                                env=env, capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = [line.strip() for line in result.stdout.splitlines()]
        self.assertTrue(any(re.fullmatch(r"devbox-reclaim +DEVBOX_RECLAIM_RUN_SECONDS=1500 \S+/devbox-reclaim --apply",
                                         line) for line in lines), result.stdout)
        self.assertTrue(any(line.startswith("minimum interval 86400s;") for line in lines), result.stdout)


if __name__ == "__main__":
    _ = unittest.main()
