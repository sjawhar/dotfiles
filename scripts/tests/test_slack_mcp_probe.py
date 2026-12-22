"""Exercise the probe CLI at its header-command and HTTP boundaries."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "slack-mcp-probe"
MCP = "https://mcp.slack.com/mcp"
AUTH = "https://slack.com/api/auth.test"
TOKEN = "stub-broker"
FINGERPRINT = hashlib.sha256(TOKEN.encode()).hexdigest()[:12]


class Slack:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        scripts = root / "scripts"
        scripts.mkdir()
        header = scripts / "slack-mcp-header"
        _ = header.write_text('''#!/bin/sh
printf '%s\\n' called >> "$HOME/header-calls"
[ "$HEADER_EXIT" = 0 ] || { printf stub-token >&2; exit "$HEADER_EXIT"; }
printf 'Bearer stub-broker'
''', encoding="utf-8")
        header.chmod(0o755)
        curl = root / "curl"
        _ = curl.write_text(f"#!{sys.executable}\n" + '''
import json
import os
import sys

args = sys.argv[1:]
config = sys.stdin.read()
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    print(json.dumps([args, config]), file=log)
scenario = os.environ["SLACK_SCENARIO"]
request = json.loads(args[args.index("--data-binary") + 1]) if "--data-binary" in args else {}
method = request.get("method")
format = "application/json"
headers = []
status = 200
body = ""
if method == "initialize" and scenario == "no_http":
    sys.exit(0)
if method == "initialize" and scenario == "bad_initialize":
    sys.stdout.write("HTTP/2 200\\r\\nContent-Type: application/json\\r\\n\\r\\n{")
    sys.exit(0)
if ("Authorization:" not in config and scenario != "only_auth_401") or scenario == "unauthorized":
    status = 401
    body = '{"error":"unauthorized"}'
elif method == "initialize":
    headers.append("mCp-SeSsIoN-iD: test-session")
    result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
              "serverInfo": {"name": "slack", "version": "1"}}
elif method == "notifications/initialized":
    status = 400 if scenario == "notification_error" else 202
elif method == "tools/call":
    user = "U0DIFFERENT" if scenario in ("mismatch", "wrong_user") else "U0C27K7UMRP"
    result = {"content": [{"type": "text", "text": f"Name: Test\\nUser ID: {user}\\nTeam: Test"}],
              "isError": scenario == "tool_error"}
elif args[-1] == "https://slack.com/api/auth.test":
    user = "U0DIFFERENT" if scenario == "wrong_user" else "U0C27K7UMRP"
    team = "T0OTHER" if scenario == "wrong_team" else "T09GS3LJ8PP"
    if scenario == "only_auth_401":
        status = 401
    body = json.dumps({"ok": True, "user_id": user, "team_id": team}
                      if scenario != "auth_error" else {"ok": False, "error": "invalid_auth"})
else:
    sys.exit(99)
if status == 200 and method in ("initialize", "tools/call"):
    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})
    if scenario != "json":
        format = "text/event-stream"
        first, rest = body.split(",", 1)
        body = (': heartbeat\\r\\n\\r\\nevent: message\\r\\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\\r\\n\\r\\n'
                f'event: message\\r\\ndata: {first},\\r\\ndata: {rest}\\r\\n\\r\\n')
headers.append(f"Content-Type: {format}")
sys.stdout.write("\\r\\n".join([f"HTTP/2 {status}", *headers, "", ""]) + body)
''', encoding="utf-8")
        curl.chmod(0o755)

    def run(self, chain: str, *, scenario: str = "sse", header_exit: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(SCRIPT), "--chain", chain], capture_output=True, text=True, timeout=5,
            env={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root), "DOTFILES_DIR": str(self.root),
                 "PATH": f"{self.root}:{os.defpath}", "STUB_LOG": str(self.root / "calls"),
                 "SLACK_SCENARIO": scenario, "HEADER_EXIT": str(header_exit)},
        )

    def calls(self) -> list[tuple[list[str], str]]:
        path = self.root / "calls"
        if not path.exists():
            return []
        return [cast(tuple[list[str], str], tuple(cast(list[list[str] | str], json.loads(line))))
                for line in path.read_text().splitlines()]


def assert_line(result: subprocess.CompletedProcess[str], *, chain: str = "broker", error: str = "-") -> None:
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", result.stdout)
    if error == "-":
        assert result.returncode == 0
        assert result.stdout.split(" ", 1)[1] == (
            f"chain={chain} ok=true user=U0C27K7UMRP team=T09GS3LJ8PP token={FINGERPRINT} error=-\n"
        )
    else:
        assert result.returncode != 0
        fingerprint = FINGERPRINT if chain == "broker" and not error.startswith("header_") else "-"
        assert result.stdout.split(" ", 1)[1] == (
            f"chain={chain} ok=false user=- team=- token={fingerprint} error={error}\n"
        )


@pytest.mark.parametrize("scenario", ["sse", "json", "unauthorized"])
def test_probe_broker_reads_user_and_team(tmp_path: Path, scenario: str) -> None:
    slack = Slack(tmp_path)
    result = slack.run("broker", scenario=scenario)
    assert_line(result, error="http_401" if scenario == "unauthorized" else "-")
    assert (tmp_path / "header-calls").read_text() == "called\n"
    calls = slack.calls()
    assert [args[-1] for args, _ in calls] == ([MCP] if scenario == "unauthorized" else [MCP, MCP, MCP, AUTH])
    requests = [cast(dict[str, object], json.loads(args[args.index("--data-binary") + 1]))
                for args, _ in calls if args[-1] == MCP]
    assert [request["method"] for request in requests] == (
        ["initialize"] if scenario == "unauthorized" else ["initialize", "notifications/initialized", "tools/call"]
    )
    assert "Mcp-Session-Id:" not in calls[0][1]
    for args, config in calls:
        assert args[0] == "-q"
        assert args[args.index("-K") + 1] == "-"
        assert all(TOKEN not in arg for arg in args)
        assert f"Authorization: Bearer {TOKEN}" in config
    if scenario != "unauthorized":
        assert requests[2]["params"] == {"name": "slack_read_user_profile", "arguments": {}}
        assert "id" not in requests[1]
        for _, config in calls[1:3]:
            assert "Mcp-Session-Id: test-session" in config
            assert "MCP-Protocol-Version: 2025-03-26" in config
        assert "Mcp-Session-Id:" not in calls[3][1]


@pytest.mark.parametrize(("scenario", "error"), [
    ("sse", "http_401"), ("only_auth_401", "unexpected_initialize_success"),
    ("bad_initialize", "invalid_response"), ("no_http", "invalid_http"),
])
def test_probe_without_header_only_checks_initialize(tmp_path: Path, scenario: str, error: str) -> None:
    slack = Slack(tmp_path)
    assert_line(slack.run("none", scenario=scenario), chain="none", error=error)
    assert not (tmp_path / "header-calls").exists()
    [(args, config)] = slack.calls()
    assert args[-1] == MCP
    request = cast(dict[str, object], json.loads(args[args.index("--data-binary") + 1]))
    assert request["method"] == "initialize"
    assert "Authorization" not in config
    assert not any("Authorization" in arg for arg in args)


def test_probe_refuses_another_chain(tmp_path: Path) -> None:
    slack = Slack(tmp_path)
    result = slack.run("box")
    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert slack.calls() == []
    assert not (tmp_path / "header-calls").exists()


@pytest.mark.parametrize(("chain", "scenario", "header_exit"), [
    ("broker", "sse", 0), ("broker", "json", 0), ("broker", "unauthorized", 0),
    ("none", "sse", 0), ("box", "sse", 0), ("broker", "sse", 75),
])
def test_probe_prints_no_token(tmp_path: Path, chain: str, scenario: str, header_exit: int) -> None:
    result = Slack(tmp_path).run(chain, scenario=scenario, header_exit=header_exit)
    assert result.stdout or "usage:" in result.stderr
    assert TOKEN not in result.stdout + result.stderr
    assert "stub-token" not in result.stdout + result.stderr


def test_probe_does_not_call_slack_when_header_fails(tmp_path: Path) -> None:
    slack = Slack(tmp_path)
    assert_line(slack.run("broker", header_exit=75), error="header_75")
    assert slack.calls() == []


@pytest.mark.parametrize(("scenario", "error", "call_count"), [
    ("mismatch", "profile_user_mismatch", 4), ("auth_error", "invalid_auth", 4),
    ("wrong_user", "unexpected_user_id", 4), ("wrong_team", "unexpected_team_id", 4),
    ("tool_error", "profile_error", 3), ("notification_error", "http_400", 2),
])
def test_probe_requires_both_checks(tmp_path: Path, scenario: str, error: str, call_count: int) -> None:
    slack = Slack(tmp_path)
    assert_line(slack.run("broker", scenario=scenario), error=error)
    assert len(slack.calls()) == call_count
