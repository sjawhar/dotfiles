"""Run the probe CLI against a loopback Slack fixture and a real header-command child."""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Thread
from time import sleep
from typing import Protocol, cast, final, override
from urllib.request import OpenerDirector, build_opener

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "slack-mcp-probe"
MCP = "/mcp"
AUTH = "/api/auth.test"
TOKEN = "stub-broker"
FINGERPRINT = hashlib.sha256(TOKEN.encode()).hexdigest()[:12]


class Probe(Protocol):
    MCP_URL: str
    AUTH_URL: str
    OPENER: OpenerDirector
    HTTP_TIMEOUT: float

    def main(self) -> int: ...


@dataclass
class Call:
    path: str
    request: dict[str, object]
    headers: dict[str, str]


class Slack:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root: Path = root
        self.monkeypatch: pytest.MonkeyPatch = monkeypatch
        self.calls: list[Call] = []
        self.scenario: str = "sse"
        scripts = root / "scripts"
        scripts.mkdir()
        header = scripts / "slack-mcp-header"
        _ = header.write_text('''#!/bin/sh
printf '%s\\n' called >> "$HOME/header-calls"
[ "$HEADER_EXIT" = 0 ] || { printf stub-token >&2; exit "$HEADER_EXIT"; }
printf 'Bearer stub-broker'
''', encoding="utf-8")
        header.chmod(0o755)
        loader = SourceFileLoader("slack_mcp_probe", str(SCRIPT))
        spec = spec_from_loader(loader.name, loader)
        assert spec is not None
        module = module_from_spec(spec)
        loader.exec_module(module)
        self.probe: Probe = cast(Probe, cast(object, module))

    def handler(self) -> type[BaseHTTPRequestHandler]:
        slack = self

        @final
        class Handler(BaseHTTPRequestHandler):
            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                slack.calls.append(Call(self.path, {}, dict(self.headers.items())))
                self.send_error(500)

            def do_POST(self) -> None:
                scenario = slack.scenario
                request = cast(dict[str, object], json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                headers = {name.lower(): value for name, value in self.headers.items()}
                slack.calls.append(Call(self.path, request, headers))
                method = request.get("method")
                body = ""
                content_type = "application/json"
                extra: dict[str, str] = {}
                status = 200
                if method == "initialize" and scenario == "no_http":
                    self.close_connection = True
                    return
                if method == "initialize" and scenario == "bad_initialize":
                    body = "{"
                elif method == "initialize" and scenario == "redirect":
                    status = 302
                    extra["Location"] = "/must-not-follow"
                elif ("authorization" not in headers and scenario != "only_auth_401") or scenario == "unauthorized":
                    status = 401
                    body = '{"error":"unauthorized"}'
                elif method in ("initialize", "tools/call"):
                    if method == "initialize":
                        extra["mCp-SeSsIoN-iD"] = "test-session"
                        result: dict[str, object] = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                                                     "serverInfo": {"name": "slack", "version": "1"}}
                    else:
                        user = "U0DIFFERENT" if scenario in ("mismatch", "wrong_user", "wrapped_mismatch") else "U0C27K7UMRP"
                        text = f"Name: Test\nUser ID: {user}\nTeam: Test"
                        if scenario == "wrapped_error":
                            # An error object that quotes the expected ID is not a profile (Sol's review).
                            text = json.dumps({"error": "profile unavailable", "result": f"Profile lookup failed\n{text}"})
                        elif scenario == "wrapped_twice":
                            # Two "result" members, a wrong ID first: json.loads alone would keep the last (Sol's review).
                            wrong, right = json.dumps(text.replace(user, "U0DIFFERENT")), json.dumps(text)
                            text = f'{{"result": {wrong}, "result": {right}}}'
                        elif scenario.startswith("wrapped"):
                            # Slack MCP's text block since 2026-12-24 20:12Z: the profile as a JSON object's result.
                            text = json.dumps({"result": text})
                        result = {"content": [{"type": "text", "text": text}], "isError": scenario == "tool_error"}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})
                    if scenario != "json":
                        content_type = "text/event-stream"
                        first, rest = body.split(",", 1)
                        body = (': heartbeat\r\n\r\nevent: message\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
                                f"event: message\r\ndata: {first},\r\ndata: {rest}\r\n\r\n")
                elif method == "notifications/initialized":
                    status = 400 if scenario == "notification_error" else 202
                elif self.path == AUTH:
                    user = "U0DIFFERENT" if scenario == "wrong_user" else "U0C27K7UMRP"
                    team = "T0OTHER" if scenario == "wrong_team" else "T09GS3LJ8PP"
                    status = 401 if scenario == "only_auth_401" else 200
                    body = json.dumps({"ok": True, "user_id": user, "team_id": team}
                                      if scenario != "auth_error" else {"ok": False, "error": "invalid_auth"})
                else:
                    self.send_error(500)
                    return
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for name, value in extra.items():
                    self.send_header(name, value)
                self.end_headers()
                if scenario != "trickle" or method != "initialize":
                    _ = self.wfile.write(data)
                    return
                chunk = len(data) // 10
                try:
                    for at in range(0, len(data), chunk):
                        _ = self.wfile.write(data[at:at + chunk])
                        sleep(0.06)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler

    def run(self, chain: str, *, scenario: str = "sse", header_exit: int = 0) -> subprocess.CompletedProcess[str]:
        self.scenario = scenario
        argv = [str(SCRIPT), "--chain", chain]
        self.monkeypatch.setattr(sys, "argv", argv)
        self.monkeypatch.setenv("HOME", str(self.root))
        self.monkeypatch.setenv("DOTFILES_DIR", str(self.root))
        self.monkeypatch.setenv("HEADER_EXIT", str(header_exit))
        self.monkeypatch.setenv("no_proxy", "127.0.0.1")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = self.probe.main()
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())


