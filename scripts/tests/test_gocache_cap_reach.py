#!/usr/bin/env python3
"""devbox/gocache-cap holds each cache to the line of the go commands certain to use it.

At 12:00Z on 2026-12-16 sami-devbox held 510 GB in 730 Go build caches, one or more per worktree.
One go command 25 min old drew the line for all of them and held 52 GB back, though a go command
builds in one cache. Each cache's line is now drawn by the oldest running go command that uses it,
where that is certain: in this mount namespace, the cache GOCACHE names in the command's environment
or in the one GOCACHE line of its unchanged go env file; in an agent box's namespace, the caches its
mounts show it. Everything else (relative or symlinked paths, missing or changed files, GOROOT and
the toolchain's go.env, Go's default) is not worked out: the command then holds every cache, as
every command did before. No cache is removed whole; only entries behind a line go.

Technique: the ps, go and df stubs and the scratch /proc of test_gocache_cap_guard. MOUNTINFO is this
process's mount table, and each stubbed process gets a mount table, a root, a working directory and
an environment of its own in the scratch /proc.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from scripts.tests.test_gocache_cap_guard import BOX_UID, DEVBOX, HOUR, MIN, SELF, Harness, go
from scripts.tests.test_gocache_cap_low_space import HALF_FULL, NEARLY_FULL, OVER_THE_CAP
from scripts.tests.test_session_scratch_reap import unshare_works

# This namespace's mount table: one filesystem at /, mount id 21.
HOST_MOUNTS = "21 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
LONG = 2 * HOUR  # a go command running this long holds everything newer than 3 h 10 min.
HELD_EVERYWHERE = "the oldest running go command (pid 4242, 7200s old) kept everything newer than "


class GocacheCapReach(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.scratch = self.root / "scratch"
        self.lane_a = self.make_cache(self.scratch / "wt-a" / "gocache")
        self.lane_b = self.make_cache(self.scratch / "wt-b" / "gocache")
        # Not "b1": a directory named with two hex digits is an entry directory, which the search skips.
        self.box = self.make_cache(self.scratch / "box-cache" / "box1" / "go-build")
        self.home = self.root / "home"
        self.home.mkdir()
        mounts = self.root / "mountinfo"
        _ = mounts.write_text(HOST_MOUNTS, encoding="utf-8")
        # The toolchains listed for this pass: those under toolchains/. Every go command runs from
        # go1.27.3's bin/go unless a test says otherwise.
        self.env.update(GOCACHE_CAP_ROOTS=str(self.scratch), MOUNTINFO=str(mounts),
                        GOCACHE_CAP_TOOLCHAINS=f"{self.root}/toolchains/*")
        self.toolchain = self.make_toolchain(self.root / "toolchains" / "go1.27.3")
        self.df = f"{self.scratch} {NEARLY_FULL}\n"

    def make_toolchain(self, root: Path, go_env: str | None = "GOPROXY=https://proxy.golang.org,direct\n",
                       layout: str = "bin/go") -> Path:
        """A Go root with an executable at LAYOUT and, unless GO_ENV is None, a go.env, dated before the
        go command started. Returns the executable."""
        exe = root / layout
        exe.parent.mkdir(parents=True)
        exe.touch()
        if go_env is not None:
            _ = (root / "go.env").write_text(go_env, encoding="utf-8")
            self.settle(root / "go.env")
        self.settle(root)
        return exe

    def process(self, pid: int, mounts: str, root: str = "/", cwd: bool = True, exe: Path | None = None,
                environ: dict[str, str] | None = None) -> None:
        """Give stubbed process PID a mount table, a root, a working directory unless CWD is false, an
        executable (EXE, else the listed go1.27.3), and, if ENVIRON is given, an environment."""
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        _ = (directory / "mountinfo").write_text(mounts, encoding="utf-8")
        (directory / "root").symlink_to(root)
        if cwd:
            (directory / "cwd").symlink_to(self.root)
        if not os.path.lexists(directory / "exe"):
            (directory / "exe").symlink_to(exe or self.toolchain)
        if environ is not None:
            _ = (directory / "environ").write_bytes(b"".join(f"{k}={v}\0".encode() for k, v in environ.items()))

    def host_go(self, pid: int, age: int, **environ: str) -> str:
        """A go command in this mount namespace whose environment this user can read."""
        self.process(pid, HOST_MOUNTS, environ=environ)
        return go(age, pid=pid)

    def box_go(self, pid: int, age: int, extra: str = "") -> str:
        """A go command in an agent box: its own root, on an overlay of a directory that holds no cache,
        the box's cache directory bound in, and no environment this user can read."""
        (self.root / "image").mkdir(exist_ok=True)
        self.process(pid, f"900 800 0:300 / / rw - overlay overlay rw,lowerdir={self.root.resolve()}/image\n"
                          f"901 900 8:1 {self.box.parent} /home/ubuntu/.cache rw - ext4 /dev/sda1 rw\n"
                          "902 900 0:5 / /proc rw - proc proc rw\n" + extra)
        return go(age, pid=pid, uid=BOX_UID)

    @staticmethod
    def settle(*paths: Path) -> None:
        """Date PATHS 3 hours back, before the 2-hour-old go command started: it reads its env file as it
        starts, so one changed since then cannot say what it read."""
        then = time.time() - 3 * HOUR
        for path in paths:
            os.utime(path, (then, then))

    def env_file(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")
        self.settle(path, path.parent)
        return path

    def test_a_go_command_holds_back_only_the_cache_it_builds_in(self) -> None:
        # Under the low-space mark: the 120-min floor, and a 2-hour-old command's line 3 h 10 min back.
        built = self.entry("old-d", 130 * MIN, cache=self.lane_a)
        other = self.entry("old-d", 130 * MIN, size=37, cache=self.lane_b)
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_a)),
                         STUB_DF_TABLE=f"{self.scratch} {HALF_FULL}\n", **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(built.exists(), r.stdout)
        self.assertFalse(other.exists(), r.stdout)
        self.assertIn(HELD_EVERYWHERE, r.stdout)
        self.assertIn(" in the one cache it can reach", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 37\n", r.stdout)

    def test_one_long_build_in_one_worktree_no_longer_holds_back_the_others(self) -> None:
        # The 12:00Z case: a go command 25 min old in worktree A draws its line 95 min back, in A only.
        held = self.entry("held-d", 80 * MIN, cache=self.lane_a)
        other = self.entry("old-d", 80 * MIN, size=11, cache=self.lane_b)
        boxed = self.entry("old-d", 80 * MIN, size=13, cache=self.box)
        r = self.run_cap(SELF + self.host_go(4242, 25 * MIN, GOCACHE=str(self.lane_a)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(held.exists(), r.stdout)
        self.assertFalse(other.exists(), r.stdout)
        self.assertFalse(boxed.exists(), r.stdout)
        self.assertIn("lose every entry unused for 70 min (up to 95 min in a cache a running go command can reach)",
                      r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 24\n", r.stdout)

    def named(self, case: str) -> tuple[dict[str, str], Path]:
        """A go command's environment for one certain way it names its cache, and that cache."""
        if case == "GOCACHE":
            return {"GOCACHE": str(self.lane_b)}, self.lane_b
        if case == "GOCACHE, and GOROOT its toolchain's root":
            return {"GOCACHE": str(self.lane_b), "GOROOT": str(self.toolchain.parent.parent)}, self.lane_b
        if case == "GOCACHE, beside a go env file without GOCACHEPROG":
            _ = self.env_file(self.home / ".config" / "go" / "env", "GOPRIVATE=x\n")
            return {"GOCACHE": str(self.lane_b), "HOME": str(self.home)}, self.lane_b
        if case == "GOCACHE, with no go env file since before it started":
            self.settle(self.home)
            return {"GOCACHE": str(self.lane_b), "HOME": str(self.home)}, self.lane_b
        if case == "the go env file":
            _ = self.env_file(self.home / ".config" / "go" / "env", f"GOPRIVATE=x\nGOCACHE={self.lane_b}\n")
            return {"HOME": str(self.home)}, self.lane_b
        path = self.env_file(self.root / "goenv" / "env", f"GOCACHE={self.lane_b}\n")
        return {"GOENV": str(path), "HOME": "/nowhere"}, self.lane_b

    def test_the_cache_a_running_go_command_names_keeps_its_line(self) -> None:
        for case in ("GOCACHE", "GOCACHE, beside a go env file without GOCACHEPROG",
                     "GOCACHE, with no go env file since before it started", "GOCACHE, and GOROOT its toolchain's root",
                     "the go env file", "GOENV"):
            with self.subTest(case=case):
                environ, kept = self.named(case)
                held = self.entry("held-d", 100 * MIN, cache=kept)
                other = self.entry("old-d", 100 * MIN, cache=self.lane_a)
                r = self.run_cap(SELF + self.host_go(4242, LONG, **environ), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists(), r.stdout)
                self.assertFalse(other.exists(), r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_go_command_in_an_agent_box_holds_only_the_caches_its_mounts_show_it(self) -> None:
        # Its environment cannot be read, and its paths are its own anyway: the box's cache directory
        # is bound in, so that cache keeps the box command's line; the worktree caches do not.
        boxed = self.entry("held-d", 100 * MIN, cache=self.box)
        lane = self.entry("old-d", 100 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF + self.box_go(777, LONG), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(boxed.exists(), r.stdout)
        self.assertFalse(lane.exists(), r.stdout)

    def test_a_mount_table_longer_than_one_environment_string_is_read_whole(self) -> None:
        # Linux takes at most 128 KiB in one argument or environment string.
        many = "".join(f"{1000 + i} 900 0:{2000 + i} / /m/{i:04d} rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k\n"
                       for i in range(3000))
        self.assertGreater(len(many), 128 * 1024)
        boxed = self.entry("held-d", 100 * MIN, cache=self.box)
        lane = self.entry("old-d", 100 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF + self.box_go(777, LONG, extra=many), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(boxed.exists(), r.stdout)
        self.assertFalse(lane.exists(), r.stdout)

    def uncertain(self, case: str) -> str:
        """The ps row of a 2-hour-old go command whose cache is not certain, set up in the scratch /proc."""
        sdk = self.root / "sdk"
        env_file = self.home / ".config" / "go" / "env"
        home = {"HOME": str(self.home)}
        if case == "an unreadable environment":
            self.process(4242, HOST_MOUNTS)
        elif case == "an unreadable working directory":
            self.process(4242, HOST_MOUNTS, cwd=False, environ={"GOCACHE": str(self.lane_a)})
        elif case == "another root":
            self.process(4242, HOST_MOUNTS, root=str(self.root), environ={"GOCACHE": str(self.lane_a)})
        elif case == "a box with a filesystem this namespace lacks":
            return self.box_go(4242, LONG, extra="903 900 0:77 / /work rw - nfs4 server:/export rw\n")
        elif case == "a relative GOCACHE":
            return self.host_go(4242, LONG, GOCACHE="scratch/wt-a/gocache")
        elif case == "a symlinked GOCACHE":
            (self.root / "link").symlink_to(self.lane_a)
            return self.host_go(4242, LONG, GOCACHE=str(self.root / "link"))
        elif case == "GOCACHEPROG":
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), GOCACHEPROG="/usr/bin/cacheprog")
        elif case == "GOCACHE set twice":
            self.process(4242, HOST_MOUNTS)
            _ = (self.proc / "4242" / "environ").write_bytes(f"GOCACHE={self.lane_a}\0GOCACHE={self.lane_b}\0".encode())
        elif case == "GOENV=off":
            return self.host_go(4242, LONG, GOENV="off", **home)
        elif case == "a symlinked GOENV":
            real = self.env_file(self.root / "goenv" / "env", f"GOCACHE={self.lane_a}\n")
            (self.root / "goenv-link").symlink_to(real)
            return self.host_go(4242, LONG, GOENV=str(self.root / "goenv-link"))
        elif case == "a relative GOENV":
            _ = self.env_file(self.root / "goenv" / "env", f"GOCACHE={self.lane_a}\n")
            return self.host_go(4242, LONG, GOENV="goenv/env")
        elif case == "a missing go env file, so Go's default decides":
            self.settle(self.home)
            return self.host_go(4242, LONG, **home)
        elif case == "a go env file changed since the command started":
            env_file.parent.mkdir(parents=True)
            _ = env_file.write_text(f"GOCACHE={self.lane_a}\n", encoding="utf-8")
            return self.host_go(4242, LONG, **home)
        elif case == "no GOCACHE line, so the toolchain's go.env decides":
            (sdk / "bin").mkdir(parents=True)
            _ = self.env_file(sdk / "go.env", f"GOCACHE={self.lane_a}\n")
            _ = self.env_file(env_file, f"GOROOT={sdk}\n")
            return self.host_go(4242, LONG, **home)
        elif case == "a missing go.env":
            _ = self.env_file(env_file, f"GOROOT={self.root / 'nosdk'}\n")
            return self.host_go(4242, LONG, **home)
        elif case == "a relative GOROOT":
            _ = self.env_file(env_file, "GOROOT=sdk\n")
            return self.host_go(4242, LONG, **home)
        elif case == "GOROOT in the environment and the go env file differ":
            _ = self.env_file(env_file, f"GOROOT={self.root / 'one'}\n")
            return self.host_go(4242, LONG, GOROOT=str(self.root / "two"), **home)
        elif case == "two GOCACHE lines":
            _ = self.env_file(env_file, f"GOCACHE={self.lane_b}\nGOCACHE={self.lane_a}\n")
            return self.host_go(4242, LONG, **home)
        elif case == "an empty GOCACHE line":
            _ = self.env_file(env_file, "GOCACHE=\n")
            return self.host_go(4242, LONG, **home)
        elif case == "an unreadable executable":
            (self.proc / "4242").mkdir()
            (self.proc / "4242" / "exe").touch()  # not a link: readlink fails, as for another user's
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a))
        elif case == "a go env file rewritten while it is read":
            # It said lane B when the command started; it says lane A by the time it is read.
            self.swap(self.env_file(env_file, f"GOCACHE={self.lane_b}\n"), f"GOCACHE={self.lane_a}\n")
            return self.host_go(4242, LONG, **home)
        elif case == "GOCACHE in the environment, GOCACHEPROG in the go env file":
            _ = self.env_file(env_file, "GOCACHEPROG=/usr/local/bin/cacheprog\n")
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), **home)
        elif case == "its toolchain's go.env names GOCACHEPROG":
            _ = self.env_file(self.toolchain.parent.parent / "go.env", "GOCACHEPROG=/usr/local/bin/cacheprog\n")
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a))
        elif case == "its toolchain's go.env removed since it started":
            # What it read there, a GOCACHEPROG perhaps, cannot be told: a missing go.env is not "none".
            (self.toolchain.parent.parent / "go.env").unlink()
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a))
        elif case == "its toolchain's go.env changed since it started":
            _ = (self.toolchain.parent.parent / "go.env").write_text("GOTOOLCHAIN=auto\n", encoding="utf-8")
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a))
        elif case == "a toolchain laid out as bin/GOOS_GOARCH/go":
            exe = self.make_toolchain(self.root / "toolchains" / "cross", layout="bin/linux_amd64/go")
            self.process(4242, HOST_MOUNTS, exe=exe, environ={"GOCACHE": str(self.lane_a)})
            return go(LONG)
        elif case == "a toolchain not in the list":
            exe = self.make_toolchain(self.root / "custom-sdk")
            self.process(4242, HOST_MOUNTS, exe=exe, environ={"GOCACHE": str(self.lane_a)})
            return go(LONG)
        elif case == "GOROOT in the environment is another toolchain":
            other = self.make_toolchain(self.root / "toolchains" / "go1.26.0").parent.parent
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), GOROOT=str(other))
        elif case == "a GOROOT line in the go env file":
            _ = self.env_file(env_file, f"GOROOT={self.toolchain.parent.parent}\n")
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), **home)
        elif case == "its toolchain's go.env is a symlink":
            # The link is older than the command; what it points at was rewritten since. A stat of the
            # link would pass, while the go command read whatever the link pointed at then.
            real = self.root / "elsewhere" / "go.env"
            real.parent.mkdir()
            _ = real.write_text("GOPROXY=off\n", encoding="utf-8")
            go_env = self.toolchain.parent.parent / "go.env"
            go_env.unlink()
            go_env.symlink_to(real)
            then = time.time() - 3 * HOUR
            os.utime(go_env, (then, then), follow_symlinks=False)
            self.settle(go_env.parent)
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a))
        elif case == "a value in its environment holds a newline":
            # Sol's probe at c0a53ab6: GOENV named a file whose path has a newline in it; cut at the
            # newline, it named another file, which said lane A.
            prefix = self.env_file(self.root / "goenv" / "env", f"GOCACHE={self.lane_a}\n")
            return self.host_go(4242, LONG, GOENV=f"{prefix}\nrest")
        elif case == "an executable whose path ends in a newline":
            self.process(4242, HOST_MOUNTS, exe=Path(f"{self.toolchain}\n"), environ={"GOCACHE": str(self.lane_a)})
            return go(LONG)
        elif case == "a root of / and a newline":
            self.process(4242, HOST_MOUNTS, root="/\n", environ={"GOCACHE": str(self.lane_a)})
            return go(LONG)
        elif case == "a carriage return in the go env file":
            _ = self.env_file(env_file, f"GOCACHE={self.lane_a}\r\n")
            return self.host_go(4242, LONG, **home)
        elif case == "a NUL byte in the go env file":
            env_file.parent.mkdir(parents=True)
            _ = env_file.write_bytes(f"GOCACHE={self.lane_a}\0x\n".encode())
            self.settle(env_file, env_file.parent)
            return self.host_go(4242, LONG, **home)
        elif case == "an export GOCACHE line in the go env file":
            _ = self.env_file(env_file, f"export GOCACHE={self.lane_b}\nGOCACHE={self.lane_a}\n")
            return self.host_go(4242, LONG, **home)
        elif case == "a space before = on a GOCACHEPROG line":
            _ = self.env_file(env_file, "GOCACHEPROG =/usr/local/bin/cacheprog\n")
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), **home)
        elif case == "a GOCACHE with a trailing space":
            return self.host_go(4242, LONG, GOCACHE=f"{self.lane_a} ")
        elif case == "a relative GOROOT in the environment":
            return self.host_go(4242, LONG, GOCACHE=str(self.lane_a), GOROOT="toolchains/go1.27.3")
        return go(LONG)

    def swap(self, path: Path, text: str) -> None:
        """Make `cat` put TEXT in PATH, as a new file, just before it reads it, once."""
        real = shutil.which("cat")
        assert real is not None
        stub = self.root / "bin" / "cat"
        _ = stub.write_text(f"""#!/bin/bash
[[ "$1" == -- ]] && shift
if [[ "$1" == "{path}" && ! -e "{self.root}/swapped" ]]; then
    : >"{self.root}/swapped"
    printf '%s' '{text}' >"$1.new"
    mv "$1.new" "$1"
fi
exec {real} "$@"
""", encoding="utf-8")
        stub.chmod(0o755)

    def test_whatever_is_not_certain_holds_every_cache(self) -> None:
        for case in ("an unreadable environment", "an unreadable working directory", "another root",
                     "no mount table", "a box with a filesystem this namespace lacks", "a relative GOCACHE",
                     "a symlinked GOCACHE", "GOCACHEPROG", "GOCACHE set twice", "GOENV=off", "a symlinked GOENV",
                     "a relative GOENV", "a missing go env file, so Go's default decides",
                     "a go env file changed since the command started",
                     "no GOCACHE line, so the toolchain's go.env decides", "a missing go.env", "a relative GOROOT",
                     "GOROOT in the environment and the go env file differ", "two GOCACHE lines",
                     "an empty GOCACHE line", "an unreadable executable", "a go env file rewritten while it is read",
                     "GOCACHE in the environment, GOCACHEPROG in the go env file",
                     "its toolchain's go.env names GOCACHEPROG", "its toolchain's go.env removed since it started",
                     "its toolchain's go.env changed since it started", "a toolchain laid out as bin/GOOS_GOARCH/go",
                     "a toolchain not in the list", "GOROOT in the environment is another toolchain",
                     "a GOROOT line in the go env file", "a relative GOROOT in the environment",
                     "its toolchain's go.env is a symlink", "a value in its environment holds a newline",
                     "an executable whose path ends in a newline", "a root of / and a newline",
                     "a carriage return in the go env file", "a NUL byte in the go env file",
                     "an export GOCACHE line in the go env file", "a space before = on a GOCACHEPROG line",
                     "a GOCACHE with a trailing space"):
            with self.subTest(case=case):
                held = self.entry("held-d", 100 * MIN, cache=self.lane_b)
                r = self.run_cap(SELF + self.uncertain(case), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists(), r.stdout)
                self.assertIn(HELD_EVERYWHERE, r.stdout)
                self.assertNotIn("it can reach, and the other caches", r.stdout)
                if case == "a go env file rewritten while it is read":
                    self.assertTrue((self.root / "swapped").exists(), r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_ps_line_whose_pid_or_uid_is_not_a_number_deletes_nothing(self) -> None:
        old = self.entry("old-d", 10 * HOUR, cache=self.lane_b)
        for raw in (f"5 100 {os.getuid()} S bash\n7200 x4242 {os.getuid()} Sl go\n",
                    f"5 100 {os.getuid()} S bash\n7200 4242 root Sl go\n"):
            with self.subTest(raw=raw):
                r = self.run_cap(raw=raw, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("cannot read the age, pid or uid in ps's line", r.stderr)
                self.assertTrue(old.exists(), r.stdout)

    def test_a_cache_whose_path_holds_a_newline_is_left_alone(self) -> None:
        # The search reads NUL-ended paths, so the path stays whole; the size and mount tables keep a
        # path a line, so this capper leaves such a cache alone rather than cut its path.
        odd = self.make_cache(self.scratch / "wt\nc" / "gocache")
        kept = self.entry("old-d", 100 * MIN, cache=odd)
        gone = self.entry("old-d", 100 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(kept.exists(), r.stdout)
        self.assertFalse(gone.exists(), r.stdout)
        self.assertIn("3 Go build caches under", r.stdout)

    def test_a_mount_point_with_a_space_keeps_the_cap_age(self) -> None:
        # df's line then has one field more, and its last is no cache: that cache counts as one df
        # reported nothing for.
        cool = self.entry("cool-d", 100 * MIN, cache=self.lane_b)
        table = f"{self.scratch} {NEARLY_FULL.rsplit(' ', 1)[0]} /mnt/my scratch\n"
        r = self.run_cap(SELF, STUB_DF_TABLE=table, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cool.exists(), r.stdout)
        self.assertIn("gocache-cap: df reported no filesystem for 3 Go build caches", r.stdout)

    def slow_proc_scans(self) -> Path:
        """Make the second walk of the scratch /proc, the one read_holds makes, take 6 s; returns the
        file that counts the walks."""
        real = shutil.which("find")
        assert real is not None
        scans = self.root / "proc-scans"
        stub = self.root / "bin" / "find"
        _ = stub.write_text(f"""#!/bin/bash
if [[ "$1" == "{self.proc}" ]]; then
    n=1
    [[ -e "{scans}" ]] && n=$(($(<"{scans}") + 1))
    echo "$n" >"{scans}"
    [[ "$n" != 2 ]] || sleep 6
fi
exec {real} "$@"
""", encoding="utf-8")
        stub.chmod(0o755)
        return scans

    def test_a_slow_scan_does_not_move_a_start_later(self) -> None:
        """Sol's probe at baa72115: the start was the clock less ps's age, with the clock read after the
        scan of /proc, so a 6 s scan put it 6 s late, and a go env file changed 3 s after the command
        started passed as older. The start now comes from /proc/PID/stat, or else from the clock read
        before ps."""
        age = 40 * MIN
        for source in ("the clock read before ps", "/proc/PID/stat"):
            with self.subTest(source=source):
                scans = self.slow_proc_scans()
                started = time.time() - age
                env_file = self.home / ".config" / "go" / "env"
                env_file.parent.mkdir(parents=True)
                _ = env_file.write_text(f"GOCACHE={self.lane_a}\n", encoding="utf-8")
                for path in (env_file, env_file.parent):
                    os.utime(path, (started + 3, started + 3))
                held = self.entry("held-d", 100 * MIN, cache=self.lane_b)
                row = self.host_go(4242, age, HOME=str(self.home))
                if source == "/proc/PID/stat":
                    ticks = os.sysconf("SC_CLK_TCK")
                    boot = int(time.time()) - 100000
                    _ = (self.proc / "stat").write_text(f"cpu  0 0 0 0\nbtime {boot}\n", encoding="utf-8")
                    fields = ["S"] + ["0"] * 18 + [str((int(started) - boot) * ticks)] + ["0"] * 10
                    _ = (self.proc / "4242" / "stat").write_text(f"4242 (go) {' '.join(fields)}\n", encoding="utf-8")
                r = self.run_cap(SELF + row, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(scans.read_text(encoding="utf-8").strip(), "2", r.stdout)
                self.assertTrue(held.exists(), r.stdout)
                self.assertIn("the oldest running go command (pid 4242, 2400s old) kept everything newer than ", r.stdout)
                self.assertNotIn("it can reach, and the other caches", r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_go_command_that_starts_mid_scan_keeps_its_new_entries(self) -> None:
        # No line protects a go command that starts after the listing, and none needs to: just before
        # find walks worktree B, a build starts there, writes an entry and uses one 4 hours old, which
        # Go first gives a new mtime. Both are newer than B's line, 70 min back.
        real = shutil.which("find")
        assert real is not None
        stub = self.root / "bin" / "find"
        _ = stub.write_text(f"""#!/bin/bash
if [[ "$1" == "$MID_CACHE" && " $* " == *" -delete "* && ! -e "$MID_MARK" ]]; then
    : >"$MID_MARK"
    touch "$MID_USED"
    mkdir -p "$(dirname "$MID_NEW")"
    echo new >"$MID_NEW"
fi
exec {real} "$@"
""", encoding="utf-8")
        stub.chmod(0o755)
        old = self.entry("old-d", 100 * MIN, cache=self.lane_b)
        used = self.entry("used-d", 4 * HOUR, cache=self.lane_b)
        new = self.entry("new-d", 0, cache=self.lane_b)
        new.unlink()
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_a)), STUB_DF_TABLE=self.df,
                         MID_CACHE=str(self.lane_b), MID_MARK=str(self.root / "mid-scan"), MID_USED=str(used),
                         MID_NEW=str(new), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.root / "mid-scan").exists(), r.stdout)
        self.assertTrue(new.exists(), r.stdout)
        self.assertTrue(used.exists(), r.stdout)
        self.assertFalse(old.exists(), r.stdout)

    def source(self, directory: Path) -> Path:
        """A source file 10 hours old at DIRECTORY/ab/source.go, as in a git worktree."""
        path = directory / "ab" / "source.go"
        path.parent.mkdir(parents=True)
        _ = path.write_text("package ab\n", encoding="utf-8")
        then = time.time() - 10 * HOUR
        os.utime(path, (then, then))
        return path

    def test_only_files_named_as_go_cache_entries_are_deleted(self) -> None:
        # A last guard that holds even if a path were wrong: in a cache's 2-hex directories only
        # <2 hex>/<the same 2 hex + 62 more>-a or -d goes.
        digest = "ab" + "0" * 62
        keep = [self.lane_b / "ab" / "notes.txt", self.lane_b / "ab" / f"{digest}-x",
                self.lane_b / "cd" / f"{digest}-d", self.lane_b / "ab" / f"{digest}0-d"]
        then = time.time() - 10 * HOUR
        for path in keep:
            path.parent.mkdir(exist_ok=True)
            path.touch()
            os.utime(path, (then, then))
        gone = [self.lane_b / "ab" / f"{digest}-d", self.lane_b / "ab" / f"{digest}-a"]
        for path in gone:
            path.touch()
            os.utime(path, (then, then))
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p for p in keep if not p.exists()], [], r.stdout)
        self.assertEqual([p for p in gone if p.exists()], [], r.stdout)

    def test_a_go_cache_alias_to_a_name_with_a_newline_leaves_the_worktree_beside_it(self) -> None:
        # Sol's probe at 6139f0fe: GOCACHE named a link to the cache "victim\ncontinued"; its real path,
        # read a line at a time, gave "victim", a git worktree, and ab/source.go there was deleted.
        self.make_cache(self.scratch / "victim\ncontinued")
        source = self.source(self.scratch / "victim")
        alias = self.root / "alias"
        alias.symlink_to(self.scratch / "victim\ncontinued")
        r = self.run_cap(SELF + self.host_go(4242, 60, GOCACHE=str(alias)), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(source.exists(), r.stdout)

    def test_a_cache_named_with_a_trailing_space_leaves_the_directory_without_it(self) -> None:
        # Sol's probe at 6139f0fe: stat's name, read into a field, lost the trailing space of the cache
        # "prefix ", and the deletes ran in the separate directory "prefix".
        odd = self.make_cache(self.scratch / "prefix ")
        kept = self.entry("old-d", 10 * HOUR, cache=odd)
        source = self.source(self.scratch / "prefix")
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(source.exists(), r.stdout)
        self.assertTrue(kept.exists(), r.stdout)

    def archive(self, cache: Path, prefix: str = "cd") -> Path:
        """A 100-minute-old entry in CACHE/PREFIX, as an archive `go list -export` reuses."""
        path = cache / prefix / f"{prefix}{'1' * 62}-d"
        path.parent.mkdir(exist_ok=True)
        path.touch()
        then = time.time() - 100 * MIN
        os.utime(path, (then, then))
        return path

    def assert_held_everywhere(self, r: subprocess.CompletedProcess[str], archive: Path, why: str) -> None:
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(archive.exists(), r.stdout)
        self.assertIn(why, r.stdout)
        self.assertIn(", so every go command holds every cache\n", r.stdout)
        self.assertIn(HELD_EVERYWHERE, r.stdout)

    def test_an_entry_directory_linked_from_another_cache_holds_every_cache(self) -> None:
        # Sol's probe at 19d9d1da: B/cd linked to A/cd, a build with GOCACHE=B reused an archive by its
        # B path, and the cleaner removed the file through A, which B's line did not hold.
        archive = self.archive(self.lane_a)
        (self.lane_b / "cd").symlink_to(self.lane_a / "cd")
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_b)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assert_held_everywhere(r, archive, f"the entry directory {self.lane_b}/cd is not a directory")

    def test_a_mount_inside_a_cache_holds_every_cache(self) -> None:
        archive = self.archive(self.lane_a)
        with (self.root / "mountinfo").open("a", encoding="utf-8") as table:
            _ = table.write(f"30 21 8:1 /elsewhere {self.lane_a}/cd rw,relatime - ext4 /dev/sda1 rw\n")
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_b)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assert_held_everywhere(r, archive, f"a filesystem is mounted at {self.lane_a}/cd, in the cache {self.lane_a}")

    def test_an_overlay_at_a_cache_root_holds_every_cache(self) -> None:
        # Lane A seen through an overlay over lane B: a build naming A reads B's files, which the pass
        # over B deletes, and the entry directories in A are on the overlay's own device.
        archive = self.archive(self.lane_b)
        with (self.root / "mountinfo").open("a", encoding="utf-8") as table:
            _ = table.write(f"30 21 0:300 / {self.lane_a} rw - overlay overlay "
                            f"rw,lowerdir={self.lane_b},upperdir=/u,workdir=/w\n")
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_a)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assert_held_everywhere(r, archive, f"a filesystem is mounted at {self.lane_a}, in the cache {self.lane_a}")

    @unittest.skipUnless(unshare_works(), "needs `unshare -rm` to bind a directory without root")
    def test_two_caches_whose_entry_directories_are_one_directory_hold_every_cache(self) -> None:
        # A bind mount of A/cd over B/cd, in a mount namespace of its own; this process's mount table
        # (MOUNTINFO) does not show it, so only the shared device and inode can tell.
        archive = self.archive(self.lane_a)
        (self.lane_b / "cd").mkdir()
        env = dict(self.env, STUB_PS_TABLE=SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_b)),
                   STUB_PS_RC="0", STUB_DF_TABLE=self.df, A=str(self.lane_a / "cd"), B=str(self.lane_b / "cd"),
                   CAP=str(DEVBOX / "gocache-cap"), **OVER_THE_CAP)
        r = subprocess.run(["unshare", "-rm", "sh", "-c", 'mount --bind "$A" "$B" && exec "$CAP"'],
                           capture_output=True, text=True, env=env, check=False, timeout=60)
        self.assert_held_everywhere(r, archive, "/cd are one directory")

    def test_an_entry_that_is_a_link_holds_every_cache(self) -> None:
        archive = self.archive(self.lane_a)
        (self.lane_b / "cd").mkdir()
        (self.lane_b / "cd" / archive.name).symlink_to(archive)
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_b)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assert_held_everywhere(r, archive, f"the entry {self.lane_b}/cd/{archive.name} is neither a file nor a directory")

    def overlay(self, lowerdir: str) -> str:
        """A container root on an overlay of LOWERDIR, whose upper and work directories hold no cache.
        Layers are written as their real paths, as the script requires."""
        for name in ("u", "w"):
            (self.root / name).mkdir(exist_ok=True)
        root = self.root.resolve()
        return (f"900 800 0:300 / / rw - overlay overlay rw,lowerdir={lowerdir},upperdir={root}/u,"
                f"workdir={root}/w\n902 900 0:5 / /proc rw - proc proc rw\n")

    def test_an_overlay_layer_reaches_the_caches_in_or_under_it(self) -> None:
        # A container whose overlay reads lane B as a layer can open lane B's entries through its root.
        lane_b = self.lane_b.resolve()
        (self.root / "x").mkdir()
        for lowerdir in (f"{lane_b}:{self.root.resolve()}/x", str(lane_b.parent)):
            with self.subTest(lowerdir=lowerdir):
                shutil.rmtree(self.proc / "777", ignore_errors=True)
                held = self.entry("held-d", 100 * MIN, cache=self.lane_b)
                self.process(777, self.overlay(lowerdir))
                r = self.run_cap(SELF + go(LONG, pid=777, uid=BOX_UID), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists(), r.stdout)
                self.assertIn(" in the one cache it can reach", r.stdout)

    def test_an_overlay_of_the_root_reaches_every_cache_on_its_filesystem(self) -> None:
        # Sol's probe at 4d621711: lowerdir=/ reached no cache, as "//" begins no path.
        held_a = self.entry("held-d", 100 * MIN, cache=self.lane_a)
        held_b = self.entry("held-d", 100 * MIN, cache=self.lane_b)
        self.process(777, self.overlay("/"))
        r = self.run_cap(SELF + go(LONG, pid=777, uid=BOX_UID), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(held_a.exists(), r.stdout)
        self.assertTrue(held_b.exists(), r.stdout)

    def test_an_overlay_whose_layers_cannot_be_read_holds_every_cache(self) -> None:
        held = self.entry("held-d", 100 * MIN, cache=self.lane_b)
        root = self.root.resolve()
        for name in ("u", "w", "it's", "x"):
            (self.root / name).mkdir()
        (self.root / "alias").symlink_to(self.lane_b)
        # Sol's probe at bd33083a: the kernel keeps the directory a link named when the overlay was
        # mounted, and shows the link's name; retargeted since, it names another directory now.
        (self.root / "moved").symlink_to(self.root / "x")
        tail = f"upperdir={root}/u,workdir={root}/w"
        for options in (f"rw,{tail}",  # no lowerdir
                        rf"rw,lowerdir={root}/wt\:b/gocache,{tail}",
                        # Sol's probe at 4d621711: the kernel shows a lowerdir typed as wt\:b like this.
                        rf"rw,lowerdir={root}/scratch/wt\134:b/gocache,{tail}",
                        f"rw,lowerdir=scratch/wt-b,{tail}",  # relative, to a directory not known here
                        f"rw,lowerdir={root}/missing,{tail}",
                        f"rw,lowerdir={root}/it's,{tail}",  # it exists, but a quote is refused
                        f"rw,lowerdir={root}/alias,{tail}",
                        f"rw,lowerdir={root}/moved,{tail}",
                        f"rw,lowerdir={root}/x/../x,{tail}"):
            with self.subTest(options=options):
                shutil.rmtree(self.proc / "777", ignore_errors=True)
                self.process(777, f"900 800 0:300 / / rw - overlay overlay {options}\n")
                r = self.run_cap(SELF + go(LONG, pid=777, uid=BOX_UID), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists(), r.stdout)
                self.assertIn("the oldest running go command (pid 777, 7200s old) kept everything newer than ", r.stdout)
                self.assertNotIn("it can reach, and the other caches", r.stdout)

    def test_a_cache_on_an_overlay_holds_every_cache(self) -> None:
        # Sol's probe at 4d621711: an overlay at /view over /base shows cache A, /base/cache, as
        # /view/cache too, at a device and inode of its own, and no mount is at or under either.
        archive = self.archive(self.lane_a)
        with (self.root / "mountinfo").open("a", encoding="utf-8") as table:
            _ = table.write(f"30 21 0:300 / {self.lane_b.parent} rw - overlay overlay "
                            f"rw,lowerdir={self.lane_a.parent},upperdir=/u,workdir=/w\n")
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_b)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assert_held_everywhere(r, archive, f'the cache {self.lane_b} is on a filesystem of type "overlay"')
