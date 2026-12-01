"""Doctor reports the Envoy NATS credential and the first broker route gap.

Source agentbox and run its box-side check against a temporary envoy.json in a
shell with only the environment each case supplies. No box or broker is needed.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
BROKER_URL = "https://broker.example"
METADATA_ROUTE = {
    "AGENT_SECRETS_URL": BROKER_URL,
    "AGENT_SECRETS_MACHINE_IDENTITY": "metadata",
    "AGENT_SECRETS_MACHINE_AUDIENCE": "agent-secrets-vm",
}
FILE_BROKER_AUTH: dict[str, object] = {"natsAuth": "broker", "natsUrls": ["nats://host:4222/"]}


def run_check(file: Path, envoy: Mapping[str, object], **route: str) -> str:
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


def test_env_seed_with_none_or_unset_auth_does_not_print_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for envoy in ({"natsAuth": "none"}, {}):
        assert run_check(file, envoy, NATS_NKEY_SEED="test-seed-marker") == "ok   nkey seed set by NATS_NKEY_SEED\n"


def test_env_seed_file_does_not_print_path_or_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    _ = seed_file.write_text(" \ufefftest-seed-marker\u00a0\n", encoding="utf-8")
    out = run_check(file, {"natsAuth": "none"}, NATS_NKEY_SEED_FILE=str(seed_file))
    assert out == "ok   nkey seed set by the file NATS_NKEY_SEED_FILE names\n"


def test_empty_env_seed_file_setting_fails_without_falling_back(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    assert run_check(file, {}, NATS_NKEY_SEED_FILE="") == (
        "FAIL NATS_NKEY_SEED_FILE is set but empty: box sessions take no inbound messages\n"
    )


def test_missing_or_directory_env_seed_file_does_not_print_path(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for seed_file in (tmp_path / "missing-seed-path", tmp_path):
        assert run_check(file, {}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
            "FAIL NATS_NKEY_SEED_FILE names a file that could not be read: box sessions take no inbound messages\n"
        )


def test_empty_or_blank_env_seed_file_does_not_print_path(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    for value in ("", " \t\n\u00a0\ufeff"):
        _ = seed_file.write_text(value, encoding="utf-8")
        assert run_check(file, {}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
            "FAIL NATS_NKEY_SEED_FILE names a file that is empty: box sessions take no inbound messages\n"
        )


def test_env_seed_file_rejects_internal_whitespace_or_control_without_printing_it(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    for separator in (" ", "\u00a0", "\x00", "\x7f"):
        _ = seed_file.write_text(f"test{separator}seed\n", encoding="utf-8")
        assert run_check(file, {}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
            "FAIL NATS_NKEY_SEED_FILE names a file that holds whitespace or a control character: "
            "box sessions take no inbound messages\n"
        )


def test_blank_env_seed_fails_with_none_or_unset_auth(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for envoy in ({"natsAuth": "none"}, {}):
        assert run_check(file, envoy, NATS_NKEY_SEED=" \t") == (
            "FAIL NATS_NKEY_SEED is set but empty: box sessions take no inbound messages\n"
        )


def test_empty_env_seed_file_takes_precedence_over_env_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    _ = seed_file.write_text("", encoding="utf-8")
    assert run_check(file, {}, NATS_NKEY_SEED_FILE=str(seed_file), NATS_NKEY_SEED="test-seed-marker") == (
        "FAIL NATS_NKEY_SEED_FILE names a file that is empty: box sessions take no inbound messages\n"
    )


def test_file_broker_auth_rejects_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    assert run_check(file, FILE_BROKER_AUTH, ENVOY_NATS_URL="nats://other", **METADATA_ROUTE) == (
        f"FAIL ENVOY_NATS_URL names other servers than {file}'s envoy.natsUrls; "
        "set NATS_AUTH=broker for them: box sessions take no inbound messages\n"
    )


def test_file_broker_auth_accepts_equivalent_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, FILE_BROKER_AUTH, ENVOY_NATS_URL=" ,\ufeffNATS://HOST\u00a0, nats://host:4222,,", **METADATA_ROUTE)
    assert out == (
        "ok   box sessions present their broker token to the Envoy hub "
        f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_env_broker_auth_accepts_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, FILE_BROKER_AUTH, NATS_AUTH="broker", ENVOY_NATS_URL="nats://other", **METADATA_ROUTE)
    assert out == (
        "ok   box sessions present their broker token to the Envoy hub "
        "(NATS_AUTH is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_file_seed_with_none_auth_rejects_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for seed in ("", "test-seed-marker"):
        assert run_check(file, {"natsAuth": "none", "natsSeed": seed}, ENVOY_NATS_URL="nats://other") == (
            f"FAIL ENVOY_NATS_URL names other servers than {file}'s envoy.natsUrls; "
            "set NATS_NKEY_SEED_FILE for them: box sessions take no inbound messages\n"
        )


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


def test_invalid_file_inbound_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for inbound in ("brokr", ""):
        assert run_check(file, {"inbound": inbound}) == (
            f"FAIL envoy.inbound in {file} is neither nats nor listener: box sessions take no inbound messages\n"
        )


def test_invalid_env_inbound_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    assert run_check(file, {"inbound": "nats"}, ENVOY_INBOUND="brokr") == (
        "FAIL ENVOY_INBOUND is neither nats nor listener: box sessions take no inbound messages\n"
    )


def test_empty_env_inbound_uses_file_inbound(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "listener"}, ENVOY_INBOUND="", **METADATA_ROUTE)
    assert f"envoy.inbound in {file} is listener" in out, out


def test_file_listener_conflicts_with_file_nats_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {**FILE_BROKER_AUTH, "inbound": "listener"}, **METADATA_ROUTE)
    assert out == (
        f"FAIL envoy.inbound in {file} is listener, and envoy.natsUrls in {file} names NATS servers: "
        "set one of the two: box sessions take no inbound messages\n"
    )


def test_env_listener_conflicts_with_env_nats_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {**FILE_BROKER_AUTH, "inbound": "nats"},
        ENVOY_INBOUND="listener", ENVOY_NATS_URL=" ,\ufeffnats://other\u00a0,,", **METADATA_ROUTE,
    )
    assert out == (
        "FAIL ENVOY_INBOUND is listener, and ENVOY_NATS_URL names NATS servers: "
        "set one of the two: box sessions take no inbound messages\n"
    )


def test_listener_ignores_blank_env_nats_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"inbound": "listener", "natsUrls": []}, ENVOY_NATS_URL=" ,\u00a0,\n\ufeff, ", **METADATA_ROUTE,
    )
    assert out.startswith("ok   box sessions take inbound messages through the listener relay"), out


def test_listener_with_metadata_route_skips_nats_credentials(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "listener", "natsAuth": "broker", "natsSeed": ""}, **METADATA_ROUTE)
    assert out == (
        "ok   box sessions take inbound messages through the listener relay with their broker token "
        f"(envoy.inbound in {file} is listener; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_listener_without_machine_identity_reports_gap(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "listener"}, AGENT_SECRETS_URL=BROKER_URL)
    assert out == (
        f"FAIL envoy.inbound in {file} is listener, but AGENT_SECRETS_MACHINE_IDENTITY names no identity "
        "this machine proves: box sessions take no inbound messages\n"
    )


def test_listener_rejects_bearer_without_printing_value(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for config, env in (
        ({"inbound": "listener"}, {"ENVOY_TOKEN": "test-token-marker"}),
        ({"inbound": "listener"}, {"ENVOY_TOKEN_FILE": "/test/token-marker"}),
        ({"inbound": "listener", "token": ""}, {}),
    ):
        out = run_check(file, config, **env, **METADATA_ROUTE)
        assert out == (
            f"FAIL envoy.inbound in {file} is listener, but the listener's credential is a bearer "
            "(ENVOY_TOKEN, ENVOY_TOKEN_FILE or envoy.token), and the relay socket admits only the session's "
            "broker token: box sessions take no inbound messages\n"
        )


def test_listener_rejects_plain_http_off_machine(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    envoy = {"inbound": "listener", "url": "http://hub.example:9020"}
    assert run_check(file, envoy, **METADATA_ROUTE) == (
        f"FAIL envoy.inbound in {file} is listener, but the listener's address is plain http to hub.example, "
        "which is not this machine, so the session's token would cross the network unencrypted; "
        "use an https address: box sessions have no Envoy\n"
    )


def test_listener_off_machine_http_reports_nats_conflict_first(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"inbound": "listener", "url": "https://hub.example"},
        ENVOY_URL="HTTP://user:pass@Hub.Example:9020", ENVOY_NATS_URL="nats://host", **METADATA_ROUTE,
    )
    assert out == (
        f"FAIL envoy.inbound in {file} is listener, and ENVOY_NATS_URL names NATS servers: set one of the two. "
        "And the listener's address is plain http to hub.example, which is not this machine, "
        "so the session's token would cross the network unencrypted; use an https address: "
        "box sessions have no Envoy\n"
    )


def test_listener_accepts_plain_http_on_loopback(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for url in ("http://127.0.0.1:9020", "HTTP://LOCALHOST:9020", "http://[::1]:9020"):
        out = run_check(file, {"inbound": "listener", "url": url}, **METADATA_ROUTE)
        assert out.startswith("ok   box sessions take inbound messages through the listener relay"), out


def test_nats_inbound_keeps_broker_credential_check(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "nats", "natsAuth": "broker"}, **METADATA_ROUTE)
    assert out == (
        "ok   box sessions present their broker token to the Envoy hub "
        f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )
