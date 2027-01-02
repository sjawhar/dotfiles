"""Exercise the Slack header command with a broker client stand-in.

The broker URL comes from agent-secrets/broker-url.sh, which reads the private overlay's env.sh: a
scratch DOTFILES_DIR holds a fixture of it.
"""

from __future__ import annotations

import concurrent.futures
import fcntl
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts/slack-mcp-header"
REASON = "the slack MCP server of Sami's omp sessions"
REQUEST = ["request", "SAMI_SLACK_MCP", "--reason", REASON, "--json"]
STATUS = ["status", "r1", "--json"]
RELEASE = ["SAMI_SLACK_MCP", "--reason", REASON, "--wait", "0s", "--", "sh", "-c",
           'printf "Bearer %s" "$SAMI_SLACK_MCP"']
SESSION_ID = "01a27c74-0000-7000-8000-00000000d1f7"


def overlay_checkout(root: Path, env_sh: str | None = "AGENT_SECRETS_URL=https://broker.example.com\n") -> Path:
    """A DOTFILES_DIR: links to agent-secrets/ and scripts/overlay-env.sh, and, unless env_sh is
    None, the private overlay's env.sh."""
    (root / "scripts").mkdir(parents=True)
    (root / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
    (root / "scripts" / "overlay-env.sh").symlink_to(DOTFILES / "scripts" / "overlay-env.sh")
    if env_sh is not None:
        env = root / ".secrets" / "dotfiles" / "env.sh"
        env.parent.mkdir(parents=True)
        _ = env.write_text(env_sh, encoding="utf-8")
    return root


class Broker:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.dotfiles: Path = overlay_checkout(root / "dotfiles")
        self.state: Path = self.state_for(SESSION_ID)
        stub = root / "agent-secrets"
        _ = stub.write_text(f"#!{sys.executable}\n" + '''
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    print(json.dumps(args), file=log)
claim = Path(os.environ["STUB_LOG"]).with_name("requested-session")
session = os.environ.get("OMP_SESSION_ID", "")
checks_session = os.environ["CHECK_SESSION"] == "1"
if checks_session:
    with claim.with_name("broker-sessions").open("a", encoding="utf-8") as log:
        print(session, file=log)
if args[0] == "status":
    state = os.environ["STATUS_STATE"]
    print(json.dumps({"state": "granted" if state == "read_failed" else state}))
    sys.exit(1 if state == "read_failed" else 0)
elif args[0] == "request":
    state = os.environ["REQUEST_STATE"]
    if state == "unknown":
        import time
        time.sleep(float(os.environ["STUB_SLEEP"]))
        print("agent-secrets request: no agent secret has this name (UNKNOWN_SECRET) (answer a1)", file=sys.stderr)
        sys.exit(1)
    if state == "transport":
        print("agent-secrets request: POST https://broker/v1/requests: connection refused", file=sys.stderr)
        sys.exit(1)
    if checks_session:
        if not claim.exists():
            claim.write_text(session, encoding="utf-8")
        elif claim.read_text(encoding="utf-8") != session:
            print(json.dumps({"request_id": "r2", "state": "pending"}))
            sys.exit(75)
    request_id = os.environ["REQUEST_ID"] or ("r2" if state == "denied" else "r1")
    print(json.dumps({"request_id": request_id, "state": state}))
    sys.exit({"granted": 0, "pending": 75, "denied": 77}[state])
else:
    if checks_session and claim.read_text(encoding="utf-8") != session:
        sys.exit(77)
    command = args[args.index("--") + 1:]
    os.environ["SAMI_SLACK_MCP"] = "stub-token"
    os.execvp(command[0], command)
''', encoding="utf-8")
        stub.chmod(0o755)

    def state_for(self, session: str) -> Path:
        return self.root / f"slack-mcp-{os.getuid()}-{session}"

    def run(self, *args: str, request: str = "granted", status: str = "pending",
            current: str = SESSION_ID, request_id: str = "", check_session: bool = False,
            delay: float = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=15,
            env={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root),
                 "DOTFILES_DIR": str(self.dotfiles), "PATH": f"{self.root}:{os.defpath}",
                 "STUB_LOG": str(self.root / "calls"), "REQUEST_STATE": request, "STATUS_STATE": status,
                 "OMP_SESSION_ID": current, "REQUEST_ID": request_id, "CHECK_SESSION": str(int(check_session)),
                 "STUB_SLEEP": str(delay)},
        )

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]