@pytest.fixture
def slack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Slack]:
    fixture = Slack(tmp_path, monkeypatch)
    with ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler()) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        fixture.probe.MCP_URL = base + MCP
        fixture.probe.AUTH_URL = base + AUTH
        service = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        service.start()
        try:
            yield fixture
        finally:
            server.shutdown()
            service.join()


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


@pytest.mark.parametrize("scenario", ["sse", "json", "unauthorized", "wrapped"])
def test_probe_broker_reads_user_and_team(slack: Slack, scenario: str) -> None:
    result = slack.run("broker", scenario=scenario)
    assert_line(result, error="http_401" if scenario == "unauthorized" else "-")
    assert (slack.root / "header-calls").read_text() == "called\n"
    calls = slack.calls
    assert [call.path for call in calls] == ([MCP] if scenario == "unauthorized" else [MCP, MCP, MCP, AUTH])
    requests = [call.request for call in calls if call.path == MCP]
    assert [request["method"] for request in requests] == (
        ["initialize"] if scenario == "unauthorized" else ["initialize", "notifications/initialized", "tools/call"]
    )
    assert "mcp-session-id" not in calls[0].headers
    assert all(call.headers.get("authorization") == f"Bearer {TOKEN}" for call in calls)
    if scenario != "unauthorized":
        assert requests[2]["params"] == {"name": "slack_read_user_profile", "arguments": {}}
        assert "id" not in requests[1]
        for call in calls[1:3]:
            assert call.headers["mcp-session-id"] == "test-session"
            assert call.headers["mcp-protocol-version"] == "2025-03-26"
        assert "mcp-session-id" not in calls[3].headers


@pytest.mark.parametrize(("scenario", "error"), [
    ("sse", "http_401"), ("only_auth_401", "unexpected_initialize_success"),
    ("bad_initialize", "invalid_response"), ("no_http", "invalid_http"),
])
def test_probe_without_header_only_checks_initialize(slack: Slack, scenario: str, error: str) -> None:
    assert_line(slack.run("none", scenario=scenario), chain="none", error=error)
    assert not (slack.root / "header-calls").exists()
    [call] = slack.calls
    assert call.path == MCP
    assert call.request["method"] == "initialize"
    assert "authorization" not in call.headers


def test_probe_bounds_a_response_that_keeps_sending_data(slack: Slack) -> None:
    slack.probe.HTTP_TIMEOUT = 0.25
    assert_line(slack.run("broker", scenario="trickle"), error="http_transport")
    assert [call.path for call in slack.calls] == [MCP]


def test_probe_does_not_forward_bearer_on_redirect(slack: Slack) -> None:
    with slack.monkeypatch.context() as control:
        control.setattr(slack.probe, "OPENER", build_opener())
        assert_line(slack.run("broker", scenario="redirect"), error="http_500")
    assert [call.path for call in slack.calls] == [MCP, "/must-not-follow"]
    slack.calls.clear()
    assert_line(slack.run("broker", scenario="redirect"), error="http_302")
    assert [call.path for call in slack.calls] == [MCP]


def test_probe_refuses_another_chain(slack: Slack) -> None:
    result = slack.run("box")
    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert slack.calls == []
    assert not (slack.root / "header-calls").exists()


@pytest.mark.parametrize(("chain", "scenario", "header_exit"), [
    ("broker", "sse", 0), ("broker", "json", 0), ("broker", "unauthorized", 0),
    ("none", "sse", 0), ("box", "sse", 0), ("broker", "sse", 75),
])
def test_probe_prints_no_token(slack: Slack, chain: str, scenario: str, header_exit: int) -> None:
    result = slack.run(chain, scenario=scenario, header_exit=header_exit)
    assert result.stdout or "usage:" in result.stderr
    assert TOKEN not in result.stdout + result.stderr
    assert "stub-token" not in result.stdout + result.stderr


def test_probe_does_not_call_slack_when_header_fails(slack: Slack) -> None:
    assert_line(slack.run("broker", header_exit=75), error="header_75")
    assert slack.calls == []


@pytest.mark.parametrize(("scenario", "error", "call_count"), [
    ("mismatch", "profile_user_mismatch", 4), ("wrapped_mismatch", "profile_user_mismatch", 4),
    ("wrapped_error", "profile_user_mismatch", 4), ("wrapped_twice", "profile_user_mismatch", 4),
    ("auth_error", "invalid_auth", 4),
    ("wrong_user", "unexpected_user_id", 4), ("wrong_team", "unexpected_team_id", 4),
    ("tool_error", "profile_error", 3), ("notification_error", "http_400", 2),
])
def test_probe_requires_both_checks(slack: Slack, scenario: str, error: str, call_count: int) -> None:
    assert_line(slack.run("broker", scenario=scenario), error=error)
    assert len(slack.calls) == call_count
