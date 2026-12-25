#!/usr/bin/env python3
"""devbox/user-recover: the root loop that brings a user's manager, agentbox relays, workspace tmux
server and omp sessions back after an outage.

Technique: the real script, loaded as a module, with its Host (every read of and action on the
machine) replaced by FakeHost, whose state each case sets and whose actions each case reads back,
and a clock the case moves by hand. The live proof, a kill(-1) of a user in a systemd container with
the unit running and with it stopped, is in the pull request, not here.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import final, override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "devbox" / "user-recover"

A = "01a220d7-7e15-7561-b708-2cfe79bb2c60"
B = "01a2966d-46f7-72f1-9403-9796d64003ff"
C = "01a24cfd-7085-73c2-b58f-2786bd5df23f"
D = "01a27b3f-0614-70ed-87b9-68d812015a83"
E = "01a27664-757e-71dc-ba6a-a445e3ee06e9"
F = "01a2869e-2e24-7786-8d09-b91dc101cb07"
ENDED = "01a2a961-bcbc-72bd-9952-f2e94f45ac91"


def load() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("user_recover", str(SCRIPT))
    spec = importlib.util.spec_from_loader("user_recover", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["user_recover"] = module  # dataclasses reads the module of each class it makes
    loader.exec_module(module)
    return module


ur = load()


def pane_line(window: int, pane: int, command: str, current: str = "bash") -> str:
    """One `pane` line of a tmux-resurrect save, as tmux-resurrect writes it (tab-separated)."""
    return "\t".join(["pane", "agents", str(window), "1", ":*", str(pane), "title", ":/home/sami/src",
                      "0", current, f":{command}"])


SAVE = "\n".join([
    pane_line(1, 1, f"OMP_CONTEXT=theorem omp --resume {A}"),
    pane_line(1, 2, f"OMP_CONTEXT=theorem omp --resume {B}"),
    pane_line(1, 3, ""),
    pane_line(1, 4, f"OMP_CONTEXT=theorem omp --resume {ENDED}"),
    pane_line(2, 1, f"agentbox new --dir /x -- omp --resume {C}"),
    "window\tagents\t1\t:main\t1\t*\tlayout\t:",
]) + "\n"

RELAY_IMDS = {"name": "agentbox-imds.service", "argv": ["/usr/bin/python3", "relay", "172.25.0.1", "8169"],
              "environment": [], "restart": "always", "restart_sec": 1.0}
RELAY_TMUX = {"name": "agentbox-tmux-agentbox-0123456789ab.service", "argv": ["/usr/bin/socat", "UNIX-LISTEN:x"],
              "environment": ["AGENTBOX_GUARD_BOX=agentbox-0123456789ab", "AGENTBOX_GUARD_PANE=%99"],
              "restart": "always", "restart_sec": 1.0}


class FakeHost:
    """The machine as each case sets it; every action is recorded in `actions`."""

    def __init__(self, state_dir: Path):
        self.uid = 1000
        self.user = "sami"
        self.state_dir = state_dir
        self.socket = Path("/home/sami/.tmux/sockets/tmux-1000/default")
        self.resurrect = Path("/home/sami/.local/share/tmux/resurrect")
        self.manager_state = ur.Manager("active", "inv-1")
        self.linger = True
        self.ready = True
        self.server = True
        self.active_relays: list[dict] = [RELAY_IMDS, RELAY_TMUX]
        self.running_boxes = {"agentbox-0123456789ab"}
        self.live: set[str] | None = {A, B, C}
        self.live_by_id: dict[str, bool | None] = {}
        self.host_omps = {A: ur.Session(A, "/home/sami/src", "theorem"), B: ur.Session(B, "/home/sami/src", "theorem")}
        self.save_text: str | None = SAVE
        self.pane_list: list = []
        self.actions: list[tuple] = []
        self.manager_start_works = True
        self.server_start_works = True
        self.server_flaps = 0
        self.stale: list[str] = []

    def manager(self):
        return self.manager_state

    def lingers(self):
        return self.linger

    def start_manager(self):
        self.actions.append(("start_manager",))
        if self.manager_start_works:
            self.manager_state = ur.Manager("active", "inv-2")
            return ""
        return "exit 1: failed"

    def manager_ready(self):
        return self.ready

    def relays(self):
        return [dict(r) for r in self.active_relays]

    def box_running(self, box):
        return box in self.running_boxes

    def stale_boxes(self):
        return list(self.stale)

    def relay_active(self, name):
        return any(r["name"] == name for r in self.active_relays)

    def start_relay(self, record):
        self.actions.append(("start_relay", record["name"], tuple(record["environment"])))
        self.active_relays.append(record)
        return ""

    def server_alive(self):
        if self.server_flaps:
            self.server_flaps -= 1
            return False
        return self.server

    def pause(self, seconds):
        self.actions.append(("pause", seconds))

    def start_server(self):
        self.actions.append(("start_server",))
        if self.server_start_works:
            self.server = True
            return ""
        return "exit 1: no"

    def panes(self):
        return self.pane_list

    def type_into(self, address, command):
        self.actions.append(("type_into", address, command))
        return ""

    def new_window(self, session):
        self.actions.append(("new_window", session.sid, session.command()))
        return ""

    def read_save(self):
        return self.save_text

    def write_save(self, text):
        self.actions.append(("write_save",))
        self.save_text = text
        return ""

    def census(self):
        return None if self.live is None else set(self.live)

    def session_live(self, sid):
        return self.live_by_id.get(sid, sid in (self.live or set()))

    def host_sessions(self):
        return {sid: s for sid, s in self.host_omps.items() if sid in (self.live or set())}

    def alert(self, key, message):
        self.actions.append(("alert", key, message))
        return ""


@final
class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Case(unittest.TestCase):
    host: FakeHost
    clock: Clock

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = FakeHost(Path(tmp.name))
        self.clock = Clock()

    def recoverer(self):
        return ur.Recoverer(self.host, self.clock)

    def kinds(self, kind: str) -> list[tuple]:
        return [a for a in self.host.actions if a[0] == kind]

    def healthy(self):
        """A recoverer that has taken one census of the healthy machine."""
        r = self.recoverer()
        r.tick()
        self.assertEqual(r.live, {A, B, C})
        self.assertEqual(self.host.actions, [])
        return r

    def kill_everything(self) -> None:
        """What a kill(-1) of the user leaves: no manager, no tmux server, no relay, no host omp."""
        self.host.manager_state = ur.Manager("failed", "")
        self.host.server = False
        self.host.active_relays = []
        self.host.live = {C}  # the box session runs as a box user, which the kill does not reach
        self.host.pane_list = []


@final
class ManagerTests(Case):
    def test_a_failed_manager_of_a_lingering_user_is_started_again(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.clock.now += 10
        r.tick()
        self.assertEqual(self.kinds("start_manager"), [("start_manager",)])

    def test_a_user_who_does_not_linger_gets_no_manager(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.host.linger = False
        self.clock.now += 10
        r.tick()
        self.assertEqual(self.kinds("start_manager"), [])
        self.assertIsNone(r.outage)

    def test_a_manager_that_will_not_start_is_tried_again_after_the_retry_interval_only(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.host.manager_start_works = False
        for _ in range(3):
            self.clock.now += 10
            r.tick()
        self.assertEqual(len(self.kinds("start_manager")), 1)
        self.clock.now += ur.MANAGER_RETRY
        r.tick()
        self.assertEqual(len(self.kinds("start_manager")), 2)

    def test_a_manager_someone_else_restarted_is_an_outage_too(self) -> None:
        r = self.healthy()
        self.host.manager_state = ur.Manager("active", "inv-9")
        self.host.active_relays = []
        self.clock.now += 10
        r.tick()
        self.assertIsNotNone(r.outage)
        self.assertEqual(r.outage.kind, "manager")
        self.assertEqual([a[1] for a in self.kinds("start_relay")],
                         ["agentbox-imds.service", "agentbox-tmux-agentbox-0123456789ab.service"])


@final
class RelayTests(Case):
    def test_after_a_kill_every_recorded_relay_comes_back_and_a_guard_forgets_its_old_pane(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.clock.now += 10
        r.tick()  # starts the manager
        for _ in range(6):
            self.clock.now += 10
            r.tick()
        started = {a[1]: a[2] for a in self.kinds("start_relay")}
        self.assertEqual(set(started), {"agentbox-imds.service", "agentbox-tmux-agentbox-0123456789ab.service"})
        # The new server numbers its panes from %0 again, so %99 would name another pane.
        self.assertIn("AGENTBOX_GUARD_PANE=", started["agentbox-tmux-agentbox-0123456789ab.service"])
        self.assertNotIn("AGENTBOX_GUARD_PANE=%99", started["agentbox-tmux-agentbox-0123456789ab.service"])

    def test_the_relay_of_a_box_that_no_longer_runs_is_not_started(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.host.running_boxes = set()
        for _ in range(8):
            self.clock.now += 10
            r.tick()
        self.assertEqual([a[1] for a in self.kinds("start_relay")], ["agentbox-imds.service"])

    def test_relays_start_as_soon_as_the_manager_is_ready_without_waiting_for_the_leases(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.clock.now += 10
        r.tick()  # outage found, manager started
        self.clock.now += 10
        r.tick()
        self.assertEqual(len(self.kinds("start_relay")), 2)
        self.assertEqual(self.kinds("start_server"), [])

    def test_no_relay_starts_before_the_manager_is_ready(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.host.ready = False
        for _ in range(8):
            self.clock.now += 10
            r.tick()
        self.assertEqual(self.kinds("start_relay"), [])
        self.assertEqual(self.kinds("start_server"), [])


@final
class ServerTests(Case):
    def test_the_server_waits_until_the_killed_sessions_leases_expired(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.clock.now += 10
        r.tick()  # outage begins, manager started
        self.clock.now += 10
        r.tick()
        self.assertEqual(self.kinds("start_server"), [], "started while the killed omps' leases still count as live")
        self.clock.now += ur.LEASE_WAIT
        r.tick()
        self.assertEqual(self.kinds("start_server"), [("start_server",)])

    def test_the_restore_leaves_out_a_session_that_was_not_live_at_the_last_census(self) -> None:
        r = self.healthy()
        self.kill_everything()
        for _ in range(8):
            self.clock.now += 10
            r.tick()
        self.assertEqual(self.kinds("write_save"), [("write_save",)])
        assert self.host.save_text is not None
        resumed = {p.sid for p in ur.saved_panes(self.host.save_text)}
        self.assertEqual(resumed, {A, B, C})
        self.assertNotIn(ENDED, self.host.save_text)

    def test_a_server_that_dies_alone_is_started_again(self) -> None:
        r = self.healthy()
        self.host.server = False
        self.host.live = {C}
        for _ in range(8):
            self.clock.now += 10
            r.tick()
        self.assertEqual(self.kinds("start_manager"), [])
        self.assertEqual(self.kinds("start_server"), [("start_server",)])

    def test_a_server_that_misses_one_connect_is_not_an_outage(self) -> None:
        r = self.healthy()
        self.host.server_flaps = 1
        self.clock.now += 10
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            r.tick()
        self.assertNotIn("outage", out.getvalue())
        self.assertIsNone(r.outage)
        self.assertEqual(self.kinds("start_server"), [])

    def test_a_server_that_answers_again_before_its_start_ends_the_outage_with_nothing_resumed(self) -> None:
        r = self.healthy()
        self.host.server_flaps = 2
        self.clock.now += 10
        r.tick()
        self.assertIsNone(r.outage)
        self.host.live = {C}
        self.host.pane_list = [ur.Pane("agents:1.1", True), ur.Pane("agents:1.2", True)]
        for _ in range(int(ur.REVIVE_DELAY / 10) + 2):
            self.clock.now += 10
            r.tick()
        self.assertEqual(self.kinds("start_server"), [])
        self.assertEqual(self.kinds("type_into"), [])

    def test_a_server_never_seen_is_not_started(self) -> None:
        self.host.server = False
        r = self.recoverer()
        for _ in range(10):
            self.clock.now += 10
            r.tick()
        self.assertEqual(self.kinds("start_server"), [])

    def test_a_server_that_will_not_start_is_tried_three_times_then_reported(self) -> None:
        r = self.healthy()
        self.kill_everything()
        self.host.server_start_works = False
        for _ in range(int((ur.LEASE_WAIT + ur.SERVER_RETRY * 4) / 10) + 5):
            self.clock.now += 10
            r.tick()
        self.assertEqual(len(self.kinds("start_server")), ur.SERVER_TRIES)
        alerts = self.kinds("alert")
        self.assertEqual(len(alerts), 1)
        self.assertIn("did not start", alerts[0][2])


@final
class ReviveTests(Case):
    def run_outage(self, r) -> None:
        self.kill_everything()
        self.clock.now += 10
        r.tick()
        self.clock.now += ur.LEASE_WAIT + 10
        r.tick()  # starts the server
        self.assertEqual(self.kinds("start_server"), [("start_server",)])

    def test_a_session_the_restore_left_at_a_shell_is_typed_into_its_pane(self) -> None:
        r = self.healthy()
        self.run_outage(r)
        # The restore brought A back; B's resume was refused (its pane is at a shell).
        self.host.live = {A, C}
        self.host.pane_list = [ur.Pane("agents:1.1", False), ur.Pane("agents:1.2", True)]
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        self.assertEqual(self.kinds("type_into"), [("type_into", "agents:1.2", f"OMP_CONTEXT=theorem omp --resume {B}")])
        self.assertIsNone(r.outage)

    def test_nothing_is_typed_into_a_pane_that_runs_something(self) -> None:
        r = self.healthy()
        self.run_outage(r)
        self.host.live = {A, C}
        self.host.pane_list = [ur.Pane("agents:1.1", False), ur.Pane("agents:1.2", False)]
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        self.assertEqual(self.kinds("type_into"), [])
        # Nor is a second copy opened elsewhere: a busy pane of the save is taken to run the session.
        self.assertEqual(self.kinds("new_window"), [])

    def test_a_session_started_after_the_save_comes_back_in_a_new_window(self) -> None:
        self.host.live = {A, B, C, D}
        self.host.host_omps[D] = ur.Session(D, "/home/sami/src/x", "theorem", "work")
        r = self.recoverer()
        r.tick()
        self.run_outage(r)
        self.host.live = {A, B, C}
        self.host.pane_list = [ur.Pane("agents:1.1", False), ur.Pane("agents:1.2", False)]
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        self.assertEqual(self.kinds("new_window"), [("new_window", D, f"OMP_CONTEXT=theorem omp --resume {D} --profile work")])

    def test_a_session_omp_session_live_calls_live_or_cannot_answer_for_is_left_alone(self) -> None:
        r = self.healthy()
        self.run_outage(r)
        self.host.live = {C}
        self.host.live_by_id = {A: True, B: None}
        self.host.pane_list = [ur.Pane("agents:1.1", True), ur.Pane("agents:1.2", True)]
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        self.assertEqual(self.kinds("type_into"), [])
        self.assertEqual(self.kinds("new_window"), [])

    def test_no_session_is_resumed_before_the_restore_had_its_time(self) -> None:
        r = self.healthy()
        self.run_outage(r)
        self.host.live = {C}
        self.host.pane_list = [ur.Pane("agents:1.1", True), ur.Pane("agents:1.2", True)]
        self.clock.now += ur.REVIVE_DELAY - 20
        r.tick()
        self.assertEqual(self.kinds("type_into"), [])
        self.clock.now += 30
        r.tick()
        self.assertEqual(len(self.kinds("type_into")), 2)

    def test_the_notice_names_each_box_that_kept_the_old_secretsd_socket(self) -> None:
        r = self.healthy()
        self.host.stale = ["agentbox-0123456789ab"]
        self.run_outage(r)
        self.host.live = {A, B, C}
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        alerts = self.kinds("alert")
        self.assertEqual(len(alerts), 1)
        self.assertIn("old secretsd socket", alerts[0][2])
        self.assertIn("agentbox-0123456789ab", alerts[0][2])

    def test_one_notice_per_outage(self) -> None:
        r = self.healthy()
        self.run_outage(r)
        self.host.live = {A, B, C}
        self.clock.now += ur.REVIVE_DELAY
        r.tick()
        for _ in range(10):
            self.clock.now += 10
            r.tick()
        alerts = self.kinds("alert")
        self.assertEqual(len(alerts), 1)
        self.assertIn("manager outage", alerts[0][2])
        self.assertLessEqual(len(alerts[0][2]), 600)


@final
class VanishTests(Case):
    def many(self) -> None:
        self.host.live = {A, B, D, E, F, ENDED, C}
        for sid in (D, E, F, ENDED):
            self.host.host_omps[sid] = ur.Session(sid, "/home/sami/src", "theorem")

    def test_most_host_sessions_vanishing_at_once_is_an_outage_and_they_come_back(self) -> None:
        self.many()
        r = self.recoverer()
        r.tick()
        self.host.live = {A, C}  # five of six host sessions gone, the server and the manager up
        self.host.pane_list = [ur.Pane("agents:1.1", False), ur.Pane("agents:1.2", True), ur.Pane("agents:1.4", True)]
        self.clock.now += ur.RECORD
        r.tick()
        self.assertIsNotNone(r.outage)
        self.assertEqual(r.outage.kind, "sessions")
        self.assertEqual(self.kinds("start_server"), [])
        self.clock.now += ur.LEASE_WAIT
        r.tick()
        self.assertEqual({a[1] for a in self.kinds("type_into")}, {"agents:1.2", "agents:1.4"})
        self.assertEqual({a[1] for a in self.kinds("new_window")}, {D, E, F})

    def test_a_census_an_outage_overlapped_does_not_replace_the_record(self) -> None:
        # The first live test: the kill landed while omp-session-live ran, and its empty answer
        # replaced the record, so the restore resumed a session that had ended and skipped one
        # that had not been saved.
        r = self.recoverer()
        r.tick()
        host = self.host
        census = host.census

        def census_during_the_kill():
            host.manager_state = ur.Manager("failed", "")
            host.server = False
            host.live = {C}
            return census()

        host.census = census_during_the_kill  # pyright: ignore[reportAttributeAccessIssue]
        self.clock.now += ur.RECORD
        r.tick()
        self.assertEqual(r.live, {A, B, C})
        host.census = census  # pyright: ignore[reportAttributeAccessIssue]
        self.clock.now += 10
        r.tick()
        self.assertIsNotNone(r.outage)
        self.assertEqual(r.outage.live, {A, B, C})

    def test_a_few_sessions_ending_is_not_an_outage(self) -> None:
        self.many()
        r = self.recoverer()
        r.tick()
        self.host.live = {A, B, D, E, C}  # two of six ended
        self.clock.now += ur.RECORD
        r.tick()
        self.assertIsNone(r.outage)
        self.assertEqual(r.live, {A, B, D, E, C})

    def test_an_unreadable_census_changes_nothing(self) -> None:
        self.many()
        r = self.recoverer()
        r.tick()
        self.host.live = None
        self.clock.now += ur.RECORD
        r.tick()
        self.assertIsNone(r.outage)
        self.assertEqual(r.live, {A, B, D, E, F, ENDED, C})


@final
class StateTests(Case):
    def test_the_record_survives_a_restart_of_the_unit(self) -> None:
        self.healthy()
        again = self.recoverer()
        self.assertEqual(again.live, {A, B, C})
        self.assertEqual([r["name"] for r in again.relays],
                         ["agentbox-imds.service", "agentbox-tmux-agentbox-0123456789ab.service"])
        self.assertTrue(again.server_seen)
        self.assertEqual(again.invocation, "inv-1")

    def test_after_a_reboot_the_new_manager_gets_the_old_relays_and_sessions(self) -> None:
        self.healthy()
        self.kill_everything()
        self.host.manager_state = ur.Manager("active", "inv-after-reboot")
        r = self.recoverer()
        for _ in range(8):
            self.clock.now += 10
            r.tick()
        self.assertEqual(len(self.kinds("start_relay")), 2)
        self.assertEqual(self.kinds("start_server"), [("start_server",)])


@final
class ParseTests(unittest.TestCase):
    def test_the_session_of_an_omp_command_line(self) -> None:
        self.assertEqual(ur.session_of_argv(["omp", "--resume", A]), A)
        self.assertEqual(ur.session_of_argv(["omp", f"--resume={A}"]), A)
        self.assertEqual(ur.session_of_argv(["omp", "--session-id", A, "--model", "x"]), A)
        self.assertEqual(ur.session_of_argv(["omp", "--resume", f"/h/.omp/s/2026_{A}.jsonl"]), A)
        self.assertEqual(ur.session_of_argv(["omp", "-p", "hello"]), "")

    def test_a_save_names_each_omp_pane_and_its_session(self) -> None:
        panes = ur.saved_panes(SAVE)
        self.assertEqual([(p.address, p.sid) for p in panes],
                         [("agents:1.1", A), ("agents:1.2", B), ("agents:1.4", ENDED), ("agents:2.1", C)])

    def test_the_trimmed_save_keeps_every_other_line_as_it_was(self) -> None:
        trimmed, dropped = ur.filter_save(SAVE, {A, B, C})
        self.assertEqual(dropped, [ENDED])
        before, after = SAVE.splitlines(), trimmed.splitlines()
        self.assertEqual(len(before), len(after))
        changed = [i for i, (x, y) in enumerate(zip(before, after)) if x != y]
        self.assertEqual(changed, [3])
        self.assertTrue(after[3].endswith("\t:"))


if __name__ == "__main__":
    unittest.main()