def test_granted_prints_bearer(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    result = broker.run()
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")
    assert broker.calls() == [REQUEST, RELEASE]
    assert (broker.state / "request").read_text() == "r1\n"


def test_pending_exits_75_and_records_the_request(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    result = broker.run(request="pending")
    assert (result.returncode, result.stdout) == (75, "")
    assert (broker.state / "request").read_text() == "r1\n"
    assert broker.calls() == [REQUEST]
    result = broker.run()
    assert broker.calls() == [REQUEST, STATUS]
    assert (result.returncode, result.stdout) == (75, "")
    assert (broker.state / "request").read_text() == "r1\n"


@pytest.mark.parametrize("status", ["read_failed", "unknown"])
def test_unreadable_saved_status_does_not_request_again(tmp_path: Path, status: str) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="pending").returncode == 75
    result = broker.run(status=status)
    assert broker.calls() == [REQUEST, STATUS]
    assert result.returncode != 0
    assert result.stdout == ""
    assert (broker.state / "request").read_text() == "r1\n"


@pytest.mark.parametrize("status", ["expired", "cancelled"])
def test_terminal_pending_request_can_be_replaced(tmp_path: Path, status: str) -> None:
    broker = Broker(tmp_path)
    assert broker.run("--request", request="pending").returncode == 75
    result = broker.run("--request", request="pending", status=status, request_id="r2")
    assert (result.returncode, result.stdout) == (75, "")
    assert broker.calls() == [REQUEST, STATUS, REQUEST]
    assert (broker.state / "request").read_text() == "r2\n"


def test_granted_after_waiting_prints_bearer(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="pending").returncode == 75
    result = broker.run(status="granted")
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")


def test_launcher_and_omp_use_one_grant_for_the_recorded_session(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run("--request", request="pending", check_session=True).returncode == 75
    result = broker.run(status="granted", check_session=True)
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")
    assert (tmp_path / "requested-session").read_text() == SESSION_ID
    assert (tmp_path / "broker-sessions").read_text().splitlines() == [SESSION_ID] * 4
    assert broker.calls() == [REQUEST, STATUS, REQUEST, RELEASE]


def test_unidentified_start_does_not_create_an_approval_card(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    result = broker.run("--request", current="")
    assert (result.returncode, result.stdout) == (0, "")
    assert not (tmp_path / "calls").exists()
    assert not broker.state.exists()


@pytest.mark.parametrize("approved", [False, True])
def test_header_waits_for_omp_id_without_asking_again(tmp_path: Path, approved: bool) -> None:
    broker = Broker(tmp_path)
    if approved:
        assert broker.run("--request", check_session=True).returncode == 0
    result = broker.run(current="", status="granted", check_session=approved)
    assert (result.returncode, result.stdout) == (75, "")
    if approved:
        assert broker.calls() == [REQUEST]
        assert (broker.state / "request").read_text() == "r1\n"
    else:
        assert not (tmp_path / "calls").exists()
        assert not broker.state.exists()


@pytest.mark.parametrize("nested_denied", [False, True])
def test_nested_session_cannot_block_the_parent_grant(tmp_path: Path, nested_denied: bool) -> None:
    broker = Broker(tmp_path)
    nested = "01a27c74-0000-7000-8000-00000000d1f8"
    assert broker.run("--request").returncode == 0
    assert broker.run("--request", current=nested, request="pending", status="granted", request_id="r2").returncode == 75
    if nested_denied:
        assert broker.run(current=nested, status="denied").returncode == 77
    before = len(broker.calls())

    result = broker.run(status="granted")

    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")
    assert broker.calls()[before:] == [STATUS, REQUEST, RELEASE]
    assert (broker.state / "request").read_text() == "r1\n"
    assert not (broker.state / "denied").exists()
    assert (broker.state_for(nested) / "denied").exists() == nested_denied


@pytest.mark.parametrize("session", ["../outside", "session\nother"])
def test_unsafe_session_id_never_reaches_the_broker(tmp_path: Path, session: str) -> None:
    broker = Broker(tmp_path)
    result = broker.run(current=session)
    assert (result.returncode, result.stdout) == (1, "")
    assert not (tmp_path / "calls").exists()
    assert not list(tmp_path.glob("slack-mcp-*"))


def test_denied_after_waiting_asks_no_more(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="pending").returncode == 75
    result = broker.run(status="denied")
    assert (result.returncode, result.stdout) == (77, "")
    assert (broker.state / "denied").is_file()
    assert broker.calls() == [REQUEST, STATUS]
    assert broker.run().returncode == 77
    assert broker.calls() == [REQUEST, STATUS]


def test_refused_at_once_asks_no_more(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    result = broker.run(request="denied")
    assert (result.returncode, result.stdout) == (77, "")
    assert (broker.state / "request").read_text() == "r2\n"
    assert (broker.state / "denied").is_file()
    assert broker.run().returncode == 77
    assert broker.calls() == [REQUEST]


def test_request_mode_never_releases(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    result = broker.run("--request", current="session")
    assert (result.returncode, result.stdout) == (0, "")
    assert broker.calls() == [REQUEST]


def test_state_dir_is_private(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run("--request").returncode == 0
    assert stat.S_IMODE(broker.state.stat().st_mode) == 0o700


def test_unknown_secret_is_asked_once_an_hour(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    for _ in range(3):
        result = broker.run(request="unknown")
        assert (result.returncode, result.stdout) == (1, "")
    assert broker.calls() == [REQUEST]
    assert broker.run("--request", request="unknown").returncode == 1
    assert broker.calls() == [REQUEST]
    marked = (broker.state / "unknown").stat().st_mtime
    os.utime(broker.state / "unknown", (marked - 3540, marked - 3540))
    assert broker.run().returncode == 1
    assert broker.calls() == [REQUEST]
    os.utime(broker.state / "unknown", (marked - 3601, marked - 3601))
    result = broker.run()
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")
    assert broker.calls() == [REQUEST, REQUEST, RELEASE]
    assert not (broker.state / "unknown").exists()
    assert [p.name for p in broker.state.iterdir() if p.name.startswith("request.err")] == []


def test_denial_after_an_unknown_refusal_clears_the_mark(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="unknown").returncode == 1
    marked = (broker.state / "unknown").stat().st_mtime - 3601
    os.utime(broker.state / "unknown", (marked, marked))
    assert broker.run(request="denied").returncode == 77
    assert not (broker.state / "unknown").exists()


def test_overlapping_calls_of_one_session_ask_once(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(broker.run, request="unknown", delay=1.0) for _ in range(2)]
        results = [run.result() for run in runs]
    assert [r.returncode for r in results] == [1, 1]
    assert broker.calls() == [REQUEST]
    assert (broker.state / "unknown").exists()


def test_a_failure_without_an_answer_keeps_the_mark(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="unknown").returncode == 1
    marked = (broker.state / "unknown").stat().st_mtime - 3601
    os.utime(broker.state / "unknown", (marked, marked))
    assert broker.run(request="transport").returncode == 1
    assert (broker.state / "unknown").exists()


def test_a_lock_left_by_a_dead_call_does_not_block_the_session(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    broker.state.mkdir(parents=True)
    (broker.state / "lock").write_text("")
    result = broker.run()
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")


def test_a_held_lock_makes_the_call_give_up_without_asking(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    broker.state.mkdir(parents=True)
    with (broker.state / "lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert broker.run(request="unknown").returncode == 1
    assert not (broker.root / "calls").exists()


def test_a_profiles_header_command_reads_slack_through_the_broker(tmp_path: Path) -> None:
    """An omp MCP profile names the header as `!slack-mcp-header`; omp runs the rest with sh, and
    the script is found on PATH."""
    command = "!slack-mcp-header"
    broker = Broker(tmp_path)
    result = subprocess.run(
        ["sh", "-c", command[1:]], capture_output=True, text=True, timeout=15,
        env={"HOME": str(tmp_path), "XDG_RUNTIME_DIR": str(tmp_path), "DOTFILES_DIR": str(broker.dotfiles),
             "PATH": f"{tmp_path}:{DOTFILES / 'scripts'}:{os.defpath}", "STUB_LOG": str(tmp_path / "calls"),
             "REQUEST_STATE": "granted", "STATUS_STATE": "pending", "OMP_SESSION_ID": SESSION_ID,
             "REQUEST_ID": "", "CHECK_SESSION": "0", "STUB_SLEEP": "0"},
    )
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")
    assert broker.calls() == [REQUEST, RELEASE]


def test_without_a_broker_url_no_header_and_no_broker_call(tmp_path: Path) -> None:
    """No overlay env.sh and no env.local: exit 1 before the broker is asked, and stderr says where
    the URL comes from."""
    broker = Broker(tmp_path)
    broker.dotfiles = overlay_checkout(tmp_path / "no-overlay", None)
    result = broker.run()
    assert (result.returncode, result.stdout) == (1, "")
    assert f"comes from the private overlay at {broker.dotfiles}/.secrets/dotfiles" in result.stderr
    assert not (broker.root / "calls").exists()
