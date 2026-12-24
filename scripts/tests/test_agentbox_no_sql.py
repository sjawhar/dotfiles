#!/usr/bin/env python3
"""Boxes share the machine's session database route when one is configured.

Sami's https://dispatch.tail12ec1c.ts.net/issues/INFRA-3905#comment-24f0f5cb-e4e0-4106-8d5a-8f968c931424
decision supersedes INFRA-1720 R6. Exercise the real mount, relay and environment
argument builders, with a stand-in for Docker and the host listeners.
"""

from __future__ import annotations

import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
GATEWAY = "172.31.0.1"
SID = "01a1f00d-0000-7000-8000-00000000a001"

# Everything that needs a real host, EXCEPT mount_args and session_env, which are under test.
NO_HOST = (
    "image_tag() { echo agentbox:test; }; build_image() { :; }; ensure_forwarders() { :; }\n"
    f"ensure_network() {{ NETWORK_GATEWAY={GATEWAY} NETWORK_SUBNET=172.31.0.0/16; }}\n"
    "clone_checkout() { mkdir -p -- \"$2\"; }; close_box() { :; }; box_cache_mounts() { :; }\n"
    "forward_channels() { FORWARD_CHANNELS=(); }\n"
    "collect_start() { :; }\n"
)


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    _ = path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


