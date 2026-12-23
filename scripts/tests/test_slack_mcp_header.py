"""Exercise the Slack header command with a broker client stand-in."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts/slack-mcp-header"
REASON = "the slack MCP server of Sami's omp sessions (INFRA-9191 task 21)"
REQUEST = ["request", "SLACK_MCP", "--reason", REASON, "--json"]
STATUS = ["status", "r1", "--json"]
RELEASE = ["SLACK_MCP", "--reason", REASON, "--wait", "0s", "--", "sh", "-c",
           'printf "Bearer %s" "$SLACK_MCP"']


class Broker:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.state: Path = root / f"slack-mcp-{os.getuid()}"
        stub = root / "agent-secrets"
        _ = stub.write_text(f"#!{sys.executable}\n" + '''
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    print(json.dumps(args), file=log)
if args[0] == "status":
    state = os.environ["STATUS_STATE"]
    print(json.dumps({"state": "granted" if state == "read_failed" else state}))
    sys.exit(1 if state == "read_failed" else 0)
elif args[0] == "request":
    state = os.environ["REQUEST_STATE"]
    print(json.dumps({"request_id": "r2" if state == "denied" else "r1", "state": state}))
    sys.exit({"granted": 0, "pending": 75, "denied": 77}[state])
else:
    command = args[args.index("--") + 1:]
    os.environ["SLACK_MCP"] = "stub-token"
    os.execvp(command[0], command)
''', encoding="utf-8")
        stub.chmod(0o755)

    def run(self, *args: str, request: str = "granted", status: str = "pending") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=5,
            env={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root),
                 "DOTFILES_DIR": str(DOTFILES), "PATH": f"{self.root}:{os.defpath}",
                 "STUB_LOG": str(self.root / "calls"), "REQUEST_STATE": request, "STATUS_STATE": status},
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
    result = broker.run("--request", request="pending", status=status)
    assert (result.returncode, result.stdout) == (75, "")
    assert broker.calls() == [REQUEST, STATUS, REQUEST]


def test_granted_after_waiting_prints_bearer(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run(request="pending").returncode == 75
    result = broker.run(status="granted")
    assert (result.returncode, result.stdout) == (0, "Bearer stub-token")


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
    result = broker.run("--request")
    assert (result.returncode, result.stdout) == (0, "")
    assert broker.calls() == [REQUEST]


def test_state_dir_is_private(tmp_path: Path) -> None:
    broker = Broker(tmp_path)
    assert broker.run("--request").returncode == 0
    assert stat.S_IMODE(broker.state.stat().st_mode) == 0o700
