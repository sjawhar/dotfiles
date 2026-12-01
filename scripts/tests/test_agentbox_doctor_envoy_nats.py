#!/usr/bin/env python3
"""Doctor reports the Envoy NATS credential and the first broker route gap.

Source agentbox and run its box-side check against a temporary envoy.json in a
shell with only the environment each case supplies. No box or broker is needed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
BROKER_URL = "https://broker.example"
METADATA_ROUTE = {
    "AGENT_SECRETS_URL": BROKER_URL,
    "AGENT_SECRETS_MACHINE_IDENTITY": "metadata",
    "AGENT_SECRETS_MACHINE_AUDIENCE": "agent-secrets-vm",
}


def run_check(file: Path, envoy: dict[str, str], **route: str) -> str:
    _ = file.write_text(json.dumps({"envoy": envoy}), encoding="utf-8")
    env = {"HOME": str(file.parent), "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(DOTFILES), **route}
    script = (
        f'source "{AGENTBOX}"\n'
        'ok() { echo "ok   $*"; }; fail() { echo "FAIL $*"; }\n'
        'eval "$ENVOY_NATS_CHECK"\n'
        'check_envoy_nats "$1"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(file)],
        env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout + result.stderr


def test_case_1_broker_with_metadata_route(tmp_path: Path) -> None:
    out = run_check(tmp_path / "envoy.json", {"natsAuth": "broker"}, **METADATA_ROUTE)
    assert any(line.startswith("ok   ") and "present their broker token" in line for line in out.splitlines()), out
    assert "FAIL" not in out
    assert "connects without a credential" not in out


def test_case_2_broker_without_machine_identity(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"natsAuth": "broker"}, AGENT_SECRETS_URL=BROKER_URL)
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_MACHINE_IDENTITY" in out
    assert "present their broker token" not in out


def test_case_3_broker_without_metadata_audience(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"natsAuth": "broker"},
        AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="metadata",
    )
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_MACHINE_AUDIENCE" in out
    assert "present their broker token" not in out


def test_case_4_broker_conflicts_with_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"natsAuth": "broker", "natsSeed": "test-seed"})
    assert f"FAIL envoy.natsAuth in {file} is broker, and envoy.natsSeed in {file}" in out


def test_case_5_invalid_file_auth_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"natsAuth": "brokr"})
    assert f"FAIL envoy.natsAuth in {file} is neither broker nor none" in out
    assert "brokr" not in out
    assert f"FAIL envoy.natsAuth in {file} is neither broker nor none" in run_check(file, {"natsAuth": ""})


def test_case_6_env_auth_overrides_file_auth(tmp_path: Path) -> None:
    out = run_check(tmp_path / "envoy.json", {"natsAuth": "none"}, NATS_AUTH="broker", **METADATA_ROUTE)
    assert any(
        line.startswith("ok   ") and "present their broker token" in line and "NATS_AUTH is broker" in line
        for line in out.splitlines()
    ), out


def test_case_7_none_or_absent_auth_keeps_no_seed_note(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    note = f"note box: {file} names no natsSeed (envoy connects without a credential)\n"
    assert run_check(file, {"natsAuth": "none"}) == note
    assert run_check(file, {}) == note


def test_a_blank_broker_url_is_missing(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"natsAuth": "broker"}, AGENT_SECRETS_URL=" \t\n\u00a0\ufeff")
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_URL" in out


def test_an_unknown_identity_kind_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"natsAuth": "broker"},
        AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="unlisted-opaque-marker",
    )
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_MACHINE_IDENTITY" in out
    assert all(part not in out for part in ("unlisted", "opaque", "marker"))


def test_pool_names_its_first_missing_variable(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"natsAuth": "broker"},
        AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="pool",
        AGENT_SECRETS_MACHINE_TOKEN_FILE="/test/token", AGENT_SECRETS_MACHINE_AUDIENCE="agent-secrets-vm",
    )
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_POOL_AUDIENCE" in out
    assert "AGENT_SECRETS_POOL_ACCOUNT" not in out


def test_an_invalid_NATS_AUTH_is_not_printed(tmp_path: Path) -> None:
    out = run_check(tmp_path / "envoy.json", {"natsAuth": "broker"}, NATS_AUTH="invalid-auth-marker", **METADATA_ROUTE)
    assert "FAIL NATS_AUTH is neither broker nor none" in out
    assert "invalid-auth-marker" not in out


# The plugin's natsCredential takes a seed from NATS_NKEY_SEED_FILE or NATS_NKEY_SEED before the
# file's envoy.natsSeed, and an envoy.natsSeed that is present but "" is still a seed
# (section.natsSeed !== undefined): beside broker each is refused, naming both settings
# (cybermonklabs/legion 3f98b94d, packages/envoy-client/src/envoy-settings.ts, natsSeed and
# natsCredential). The doctor must not report the broker token for either.
def test_broker_beside_an_empty_natsSeed_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"natsAuth": "broker", "natsSeed": ""}, **METADATA_ROUTE)
    assert f"FAIL envoy.natsAuth in {file} is broker, and envoy.natsSeed in {file}" in out, out
    assert "present their broker token" not in out


def test_broker_beside_a_seed_in_the_environment_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "seed"
    _ = seed_file.write_text("test-seed-marker\n", encoding="utf-8")
    for variable, value in (("NATS_NKEY_SEED", "test-seed-marker"), ("NATS_NKEY_SEED_FILE", str(seed_file))):
        out = run_check(file, {"natsAuth": "broker"}, **{variable: value}, **METADATA_ROUTE)
        failure = [line for line in out.splitlines() if line.startswith("FAIL ")]
        assert len(failure) == 1 and f"envoy.natsAuth in {file} is broker" in failure[0], out
        assert variable in failure[0], out
        assert "present their broker token" not in out
        assert "test-seed-marker" not in out
