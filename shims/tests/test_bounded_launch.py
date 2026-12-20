#!/usr/bin/env python3
"""BoundedTestCase.launch (bounded_launch.py), made to fire: its timeout kills a command's whole cgroup and process
group, its task limit stops the command's own forks and no other process's, and its memory limit's OOM kill, and a
plain SIGKILL, each fail the test that ran the command, by name, also when the user manager records how the command's
scope ended only after the command ended."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from bounded_launch import BOX_SCOPE_RUNNER, BoundedTestCase, scope_runner, write_executable

# A systemctl for launch's reads of its host scope (BoundedTestCase.scope_result), put first on PATH. It answers `show`,
# for the properties asked, with answers.json's "early" answer until "delay" s after its first read and with its "late"
# answer from then on, as the user manager answers for a scope whose end it handles late. It logs each read as early or
# late, and does nothing for any other command (reset-failed).
SYSTEMCTL_STUB = """
import json
import sys
import time
from pathlib import Path

here = Path(__file__).resolve().parent
config = json.loads((here / "answers.json").read_text(encoding="utf-8"))
if "show" in sys.argv[1:]:
    now, first = time.time(), here / "first-read"
    if not first.exists():
        first.write_text(repr(now), encoding="ascii")
    late = now - float(first.read_text(encoding="ascii")) >= config["delay"]
    with (here / "reads").open("a", encoding="ascii") as log:
        log.write(f"{now} {'late' if late else 'early'}\\n")
    answer = config["late" if late else "early"]
    asked = [name for arg in sys.argv[1:] if arg.startswith("--property=")
             for name in arg.removeprefix("--property=").split(",")]
    for name in asked:
        if name in answer:
            print(answer[name] if "--value" in sys.argv[1:] else f"{name}={answer[name]}")
