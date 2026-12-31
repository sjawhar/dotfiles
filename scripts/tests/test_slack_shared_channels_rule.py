#!/usr/bin/env python3
"""omp/rules/slack-shared-channels.md stops a Slack direct message in each form an omp sends one.

omp 18 sends it as a write to xd://mcp__slack_send_message; omp 19 as the mcp__slack_send_message tool or the
eval global slack.send_message. A Mac keeps omp 18 until release 2, so the rule keeps both scopes. The test asks
the pinned omp's own `omp ttsr test` (OMP_TEST_BINARY, as the scripts-tests workflow sets it):

    OMP_TEST_BINARY="$(mise which omp)" PYTHONPATH=. uvx pytest scripts/tests/test_slack_shared_channels_rule.py
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

RULE = Path(__file__).resolve().parents[2] / "omp" / "rules" / "slack-shared-channels.md"
BINARY = os.environ.get("OMP_TEST_BINARY")
pytestmark = pytest.mark.skipif(not BINARY, reason="pinned omp required (OMP_TEST_BINARY)")

DM = '{"channel_id": "U0C27K7UMRP", "text": "hi"}'
CHANNEL = '{"channel_id": "C0C27K7UMRP", "text": "hi"}'
CASES = [
    ("omp 18 device write", ["--tool", "write", "--path", "xd://mcp__slack_send_message", DM], True),
    ("omp 18 device write, draft", ["--tool", "write", "--path", "xd://mcp__slack_send_message_draft", DM], True),
    ("omp 18 device write, schedule", ["--tool", "write", "--path", "xd://mcp__slack_schedule_message", DM], True),
    ("omp 19 MCP tool", ["--tool", "mcp__slack_send_message", DM], True),
    ("omp 19 eval global", ["--tool", "eval", 'await slack.send_message({ channel_id: "U0C27K7UMRP", text: "hi" })'], True),
    ("a shared channel", ["--tool", "write", "--path", "xd://mcp__slack_send_message", CHANNEL], False),
    ("a shared channel from eval", ["--tool", "eval", 'await slack.send_message({ channel_id: "C0C27K7UMRP", text: "hi" })'], False),
    ("a file that holds a user id", ["--tool", "write", "--path", "/tmp/notes.json", DM], False),
]


@pytest.mark.parametrize(("label", "args", "fires"), CASES, ids=[case[0] for case in CASES])
def test_the_rule_fires_on_a_direct_message_only(label: str, args: list[str], fires: bool) -> None:
    assert BINARY
    with tempfile.TemporaryDirectory() as home:
        (Path(home) / ".omp" / "agent").mkdir(parents=True)
        result = subprocess.run([BINARY, "ttsr", "test", "--rule", str(RULE), "--source", "tool", *args],
                                cwd=home, env={"HOME": home, "PATH": "/usr/bin:/bin", "NO_COLOR": "1"},
                                capture_output=True, text=True, timeout=60, check=False)
    said = result.stdout + result.stderr
    assert result.returncode == (0 if fires else 1), f"{label}: {said}"
    assert ("Triggered" in said) is fires, f"{label}: {said}"
