#!/usr/bin/env python3
"""omp/rules/slack-shared-channels.md and slack-shared-channels-code.md stop a Slack direct message in each form an
omp sends one, and only a send.

omp 19 sends it as the mcp__slack_send_message tool, whose arguments are the JSON payload, or as the eval global
slack.send_message. In eval code a read of a direct message (slack.read_channel({"channel_id": "D..."})) has the same
JSON, so eval gets only the send pattern, which must find the channel as the send call's own argument, outside quoted
strings (escaped quotes in them included) and past at most two levels of nested calls. Two limits of a regular
expression remain: a third level before the channel hides it ("a send after three nested calls"), and in JSON arguments
a single-quoted string ends at an escaped quote ("... single-quoted text escapes a quote, as JSON arguments"). The test
asks the pinned omp's own `omp ttsr test` (OMP_TEST_BINARY, as the scripts-tests workflow sets it):

    OMP_TEST_BINARY="$(mise which omp)" PYTHONPATH=. uvx pytest scripts/tests/test_slack_shared_channels_rule.py
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

RULES = Path(__file__).resolve().parents[2] / "omp" / "rules"
TOOL_RULE, CODE_RULE = "slack-shared-channels", "slack-shared-channels-code"
BINARY = os.environ.get("OMP_TEST_BINARY")
pytestmark = pytest.mark.skipif(not BINARY, reason="pinned omp required (OMP_TEST_BINARY)")

DM = '{"channel_id": "U0C27K7UMRP", "text": "hi"}'
CHANNEL = '{"channel_id": "C0C27K7UMRP", "text": "hi"}'
PY_SEND = 'await slack.send_message({"channel_id": "D0C27K7UMRP", "text": "hi"})'
PY_READ = 'await slack.read_channel({"channel_id": "D0C27K7UMRP"})'
PY_SHARED = 'await slack.send_message({"channel_id": "C0C27K7UMRP", "text": "hi"})'
PY_QUOTED = f'await slack.send_message({json.dumps({"channel_id": "C0C27K7UMRP", "text": DM})})'
PY_AFTER_QUOTED = f'await slack.send_message({json.dumps({"text": DM, "channel_id": "D0C27K7UMRP"})})'
PY_ESCAPED = "await slack.send_message({'channel_id': 'C0C27K7UMRP', 'text': 'it\\'s channel_id: D0C27K7UMRP'})"


def cell(code: str) -> str:
    """An eval call's arguments as JSON, the other form a matcher can be given."""
    return json.dumps({"language": "py", "code": code})


CASES = [
    ("omp 19 MCP tool", ["--tool", "mcp__slack_send_message", DM], {TOOL_RULE}),
    ("omp 19 MCP draft", ["--tool", "mcp__slack_send_message_draft", DM], {TOOL_RULE}),
    ("omp 19 MCP schedule", ["--tool", "mcp__slack_schedule_message", DM], {TOOL_RULE}),
    ("a shared channel", ["--tool", "mcp__slack_send_message", CHANNEL], set()),
    ("an MCP read of a direct message", ["--tool", "mcp__slack_read_channel", DM], set()),
    ("omp 19 eval global", ["--tool", "eval", 'await slack.send_message({ channel_id: "U0C27K7UMRP", text: "hi" })'],
     {CODE_RULE}),
    ("a shared channel from eval", ["--tool", "eval", 'await slack.send_message({ channel_id: "C0C27K7UMRP", text: "hi" })'],
     set()),
    ("a Python eval send", ["--tool", "eval", PY_SEND], {CODE_RULE}),
    ("a Python eval send as JSON arguments", ["--tool", "eval", cell(PY_SEND)], {CODE_RULE}),
    ("a send over several lines",
     ["--tool", "eval", 'await slack.send_message(\n    {"text": "hi",\n     "channel_id": "D0C27K7UMRP"},\n)'], {CODE_RULE}),
    ("a send whose text has parentheses before the channel",
     ["--tool", "eval", 'await slack.send_message({"text": "done (see PR)", "channel_id": "U0C27K7UMRP"})'], {CODE_RULE}),
    ("a send to a channel whose text is a direct message's channel_id",
     ["--tool", "eval", 'await slack.send_message({"channel_id": "C0C27K7UMRP", "text": "channel_id: D0C27K7UMRP"})'],
     set()),
    ("a send to a channel whose text quotes a direct message's JSON", ["--tool", "eval", PY_QUOTED], set()),
    ("a send after a quoted JSON text, as JSON arguments", ["--tool", "eval", cell(PY_AFTER_QUOTED)], {CODE_RULE}),
    ("a send to a channel whose single-quoted text escapes a quote", ["--tool", "eval", PY_ESCAPED], set()),
    ("a send after two nested calls",
     ["--tool", "eval", 'await slack.send_message({"text": str(str("hi")), "channel_id": "D0C27K7UMRP"})'], {CODE_RULE}),
    ("a comment that names a send, then a direct message id",
     ["--tool", "eval", '# then slack.send_message\nchannel_id = "D0C27K7UMRP"'], set()),
    ("a send whose text has & before the channel",
     ["--tool", "eval", 'await slack.send_message({"text": "a & b", "channel_id": "U0C27K7UMRP"})'], {CODE_RULE}),
    # A limit of the pattern, not the wanted answer: it matches two levels of nested calls, so a third hides the channel.
    ("a send after three nested calls",
     ["--tool", "eval", 'await slack.send_message({"text": str(str(str("hi"))), "channel_id": "D0C27K7UMRP"})'], set()),
    # A limit too: JSON writes a Python \' as \\', which reads as an escaped backslash and then the string's end.
    ("a send to a channel whose single-quoted text escapes a quote, as JSON arguments",
     ["--tool", "eval", cell(PY_ESCAPED)], {CODE_RULE}),
    ("a Python eval read of a direct message", ["--tool", "eval", PY_READ], set()),
    ("a Python eval read as JSON arguments", ["--tool", "eval", cell(PY_READ)], set()),
    ("a read after a comment that names a send", ["--tool", "eval", f"# then slack.send_message\n{PY_READ}"], set()),
    ("a send to a channel, then a read of a direct message", ["--tool", "eval", f"{PY_SHARED}\n{PY_READ}"], set()),
    ("a bash command that quotes a send", ["--tool", "bash", f"omp ttsr test '{PY_SEND}'"], set()),
    ("a file that holds a user id", ["--tool", "write", "--path", "/tmp/notes.json", DM], set()),
]


def triggered(rule: str, args: list[str]) -> bool:
    """Whether RULE fires on ARGS, in an `omp ttsr test` that evaluated RULE and no other rule."""
    assert BINARY
    with tempfile.TemporaryDirectory() as home:
        (Path(home) / ".omp" / "agent").mkdir(parents=True)
        result = subprocess.run([BINARY, "ttsr", "test", "--json", "--rule", str(RULES / f"{rule}.md"), "--source", "tool",
                                 *args], cwd=home, env={"HOME": home, "PATH": "/usr/bin:/bin", "NO_COLOR": "1"},
                                capture_output=True, text=True, timeout=60, check=True)
    report = json.loads(result.stdout)
    names = [match["name"] for match in report["triggered"]]
    assert report["evaluated"] == 1 and names in ([], [rule]), result.stdout
    return bool(names)


@pytest.mark.parametrize(("label", "args", "fired"), CASES, ids=[case[0] for case in CASES])
def test_each_rule_fires_on_a_direct_message_send_only(label: str, args: list[str], fired: set[str]) -> None:
    assert {rule for rule in (TOOL_RULE, CODE_RULE) if triggered(rule, args)} == fired, label