"""


class BoundedLaunch(BoundedTestCase):
    def test_harness_launch_kills_its_group_and_caps_tasks(self) -> None:
        # The bound itself, made to fire: a child that outlives the timeout while it holds the output pipes, and a
        # command that starts more tasks than its budget allows.
        pid_file = self.root / "sleeper.pid"
        # 10 s, not 2: the timeout must fire after the shell wrote the pid file. In a suite run with six workers at a
        # load average near 600, the 2 s bound fired before the file was written (FileNotFoundError, 2026-11-21 11:05Z,
        # INFRA-4943), and five runs of this test alone at a load near 460 passed.
        with self.assertRaisesRegex(AssertionError, "process group were killed"):
            self.launch(["/bin/sh", "-c", f"sleep 300 & echo $! > {shlex.quote(str(pid_file))}; wait"], timeout=10)
        sleeper = Path(f"/proc/{int(pid_file.read_text(encoding='ascii'))}/stat")

        def gone() -> bool:
            # One read: a process reaped after an exists() check makes the read fail with ESRCH, which is gone too
            # (ProcessLookupError in the 14:18Z suite run of 2026-11-17).
            try:
                return sleeper.read_text(encoding="ascii").rsplit(")", 1)[1].split()[0] == "Z"
            except (ProcessLookupError, FileNotFoundError):
                return True

        for _ in range(100):
            if gone():
                break
            time.sleep(0.05)
        else:
            self.fail("the timed-out command's background child survived the group kill")

        self.task_limit = 50
        spawner = (
            "import subprocess\n"
            "started = []\n"
            "try:\n"
            "    for _ in range(400):\n"
            "        started.append(subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL,\n"
            "                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))\n"
            "except BlockingIOError:\n"
            "    pass\n"
            "finally:\n"
            "    for process in started:\n"
            "        process.kill()\n"
            "        process.wait()\n"
            "print(len(started))\n"
        )
        result = self.launch([sys.executable, "-c", spawner], timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(int(result.stdout), self.task_limit, "the task limit did not stop the forks")
        self.assertGreater(int(result.stdout), 0, "the command could not fork at all")

    def test_harness_launch_names_an_oom_kill_and_a_plain_sigkill(self) -> None:
        # The memory bound made to fire: a child of the command that runs past the limit takes the whole command with
        # it, the shell that would go on to write a file included, and the failure names the limit; a SIGKILL with no
        # OOM kill behind it is named as only that (on the host -9; in a box 137, the same as an exit of 137), and an
        # exit of 137 in a box too.
        self.memory_limit = "64M"
        after = self.root / "after"
        eater = "x = bytearray()\nfor _ in range(400):\n    x += bytearray(1024 * 1024)\n"
        with self.assertRaisesRegex(AssertionError, r"ran past MemoryMax=64M, and its cgroup's OOM policy killed the "
                                                    r"whole command"):
            self.launch(["/bin/sh", "-c", f"{shlex.quote(sys.executable)} -c {shlex.quote(eater)}; "
                                          f"echo after > {shlex.quote(str(after))}"], timeout=60)
        self.assertFalse(after.exists(), "the shell went on after its child's OOM kill")
        plain = (r"(was killed by SIGKILL|exited 137 \(SIGKILL, or the command exited 137\)), and its cgroup recorded no "
                 r"OOM kill")
        with self.assertRaisesRegex(AssertionError, plain):
            self.launch(["/bin/sh", "-c", "kill -KILL $$"], timeout=60)
        if scope_runner() == BOX_SCOPE_RUNNER:
            with self.assertRaisesRegex(AssertionError, plain):
                self.launch(["/bin/sh", "-c", "exit 137"], timeout=60)
        else:
            self.assertEqual(self.launch(["/bin/sh", "-c", "exit 137"], timeout=60).returncode, 137)

    @contextmanager
    def systemctl_answering(self, early: dict[str, str], late: dict[str, str], delay: float) -> Iterator[Path]:
        """SYSTEMCTL_STUB first on this process's PATH, where launch finds systemctl, answering EARLY and then, from
        DELAY s after its first read, LATE; yields the log of its reads."""
        stub = Path(tempfile.mkdtemp(dir=self.root))
        (stub / "answers.json").write_text(json.dumps({"early": early, "late": late, "delay": delay}), encoding="utf-8")
        write_executable(stub / "systemctl", f"#!{sys.executable}\n{SYSTEMCTL_STUB}")
        with mock.patch.dict(os.environ, {"PATH": f"{stub}{os.pathsep}{os.environ.get('PATH', os.defpath)}"}):
            yield stub / "reads"

    @staticmethod
    def reads(log: Path) -> list[tuple[float, str]]:
        """Each read SYSTEMCTL_STUB logged: its time, and whether it got the early or the late answer."""
        lines = log.read_text(encoding="ascii").splitlines()
        return [(float(at), answer) for at, answer in (line.split() for line in lines)]

    def test_harness_launch_names_an_oom_kill_the_user_manager_records_late(self) -> None:
        # The race of the shims-tests runs that failed at random (50563186319; INFRA-6922): the kernel's group kill ends
        # the command, and the user manager records Result=oom-kill only when it handles the kernel's notice that the
        # cgroup's memory events or its population changed, which can come after launch's first read. Until then a read
        # shows the scope still running (or, from a read that fails, nothing). launch reads until a read shows the scope
        # ended and names the OOM kill. A read that shows the OOM kill while the manager still stops the scope does not
        # end the wait, so the scope's failed state is reset only once the scope ended, and the unit does not stay
        # loaded.
        if scope_runner() == BOX_SCOPE_RUNNER:
            self.skipTest("in an agent box launch names no host scope: shims/systemd-run reports an OOM kill itself")
        oom = {"ActiveState": "failed", "Result": "oom-kill"}
        stopping = {"ActiveState": "deactivating", "Result": "oom-kill"}
        for early in ({}, {"ActiveState": "active", "Result": "success"}, stopping):
            with self.subTest(early=early), self.systemctl_answering(early, oom, delay=0.5) as log:
                with self.assertRaisesRegex(AssertionError, r"ran past MemoryMax=\S+, and its cgroup's OOM policy "
                                                            r"killed the whole command \(signal 9\)"):
                    self.launch(["/bin/sh", "-c", "kill -KILL $$"], timeout=60)
                self.assertEqual([answer for _, answer in self.reads(log)].count("late"), 1,
                                 "launch did not read until the scope ended, or read on after it")

    def test_harness_launch_names_a_plain_sigkill_once_the_scope_ends_or_its_wait_runs_out(self) -> None:
        # The control of that wait: a SIGKILL with no OOM kill behind it is still named a plain SIGKILL. launch reads no
        # more once a read shows the scope ended, and when no read ever shows it, launch stops at its deadline rather
        # than hang. The deadline is 2 s here, not the harness's own, so the second case runs out its wait quickly.
        if scope_runner() == BOX_SCOPE_RUNNER:
            self.skipTest("in an agent box launch names no host scope: shims/systemd-run reports an OOM kill itself")
        self.scope_result_deadline = 2
        plain = r"was killed by SIGKILL, and its cgroup recorded no OOM kill"
        running = {"ActiveState": "active", "Result": "success"}
        with self.subTest("the scope's end recorded late"), \
                self.systemctl_answering({}, {"ActiveState": "inactive", "Result": "success"}, delay=0.5) as log:
            with self.assertRaisesRegex(AssertionError, plain):
                self.launch(["/bin/sh", "-c", "kill -KILL $$"], timeout=60)
            self.assertLessEqual([answer for _, answer in self.reads(log)].count("late"), 1,
                                 "launch read on after a read showed the scope ended")
        with self.subTest("the scope's end never recorded"), self.systemctl_answering(running, running, delay=0) as log:
            named: list[str] = []

            def kill_and_name() -> None:
                try:
                    self.launch(["/bin/sh", "-c", "kill -KILL $$"], timeout=60)
                except Exception as error:  # an error other than the failure is named in the assertion below
                    named.append(f"{type(error).__name__}: {error}")

            # In a thread, so a wait that never ends fails this case by name instead of holding the suite.
            runner = threading.Thread(target=kill_and_name, daemon=True)
            runner.start()
            runner.join(timeout=120)
            self.assertFalse(runner.is_alive(), "launch's wait for the scope's end did not end")
            self.assertRegex(named[0] if named else "", plain)
            times = [at for at, _ in self.reads(log)]
            self.assertLess(times[-1] - times[0], self.scope_result_deadline + 10, "launch read on past its deadline")

    def test_harness_task_limit_counts_only_the_commands_own_tasks(self) -> None:
        # The failure the per-uid cap had: once a command runs, other processes of this uid start more tasks than the
        # command's whole limit, and the command must still fork. Under RLIMIT_NPROC at the uid's tasks plus a margin,
        # such forks failed with EAGAIN.
        self.task_limit = 64
        ready, go = self.root / "ready", self.root / "go"
        child = (
            "import pathlib, subprocess, sys, time\n"
            f"pathlib.Path({str(ready)!r}).touch()\n"
            f"go = pathlib.Path({str(go)!r})\n"
            "deadline = time.monotonic() + 60\n"
            "while not go.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "started = []\n"
            "try:\n"
            "    for _ in range(32):\n"
            "        started.append(subprocess.Popen(['sleep', '30']))\n"
            "except OSError as error:\n"
            "    print(error, file=sys.stderr)\n"
            "finally:\n"
            "    for process in started:\n"
            "        process.kill()\n"
            "        process.wait()\n"
            "print(len(started))\n"
        )
        outcome: dict[str, subprocess.CompletedProcess] = {}
        runner = threading.Thread(
            target=lambda: outcome.setdefault("result", self.launch([sys.executable, "-c", child], timeout=90))
        )
        runner.start()
        held: list[subprocess.Popen] = []
        try:
            deadline = time.monotonic() + 60
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), "the command never started")
            for _ in range(3 * self.task_limit):
                held.append(subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL))
        finally:
            go.touch()
            runner.join(timeout=120)
            for process in held:
                process.kill()
                process.wait()
        self.assertEqual(len(held), 3 * self.task_limit)
        self.assertIn("result", outcome, "the command did not finish")
        result = outcome["result"]
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "32"), result.stderr)

    def test_harness_task_limit_stops_a_fork_loop_and_leaves_the_box_forking(self) -> None:
        # The protection the limit is for, made to fire: a command whose every copy forks again without end, as a shim
        # that finds itself does, stays at its limit and dies whole at its timeout, while this process, outside its
        # cgroup, starts more processes than that limit.
        self.task_limit = 64
        where = self.root / "cgroup"
        loop = (
            "import os, pathlib, time\n"
            f"pathlib.Path({str(where)!r}).write_text(open('/proc/self/cgroup').read())\n"
            "while True:\n"
            "    try:\n"
            "        os.fork()\n"
            "    except OSError:\n"
            "        time.sleep(0.01)\n"
        )

        def members(cgroup: str) -> list[str]:
            """Every process whose cgroup is CGROUP, read from /proc. Read as bytes: any process's cgroup path may hold
            any bytes, and this walks every process on the host."""
            want = f"0::{cgroup}\n".encode()
            found = []
            for entry in os.scandir("/proc"):
                if entry.name.isdigit():
                    try:
                        if want in Path(f"/proc/{entry.name}/cgroup").read_bytes():
                            found.append(entry.name)
                    except OSError:
                        pass  # the process exited while /proc was read
            return found

        seen: dict[str, object] = {}

        def watch() -> None:
            deadline = time.monotonic() + 30
            while not where.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            unified = [line for line in where.read_text(encoding="utf-8").splitlines() if line.startswith("0::")]
            seen["cgroup"] = cgroup = unified[0].removeprefix("0::")
            directory = Path("/sys/fs/cgroup" + cgroup)
            while time.monotonic() < deadline:
                if int((directory / "pids.current").read_text(encoding="ascii")) >= self.task_limit:
                    break
                time.sleep(0.05)
            seen["max"] = (directory / "pids.max").read_text(encoding="ascii").strip()
            seen["refused"] = int((directory / "pids.events").read_text(encoding="ascii").split()[1])
            seen["members"] = len(members(cgroup))
            outside = []
            try:
                for _ in range(2 * self.task_limit):
                    outside.append(subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL))
            finally:
                seen["outside"] = len(outside)
                for process in outside:
                    process.kill()
                    process.wait()
            if (directory / "pids.peak").exists():
                seen["peak"] = int((directory / "pids.peak").read_text(encoding="ascii"))

        watcher = threading.Thread(target=watch)
        watcher.start()
        try:
            with self.assertRaisesRegex(AssertionError, "cgroup and process group were killed"):
                self.launch([sys.executable, "-c", loop], timeout=10)
        finally:
            watcher.join(timeout=60)
        self.assertEqual(seen["max"], str(self.task_limit))
        self.assertGreater(seen["refused"], 0, "no fork reached the limit")
        self.assertGreater(seen["members"], 1, "the /proc scan saw no copy of the loop while it ran")
        self.assertLessEqual(seen["members"], self.task_limit)
        self.assertLessEqual(seen.get("peak", 0), self.task_limit)
        self.assertEqual(seen["outside"], 2 * self.task_limit, "a process outside the loop's cgroup could not fork")
        deadline = time.monotonic() + 10
        while members(seen["cgroup"]) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(members(seen["cgroup"]), [], "a copy of the loop outlived the kill")


if __name__ == "__main__":
    unittest.main()
