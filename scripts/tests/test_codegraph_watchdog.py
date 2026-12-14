#!/usr/bin/env python3
"""Regression tests for codegraph-watchdog's flush: a write run that ends without closing its
database leaves its write-ahead log, and the watch writes it back.

On 2026-12-04 the watch stopped a CodeGraph `sync` of ~/src/legion at its 30-minute limit. CodeGraph
has no signal handler for a write action, so the process ended at the signal with a 456 GB log, and
every later call on that checkout spent its own limit reading the log. The fixture here ends a
writer the same way, by SIGKILL with the log unflushed, and each test that flushes checks first that
the log is really there, so a flush that does nothing cannot pass.
"""
# unittest runs setUp, not __init__, before each test, and setUp sets every instance attribute.
# pyright: reportUninitializedInstanceVariable=false
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "codegraph-watchdog"
LOADER = importlib.machinery.SourceFileLoader("codegraph_watchdog", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
watch = importlib.util.module_from_spec(SPEC)
sys.modules[LOADER.name] = watch
LOADER.exec_module(watch)

# A writer that commits about 8 MB with the automatic checkpoint off, then dies by SIGKILL, so its
# frames stay in the log as a stopped CodeGraph write leaves them.
KILLED_WRITER = """
import os, signal, sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("PRAGMA journal_mode=WAL")
con.execute("PRAGMA wal_autocheckpoint=0")
con.execute("CREATE TABLE IF NOT EXISTS t (x BLOB)")
con.executemany("INSERT INTO t VALUES (?)", [(os.urandom(4096),) for _ in range(2000)])
con.commit()
os.kill(os.getpid(), signal.SIGKILL)
"""


def killed_writer(db: pathlib.Path) -> None:
    subprocess.run([sys.executable, "-c", KILLED_WRITER, str(db)], check=False)


def rows(db: pathlib.Path) -> int:
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        con.close()


class TheFlushWritesTheLogBack(unittest.TestCase):
    dir: pathlib.Path
    db: pathlib.Path

    def setUp(self) -> None:
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.dir / "codegraph.db"
        killed_writer(self.db)

    def test_a_killed_writer_leaves_its_log(self) -> None:
        # The control: without a flush the frames stay in the log.
        self.assertGreater(watch.wal_bytes(str(self.db)), 4 << 20)

    def test_checkpoint_truncates_the_log_and_keeps_every_row(self) -> None:
        self.assertGreater(watch.wal_bytes(str(self.db)), 4 << 20)
        got = watch.checkpoint(str(self.db))
        self.assertEqual(got["busy"], 0)
        self.assertGreater(got["wal_before"], 4 << 20)
        self.assertEqual(got["wal_after"], 0)
        self.assertEqual(watch.wal_bytes(str(self.db)), 0)
        self.assertEqual(rows(self.db), 2000)

    def test_the_command_line_flush_prints_what_sqlite_reported(self) -> None:
        out = subprocess.run([sys.executable, str(SCRIPT), "--checkpoint", str(self.db)],
                             capture_output=True, text=True, check=True).stdout
        got = json.loads(out)
        self.assertEqual((got["busy"], got["wal_after"]), (0, 0))
        self.assertEqual(rows(self.db), 2000)


class OpenDatabases(unittest.TestCase):
    def test_a_run_s_database_is_found_with_its_identity(self) -> None:
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = tmp / "codegraph.db"
        other = tmp / "other.db"
        con = sqlite3.connect(db)
        con2 = sqlite3.connect(other)
        con.execute("CREATE TABLE t (x)")
        con2.execute("CREATE TABLE t (x)")
        try:
            got = watch.open_databases(str(os.getpid()))
        finally:
            con.close()
            con2.close()
        st = os.stat(db)
        self.assertEqual(got.get(str(db)), [st.st_dev, st.st_ino])
        self.assertNotIn(str(other), got, "only CodeGraph's database file is followed")


class WhenTheFlushRuns(unittest.TestCase):
    """Flusher's rules, with the run's liveness and the checkpoint process stubbed."""

    dir: pathlib.Path
    db: pathlib.Path
    ident: list[int]
    pending: pathlib.Path
    live: set[tuple[str, str]]
    started: list[str]

    def setUp(self) -> None:
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.dir / "codegraph.db"
        killed_writer(self.db)
        self.assertGreater(watch.wal_bytes(str(self.db)), 4 << 20)
        st = os.stat(self.db)
        self.ident = [st.st_dev, st.st_ino]
        self.pending = self.dir / "state" / "pending.json"
        self.live = set()
        self.started = []
        self.enterContext(unittest.mock.patch.object(watch, "alive", lambda pid, ticks: (pid, ticks) in self.live))
        self.enterContext(unittest.mock.patch.object(watch, "start_checkpoint", self.fake_start))
        self.enterContext(unittest.mock.patch.object(watch, "LOG", str(self.dir / "log.jsonl")))

    def fake_start(self, db: str):
        self.started.append(db)
        proc = unittest.mock.Mock()
        proc.poll.return_value = 0
        proc.communicate.return_value = (json.dumps({"busy": 0, "wal_after": 0}), "")
        return proc

    def flusher(self):
        return watch.Flusher(str(self.pending))

    def test_a_live_writer_s_database_is_left_to_it(self) -> None:
        f = self.flusher()
        self.live.add(("10", "5"))
        f.saw_writer("10", "5", {str(self.db): self.ident})
        f.flush()
        self.assertEqual(self.started, [])

    def test_an_ended_writer_s_log_is_flushed_and_forgotten(self) -> None:
        f = self.flusher()
        self.live.add(("10", "5"))
        f.saw_writer("10", "5", {str(self.db): self.ident})
        f.flush()
        self.live.clear()
        f.flush()
        self.assertEqual(self.started, [str(self.db)])
        f.flush()
        self.assertEqual(f.pending, {})
        self.assertEqual(json.loads(self.pending.read_text()), {})
        logged = [json.loads(line) for line in (self.dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual([(r["flush"], r["db"]) for r in logged], [("checkpoint", str(self.db))])

    def test_another_writer_on_the_same_database_holds_the_flush(self) -> None:
        f = self.flusher()
        self.live |= {("10", "5"), ("11", "6")}
        f.saw_writer("10", "5", {str(self.db): self.ident})
        f.saw_writer("11", "6", {str(self.db): self.ident})
        self.live.discard(("10", "5"))
        f.flush()
        self.assertEqual(self.started, [])
        self.live.clear()
        f.flush()
        self.assertEqual(self.started, [str(self.db)])

    def test_a_busy_checkpoint_is_tried_again(self) -> None:
        f = self.flusher()
        f.pending[str(self.db)] = self.ident
        busy = unittest.mock.Mock()
        busy.poll.return_value = 0
        busy.communicate.return_value = (json.dumps({"busy": 1, "wal_after": 9}), "")
        f.running[str(self.db)] = busy
        f.flush()
        self.assertIn(str(self.db), f.pending)
        f.flush()
        self.assertEqual(self.started, [str(self.db)])

    def test_another_file_at_the_path_is_not_flushed(self) -> None:
        # A run in an agent box names a path in its own mount namespace; on the host that path can
        # be another file. The identity read through the run's descriptor tells them apart.
        f = self.flusher()
        f.pending[str(self.db)] = [self.ident[0], self.ident[1] + 1]
        f.flush()
        self.assertEqual(self.started, [])
        self.assertEqual(f.pending, {})

    def test_a_log_under_the_floor_is_left_alone(self) -> None:
        f = self.flusher()
        f.pending[str(self.db)] = self.ident
        with unittest.mock.patch.object(watch, "WAL_FLOOR", 1 << 40):
            f.flush()
        self.assertEqual(self.started, [])
        self.assertEqual(f.pending, {})

    def test_what_is_pending_survives_a_restart(self) -> None:
        f = self.flusher()
        self.live.add(("10", "5"))
        f.saw_writer("10", "5", {str(self.db): self.ident})
        f.flush()
        self.live.clear()
        still_running = unittest.mock.Mock()
        still_running.poll.return_value = None
        with unittest.mock.patch.object(watch, "start_checkpoint", lambda db: still_running):
            f.flush()
        self.assertEqual(self.flusher().pending, {str(self.db): self.ident})


class AWriterThatDiesIsFlushed(unittest.TestCase):
    """End to end on this machine, through the watch's own pass: a process holding the database,
    listed as a `sync` run, dies by SIGKILL, and two passes later the log is empty and every row is
    there."""

    def test_dead_writer_is_flushed(self) -> None:
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = tmp / "codegraph.db"
        killed_writer(db)
        self.assertGreater(watch.wal_bytes(str(db)), 4 << 20)
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1]); "
                                   + "c.execute('SELECT 1').fetchone(); time.sleep(60)", str(db)])
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        pid = str(holder.pid)
        reads: list[str] = []
        real_databases_of = watch.databases_of

        def counted(p: str):
            reads.append(p)
            return real_databases_of(p)

        f = watch.Flusher(str(tmp / "pending.json"))
        for name, value in (("LOG", str(tmp / "log.jsonl")), ("databases_of", counted),
                            ("codegraph_runs", lambda: iter([(pid, "sync", sys.executable)])),
                            ("owning_omp", lambda p: None)):
            self.enterContext(unittest.mock.patch.object(watch, name, value))
        watch.one_pass(f)
        watch.one_pass(f)
        self.assertEqual(reads, [pid], "a run's descriptors are read until its database is found, not every pass")
        os.kill(holder.pid, signal.SIGKILL)
        _ = holder.wait()
        self.enterContext(unittest.mock.patch.object(watch, "codegraph_runs", lambda: iter([])))
        watch.one_pass(f)
        _ = f.running[str(db)].wait(timeout=60)
        watch.one_pass(f)
        self.assertEqual(f.pending, {})
        self.assertEqual(watch.wal_bytes(str(db)), 0)
        self.assertEqual(rows(db), 2000)


if __name__ == "__main__":
    unittest.main()