# unittest constructs tests before it initializes their fixtures in setUp().
# pyright: reportUninitializedInstanceVariable=false, reportImplicitOverride=false
@final
class SessionStoreInAgentbox(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        (self.home / ".omp" / "agent" / "sessions").mkdir(parents=True)
        (self.root / "src" / "repo1").mkdir(parents=True)
        (self.root / "durable").mkdir()
        self.stubs = self.root / "bin"
        self.run_args = self.root / "run-args"
        write_stub(self.stubs, "docker", r'[[ "$1" == run ]] && { shift; printf "%s\n" "$@" >"$STUB_RUN_ARGS"; }; exit 0')
        for name in ("git", "sleep"):
            write_stub(self.stubs, name, "exit 0")
        write_stub(self.stubs, "curl", "exit 7")
        write_stub(self.stubs, "agent-secrets", "echo none; exit 1")
        write_stub(self.stubs, "sudo", "exit 0")
        write_stub(self.stubs, "df", "printf 'Avail\\n%s\\n' 1099511627776")
        write_stub(self.stubs, "mountpoint", "exit 1")
        # One listener is the session database proxy; another exercises the ordinary relay.
        write_stub(self.stubs, "ss", "printf 'LISTEN 0 4096 127.0.0.1:5432 0.0.0.0:*\\nLISTEN 0 4096 127.0.0.1:5005 0.0.0.0:*\\n'")
        self.sqlite = self.root / "SQLITE"
        write_stub(self.stubs, "sqlite3", f'echo "$*" >>"{self.sqlite}"; exit 0')
        dot = self.root / "dotfiles"
        write_stub(dot / "scripts", "envoy-nats-seed", "exit 1")
        # The real snapshot, which writes the box's private Docker config and its (empty) bind
        # list into the fixture's box tree: mount_args reads that list, and a stub that writes
        # nothing made this test depend on the host's own ~/.docker.
        (dot / "scripts" / "agentbox-docker-snapshot").symlink_to(DOTFILES / "scripts" / "agentbox-docker-snapshot")
        write_stub(dot / "scripts", "on-google-vm", "exit 1")
        write_stub(dot / "scripts", "omp-session-live", "exit 1")
        write_stub(dot / "scripts", "agent-session", '[[ "${AGENT_SESSION_PREPARE_ONLY:-}" == 1 ]]')
        (dot / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        (dot / "agentbox").symlink_to(DOTFILES / "agentbox")
        # mount_args refuses a box with no secretsd socket to bind. The fixture's own socket, so the
        # test does not depend on the host running secretsd (a Legion pod does not).
        self.secretsd = self.root / "secretsd.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.secretsd))
        self.addCleanup(listener.close)
        self.env = {
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(dot),
            "AGENTBOX_SRC": str(self.root / "src"),
            "AGENTBOX_DURABLE": str(self.root / "durable"),
            "AGENTBOX_RUN_BASE": str(self.root / "run"),
            "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_DISKS": str(self.root / "disks"),
            # The box's exit row, in the fixture and not in this host's
            # /mnt/durable/<user>/agentbox-exits.tsv.
            "AGENTBOX_EXITS": str(self.root / "agentbox-exits.tsv"),
            "AGENTBOX_DISK": "0",
            "AGENT_SECRETS_URL": "https://broker.example",
            "STUB_RUN_ARGS": str(self.run_args),
        }
        self.env["XDG_RUNTIME_DIR"] = str(self.root / "host-runtime")
        self.dsn = self.root / "host-runtime/omp-session-sql/dsn"

    def run_bash(self, body: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\n{body}'], capture_output=True, text=True,
                              check=False, timeout=120, env={**self.env, **(env or {})})

    def test_box_new_rejects_a_non_live_checkout_before_launching_omp(self) -> None:
        dot = Path(self.env["DOTFILES_DIR"])
        live = self.home / ".dotfiles"
        (live / "scripts").mkdir(parents=True)
        _ = shutil.copy2(AGENTBOX, live / "scripts/agentbox")
        for item in (dot / "scripts").iterdir():
            (live / "scripts" / item.name).symlink_to(item)
        for name in ("agent-secrets", "agentbox"):
            (live / name).symlink_to(dot / name)
        checkout_script = dot / "scripts/agentbox"
        _ = checkout_script.write_bytes(AGENTBOX.read_bytes())
        checkout_script.chmod(0o755)
        agent = self.home / ".omp/agent"
        overlay = agent / "config.scopes.theorem.yml"
        rules = agent / "SAMI-RULES.md"
        _ = overlay.write_text("skills: {customDirectories: [installed]}\n")
        rules.symlink_to(live / ".claude/CLAUDE.md")
        before = (overlay.read_bytes(), rules.readlink())
        # Use the executable's real dispatch and self-copy; keep the actual launch
        # off the machine by replacing only the image/host and container boundary.
        bootstrap = self.root / "bootstrap"
        _ = bootstrap.write_text(
            f"""before_new() {{
    [[ "$BASH_COMMAND" == 'cmd_new "$@"' ]] || return 0
    trap - DEBUG
    SECRETSD_SOCK='{self.secretsd}'
{NO_HOST}}}
trap before_new DEBUG
"""
        )

        def launch(checkout: Path, script: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(script), "new", "--dir", str(self.root / "src/repo1"), "--", "omp", "--resume",
                 str(agent / f"2026-12-21T00-00-00-000Z_{SID}.jsonl")],
                env={**self.env, "DOTFILES_DIR": str(checkout), "BASH_ENV": str(bootstrap), "TMPDIR": str(self.root)},
                capture_output=True, text=True, check=False, timeout=60,
            )

        result = launch(dot, checkout_script)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("use the installed agentbox", result.stderr)
        self.assertFalse(self.run_args.exists(), "must refuse before starting the container's omp runner")
        self.assertEqual((overlay.read_bytes(), rules.readlink()), before)
        installed = launch(live, live / "scripts/agentbox")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        runner_argv = self.run_args.read_text().splitlines()
        self.assertIn(str(live / "scripts/agentbox-run.ts"), runner_argv)
        self.assertIn(f"{live}:{live}", runner_argv)
        image_shim = "/opt/sami/dotfiles/shims/omp"
        mounts = [value for flag, value in zip(runner_argv, runner_argv[1:]) if flag == "-v"]
        forwarders = [Path(value.removesuffix(f":{image_shim}:ro"))
                      for value in mounts if value.endswith(f":{image_shim}:ro")]
        self.assertEqual(len(forwarders), 1, "the image Omp shim must be replaced, read-only")
        write_stub(live / "shims", "omp", 'printf "%s\\n" "$DOTFILES_DIR" "$@"')
        launched = subprocess.run(
            [str(forwarders[0]), "--resume", SID], text=True, capture_output=True, check=False,
            env={**self.env, "DOTFILES_DIR": "/opt/sami/dotfiles"}, timeout=10,
        )
        self.assertEqual(launched.returncode, 0, launched.stderr)
        self.assertEqual(launched.stdout.splitlines(), [str(live), "--resume", SID])
        self.assertEqual((overlay.read_bytes(), rules.readlink()), before)


    def test_sql_route_in_agentbox(self) -> None:
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        got = self.run_bash(f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new repo1 -- omp --resume {SID}")
        self.assertEqual(got.returncode, 0, got.stderr[-3000:])
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        target = next(a.split("=", 1)[1] for a in args if a.startswith("XDG_RUNTIME_DIR="))
        self.assertIn(f"{self.dsn.parent}:{target}/omp-session-sql:ro", args)
        self.assertIn("OMP_SESSION_STORAGE=sql", args)
        self.assertIn(f"OMP_SESSION_SQL_DSN_FILE={target}/omp-session-sql/dsn", args)
        self.assertIn("OMP_SESSION_SQL_CREATE_TABLE=0", args)
        self.assertIn("OMP_SESSION_EXCLUSIVE=1", args)
        channels = next(a for a in args if a.startswith("AGENTBOX_FORWARD_CHANNELS="))
        self.assertIn("127.0.0.1:5005", channels)
        self.assertIn("127.0.0.1:5432", channels)

    def test_host_command_printed_by_old_box_starts_sql_for_same_transcript(self) -> None:
        transcript = self.home / ".omp/agent/sessions" / f"2026-12-21T00-00-00-000Z_{SID}.jsonl"
        _ = transcript.write_text('{"type":"session","id":"' + SID + '"}\n')
        old_runtime = self.root / "old-box-runtime"
        old_runtime.mkdir()
        _ = (old_runtime / "agentbox-session").write_text(f"version=1\nsession={SID}\nfile={transcript}\n")
        (self.home / ".omp/session-sql-enabled").touch()
        work = self.root / "src/repo1"
        result = subprocess.run(
            [str(DOTFILES / "scripts/omp-session-dsn"), "--ensure", str(old_runtime / "omp-session-sql/dsn")],
            env={**self.env, "XDG_RUNTIME_DIR": str(old_runtime), "AGENTBOX_BOX": "agentbox-1234",
                 "AGENTBOX_DIRS": str(work)},
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        argv = shlex.split(result.stderr.partition("on the host run ")[2])
        self.assertEqual(argv[:2], ["agentbox", "new"])
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        # Run the printed command's actual host launcher through its Docker boundary.
        launch = self.run_bash(f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new {shlex.join(argv[2:])}")
        self.assertEqual(launch.returncode, 0, launch.stderr)
        docker_argv = self.run_args.read_text().splitlines()
        self.assertIn("OMP_SESSION_STORAGE=sql", docker_argv)
        self.assertIn("127.0.0.1:5432", next(arg for arg in docker_argv if arg.startswith("AGENTBOX_FORWARD_CHANNELS=")))
        self.assertEqual(docker_argv[-3:], ["omp", "--resume", str(transcript)])

    def test_sql_new_box_refuses_a_live_file_writer_by_path_id_and_prefix(self) -> None:
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        dot = Path(self.env["DOTFILES_DIR"])
        write_stub(dot / "scripts", "omp-session-live",
                   'printf "123\\tthe session file of box agentbox-deadbeef0000 names ' + SID + '\\n"')
        path = self.home / ".omp/agent/sessions" / f"2026-12-21T00-00-00-000Z_{SID}.jsonl"
        for target in (str(path), SID, SID[:8]):
            with self.subTest(target=target):
                got = self.run_bash(
                    f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new repo1 -- omp --resume {shlex.quote(target)}",
                )
                self.assertNotEqual(got.returncode, 0, got.stderr)
                self.assertIn("agentbox-deadbeef0000", got.stderr)
                self.assertFalse(self.run_args.exists())

    def test_box_creation_stops_when_host_session_preparation_refuses(self) -> None:
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        dot = Path(self.env["DOTFILES_DIR"])
        write_stub(dot / "scripts", "agent-session", '[[ "$AGENT_SESSION_PREPARE_ONLY" == 1 && "$1" == omp ]] || exit 6\n'
                   + 'echo "writer visible on the host" >&2; exit 3')
        custom = str(self.root / "outside 'default buckets'")
        got = self.run_bash(
            f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new -e PI_CODING_AGENT_SESSION_DIR repo1 -- omp --resume {SID}",
            {"PI_CODING_AGENT_SESSION_DIR": custom},
        )
        self.assertEqual(got.returncode, 3, got.stderr)
        self.assertIn("writer visible on the host", got.stderr)
        self.assertIn("session was not started", got.stderr)
        retry = shlex.split(got.stderr.partition("Retry with:\n")[2])
        self.assertEqual(retry[-9:],
                         ["agentbox", "new", "-e", "PI_CODING_AGENT_SESSION_DIR", "repo1", "--", "omp", "--resume", SID])
        self.assertIn(f"PI_CODING_AGENT_SESSION_DIR={custom}", retry)
        self.assertFalse(self.run_args.exists())

    def test_no_dsn_leaves_box_on_file_storage(self) -> None:
        got = self.run_bash(f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new repo1 -- omp")
        self.assertEqual(got.returncode, 0, got.stderr[-3000:])
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        self.assertFalse([a for a in args if "omp-session-sql" in a or a.startswith("OMP_SESSION_SQL")])
        channels = next(a for a in args if a.startswith("AGENTBOX_FORWARD_CHANNELS="))
        self.assertIn("127.0.0.1:5005", channels)
        self.assertNotIn(":5432", channels)

    def test_file_storage_box_gets_no_sql_route_on_a_host_with_one(self) -> None:
        """`agentbox move --self` gives `-e OMP_SESSION_STORAGE=file` for a session on file storage:
        the new box keeps the session there, as an in-place restart does, so it gets no DSN, no
        relay of the proxy and no adoption into SQL on the host (test_sql_route_in_agentbox is the
        same launch without it)."""
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        prepared = self.root / "prepared"
        write_stub(Path(self.env["DOTFILES_DIR"]) / "scripts", "agent-session", f'echo "$*" >>"{prepared}"')
        got = self.run_bash(
            f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new -e OMP_SESSION_STORAGE=file repo1 -- omp --resume {SID}")
        self.assertEqual(got.returncode, 0, got.stderr[-3000:])
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        self.assertIn("OMP_SESSION_STORAGE=file", args)
        self.assertIn("OMP_SESSION_EXCLUSIVE=1", args)
        self.assertFalse([a for a in args if "omp-session-sql" in a or a.startswith("OMP_SESSION_SQL")
                          or a == "OMP_SESSION_STORAGE=sql"])
        channels = next(a for a in args if a.startswith("AGENTBOX_FORWARD_CHANNELS="))
        self.assertIn("127.0.0.1:5005", channels)
        self.assertNotIn(":5432", channels)
        self.assertFalse(prepared.exists(), "the host adopts nothing into SQL for this box")

    def test_opted_in_box_refuses_missing_runtime_dsn(self) -> None:
        marker = self.home / ".config/omp/session-sql-enabled"
        marker.parent.mkdir(parents=True)
        marker.touch()
        dot = Path(self.env["DOTFILES_DIR"])
        (dot / "scripts/omp-session-dsn").symlink_to(DOTFILES / "scripts/omp-session-dsn")
        write_stub(self.stubs, "systemctl", "exit 1")
        write_stub(self.stubs, "logger", "exit 0")
        got = self.run_bash(f"SECRETSD_SOCK={self.secretsd}\n{NO_HOST}cmd_new repo1 -- omp")
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("systemctl --user start omp-session-dsn.service", got.stderr)
        self.assertFalse(self.run_args.exists())

    def test_a_move_copies_no_database_setting_and_reads_no_sweep_record(self) -> None:
        proc = self.root / "proc" / "1101"
        (proc / "fd").mkdir(parents=True)
        _ = (proc / "environ").write_bytes(b"OMP_PROFILE=pbc\0OMP_SESSION_STORAGE=sql\0OMP_SESSION_SQL_DSN_FILE=/run/dsn\0")
        got = self.run_bash("move_session_env 1101", {"AGENTBOX_PROC": str(self.root / "proc")})
        self.assertEqual(got.stdout, "-e\nOMP_PROFILE=pbc\n", got.stderr)
        # A file-mode move does not consult the sweep's deleted-file records.
        _ = (proc / "environ").write_bytes(b"OMP_PROFILE=pbc\0")
        record = self.root / "deleted.tsv"
        swept = self.home / ".omp/agent/sessions/-lane" / f"2026-10-25T02-17-36-102Z_{SID}.jsonl"
        _ = record.write_text(f"{swept}\t100\tabc\t\t2026-11-02T08:00:00Z\n", encoding="utf-8")
        _ = (proc / "cmdline").write_bytes(f"omp\0--resume\0{SID}\0".encode())
        got = self.run_bash(f"move_transcript 1101 {SID}",
                            {"AGENTBOX_PROC": str(self.root / "proc"), "AGENTBOX_SWEEP_RECORD": str(record)})
        self.assertEqual((got.returncode, got.stdout), (1, ""), "the sweep's record is not read")

    def test_same_host_move_keeps_sql_path_without_local_file(self) -> None:
        proc = self.root / "proc/1101"
        proc.mkdir(parents=True)
        _ = (proc / "environ").write_bytes(b"OMP_SESSION_STORAGE=sql\0")
        self.dsn.parent.mkdir(parents=True)
        _ = self.dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        path = self.home / f".omp/agent/sessions/-lane/2026-10-25T02-17-36-102Z_{SID}.jsonl"
        executable = Path(self.env["DOTFILES_DIR"]) / "scripts/omp-session-adopt.py"
        executable.symlink_to(DOTFILES / "scripts/omp-session-adopt.py")
        write_stub(self.stubs, "psql", f"""cat >/dev/null
printf '%s\\n' '"{path}"'""")
        got = self.run_bash(f'move_resume_check 1101 "{SID}" && printf "%s\\n" "$MOVE_RESUME"',
                            {"AGENTBOX_PROC": str(proc.parent)})
        self.assertEqual((got.returncode, got.stdout), (0, f"{path}\n"), got.stderr)
        self.assertFalse(path.exists())

    def test_cross_host_move_refuses_sql_before_touching_the_box(self) -> None:
        got = self.run_bash("move_to_in_box some-target false",
                            {"OMP_SESSION_STORAGE": "sql", "OMP_SESSION_ID": SID})
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("agentbox move --to cannot move a SQL-backed session; nothing was hung up", got.stderr)
        self.assertIn("theorem-session launch --move", got.stderr)

    def test_no_line_of_agentbox_runs_an_sql_client(self) -> None:
        """omp's own agent.db was read with sqlite3 to warn of MCP logins a target machine lacks
        (move_to_mcp_logins). No line runs sqlite3 or psql now; the one mention left is the box
        doctor's list of tools a box has. Any code line that names either counts, however it calls
        it: a call through a variable (`"${SQLITE:-sqlite3}" …`) passed the older match, which
        looked for the name followed by a space, a `)` or after a quote."""
        text = AGENTBOX.read_text(encoding="utf-8").splitlines()
        runs = [line for line in text
                if re.search(r"sqlite|\bpsql\b", line, re.IGNORECASE)
                and not line.lstrip().startswith("#")
                and not line.lstrip().startswith("for t in ")]
        self.assertEqual(runs, [], "scripts/agentbox runs no SQL client")
        self.assertEqual(self.run_bash("declare -F move_to_mcp_logins move_to_warn_mcp_logins").stdout, "")

    def test_agent_session_exports_no_fallback_ledger(self) -> None:
        """scripts/agent-session pointed every session, in a box too, at a fallback ledger of omp's
        database store on the durable disk, which omp at the pinned build does not read and which
        made a directory omp-session-sql there; scripts/omp-session-fallbacks read it."""
        dot = self.root / "dotfiles-session"
        (dot / "scripts").mkdir(parents=True)
        (dot / "shims").mkdir()
        write_stub(dot / "scripts", "agent-secrets-session", 'exec "$@"')
        if (DOTFILES / "scripts" / "agent-spend-env.sh").exists():
            _ = (dot / "scripts" / "agent-spend-env.sh").write_bytes((DOTFILES / "scripts" / "agent-spend-env.sh").read_bytes())
        agent = self.root / "omp"
        _ = agent.write_text('#!/bin/bash\nprintf "LEDGER=%s\\n" "${OMP_SESSION_SQL_FALLBACK_LEDGER-unset}"\n', encoding="utf-8")
        agent.chmod(0o755)
        durable = self.root / "durable"
        result = subprocess.run(
            [str(DOTFILES / "scripts" / "agent-session"), str(agent)],
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.root), "USER": "agent-session-no-sql-test-user",
                 "DOTFILES_DIR": str(dot), "XDG_CONFIG_HOME": str(self.root / "config"),
                 "XDG_CACHE_HOME": str(self.root / "cache"), "AGENTBOX_DURABLE": str(durable),
                 "AGENT_SESSION_NVME_HOME": str(self.root / "nvme")},
            cwd=self.root, capture_output=True, text=True, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LEDGER=unset", result.stdout, "the control: the agent ran and printed")
        self.assertFalse((durable / "omp-session-sql").exists())
        self.assertFalse((DOTFILES / "scripts" / "omp-session-fallbacks").exists())


if __name__ == "__main__":
    _ = unittest.main()
