"""Run github-read against recording broker and HTTP clients, with no live credentials."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "github-read"
TOKEN = "fake-github-reader-token"
REASON = "INFRA-4748: the Actions access level of theorem-labs/agent-infra"
API_PATH = "repos/theorem-labs/agent-infra/actions/permissions/access"

AGENT_SECRETS = r"""#!/usr/bin/python3 -I
import json
import os
import sys
from pathlib import Path

log = Path(os.environ["LOG"])
(log / "broker.json").write_text(json.dumps({"argv": sys.argv[1:], "url": os.environ.get("AGENT_SECRETS_URL")}))
if os.environ.get("BROKER_EXIT"):
    sys.exit(int(os.environ["BROKER_EXIT"]))
command = sys.argv[sys.argv.index("--") + 1:]
os.environ[sys.argv[1]] = os.environ["FAKE_TOKEN"]
os.execvp(command[0], command)
"""
CURL = r"""#!/usr/bin/python3 -I
import json
import os
import sys
from pathlib import Path

(Path(os.environ["LOG"]) / "curl.json").write_text(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}))
print('{"access_level":"organization"}')
sys.exit(int(os.environ.get("CURL_EXIT", "0")))
"""


@pytest.fixture
def reader(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    log = tmp_path / "log"
    home = tmp_path / "home"
    for directory in (bin_dir, log, home):
        directory.mkdir()
    for name, text in (("agent-secrets", AGENT_SECRETS), ("curl", CURL)):
        command = bin_dir / name
        command.write_text(text)
        command.chmod(0o755)

    def run(*args: str, reason: str | None = REASON, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "DOTFILES_DIR": str(DOTFILES),
            "LOG": str(log),
            "FAKE_TOKEN": TOKEN,
        }
        if reason is not None:
            env["GITHUB_READ_REASON"] = reason
        env.update(extra)
        # bash reports a missing script as a failed invocation, so the initial red run fails
        # assertions instead of raising FileNotFoundError before they can check the result.
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=10)

    return run, log


def test_reads_settings_with_the_profile_target_and_reason(reader):
    run, log = reader
    result = run("theorem-labs", API_PATH)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"access_level": "organization"}
    broker = json.loads((log / "broker.json").read_text())
    argv = broker["argv"]
    assert argv[:argv.index("--")] == ["GITHUB_ADMIN_READ", "--reason", REASON, "--target", "theorem-labs"]
    assert broker["url"] == (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].strip()
    request = json.loads((log / "curl.json").read_text())
    assert request["argv"] == ["-q", "-fsS", "--globoff", "--request", "GET", "-H", "@-", f"https://api.github.com/{API_PATH}"]
    assert request["stdin"] == f"Authorization: Bearer {TOKEN}\n"
    assert TOKEN not in json.dumps(argv) + json.dumps(request["argv"]) + result.stdout + result.stderr


def test_keeps_a_callers_broker_url(reader):
    run, log = reader
    result = run("theorem-labs", API_PATH, AGENT_SECRETS_URL="https://broker.example.test")
    assert result.returncode == 0, result.stderr
    assert json.loads((log / "broker.json").read_text())["url"] == "https://broker.example.test"


@pytest.mark.parametrize("reason", [None, ""])
def test_no_reason_exits_2_before_any_broker_call(reader, reason):
    run, log = reader
    result = run("theorem-labs", API_PATH, reason=reason)
    assert result.returncode == 2, result.stderr
    assert "GITHUB_READ_REASON" in result.stderr
    assert list(log.iterdir()) == []


@pytest.mark.parametrize("args", [
    (), ("theorem-labs",), ("theorem-labs", ""),
    ("theorem-labs", "-X", "POST", API_PATH),
    ("theorem-labs", API_PATH, "-X", "POST"),
    ("theorem-labs", "--method=POST"), ("theorem-labs", "-XPOST"),
    ("-X", "POST"), ("theorem-labs", API_PATH, "GET"),
])
def test_invalid_arguments_exit_2_before_any_broker_call(reader, args):
    run, log = reader
    result = run(*args)
    assert result.returncode == 2, result.stderr
    assert list(log.iterdir()) == []


def test_help_asks_nothing(reader):
    run, log = reader
    result = run("--help", reason=None)
    assert result.returncode == 0, result.stderr
    assert "GITHUB_READ_REASON" in result.stdout
    assert list(log.iterdir()) == []


@pytest.mark.parametrize("status", [1, 75, 77])
def test_a_refused_or_pending_broker_release_sends_no_http_request(reader, status):
    run, log = reader
    result = run("theorem-labs", API_PATH, BROKER_EXIT=str(status))
    assert result.returncode == status, result.stderr
    assert (log / "broker.json").exists()
    assert not (log / "curl.json").exists()


def test_returns_the_http_clients_failure(reader):
    run, _ = reader
    result = run("theorem-labs", API_PATH, CURL_EXIT="22")
    assert result.returncode == 22, result.stderr
