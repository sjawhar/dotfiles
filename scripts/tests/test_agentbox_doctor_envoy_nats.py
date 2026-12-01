"""Doctor reports the box session's Envoy inbound route and credential."""

from __future__ import annotations

import json
import shlex
import shutil
import socket
import subprocess
from collections.abc import Generator, Mapping
from contextlib import contextmanager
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


@contextmanager
def nats_server() -> Generator[str, None, None]:
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"nats://127.0.0.1:{server.getsockname()[1]}"


def probe_pass(server: str) -> str:
    return f"ok   envoy nats reachable ({server.removeprefix('nats://')})\n"


def run_check(
    file: Path, envoy: Mapping[str, object], *, after_check: str = "", cwd: Path | str | None = None,
    dotfiles_dir: Path | str = DOTFILES, **route: str,
) -> str:
    _ = file.write_text(json.dumps({"envoy": {"enabled": True, **envoy}}), encoding="utf-8")
    path = "/usr/bin:/bin"
    if "PATH" not in route:
        bun = shutil.which("bun")
        assert bun is not None, "the doctor tests require bun"
        bin_dir = file.parent / "bin"
        bin_dir.mkdir(exist_ok=True)
        link = bin_dir / "bun"
        if not link.is_symlink():
            link.symlink_to(bun)
        path = f"{bin_dir}:{path}"
    env = {"HOME": str(file.parent), "PATH": path, "DOTFILES_DIR": str(dotfiles_dir), **route}
    script = (
        f'source "{AGENTBOX}"\n'
        + 'ok() { echo "ok   $*"; }; fail() { echo "FAIL $*"; }\n'
        + 'eval "$ENVOY_NATS_CHECK"\n'
        + 'check_envoy_inbound "$1"\n'
        + after_check
    )
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(file)],
        env=env, cwd=cwd, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout + result.stderr


def test_case_1_broker_with_metadata_route(tmp_path: Path) -> None:
    with nats_server() as server:
        out = run_check(tmp_path / "envoy.json", {"natsAuth": "broker", "natsUrls": [server]}, **METADATA_ROUTE)
    assert out.startswith(probe_pass(server)), out
    assert any(line.startswith("ok   ") and "present their broker token" in line for line in out.splitlines()), out
    assert "FAIL" not in out
    assert "connects without a credential" not in out


def test_case_2_broker_without_machine_identity(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "broker", "natsUrls": [server]}, AGENT_SECRETS_URL=BROKER_URL)
    assert out.startswith(probe_pass(server)), out
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_MACHINE_IDENTITY" in out
    assert "present their broker token" not in out


def test_case_3_broker_without_metadata_audience(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(
            file, {"natsAuth": "broker", "natsUrls": [server]},
            AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="metadata",
        )
    assert out == (
        "FAIL AGENT_SECRETS_MACHINE_AUDIENCE is required by AGENT_SECRETS_MACHINE_IDENTITY=metadata: "
        "box sessions have no Envoy\n"
    )
    assert "present their broker token" not in out


def test_case_4_broker_conflicts_with_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "broker", "natsSeed": "test-seed", "natsUrls": [server]})
    assert out.startswith(probe_pass(server)), out
    assert f"FAIL envoy.natsAuth in {file} is broker, and envoy.natsSeed in {file}" in out


def test_case_5_invalid_file_auth_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for auth in ("brokr", ""):
            out = run_check(file, {"natsAuth": auth, "natsUrls": [server]})
            assert out == (
                probe_pass(server)
                + f"FAIL envoy.natsAuth in {file} is neither broker nor none: box sessions take no inbound messages\n"
            )
            assert "brokr" not in out


def test_case_6_env_auth_overrides_file_auth(tmp_path: Path) -> None:
    with nats_server() as server:
        out = run_check(
            tmp_path / "envoy.json", {"natsAuth": "none", "natsUrls": [server]},
            NATS_AUTH="broker", **METADATA_ROUTE,
        )
    assert out.startswith(probe_pass(server)), out
    assert any(
        line.startswith("ok   ") and "present their broker token" in line and "NATS_AUTH is broker" in line
        for line in out.splitlines()
    ), out


def test_case_7_none_or_absent_auth_keeps_no_seed_note(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    note = f"note box: {file} names no natsSeed (envoy connects without a credential)\n"
    with nats_server() as server:
        for envoy in ({"natsAuth": "none"}, {}):
            assert run_check(file, {**envoy, "natsUrls": [server]}) == probe_pass(server) + note


def test_a_blank_broker_url_is_missing(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "broker", "natsUrls": [server]}, AGENT_SECRETS_URL=" \t\n\u00a0\ufeff")
    assert out.startswith(probe_pass(server)), out
    assert f"FAIL envoy.natsAuth in {file} is broker, but AGENT_SECRETS_URL" in out


def test_an_unknown_identity_kind_is_not_printed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(
            file, {"natsAuth": "broker", "natsUrls": [server]},
            AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="unlisted-opaque-marker",
        )
    line, = out.splitlines()
    assert line.startswith("FAIL AGENT_SECRETS_MACHINE_IDENTITY names no identity"), out
    assert line.endswith(": box sessions have no Envoy"), out
    assert all(part not in out for part in ("unlisted", "opaque", "marker"))


def test_pool_names_its_first_missing_variable(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(
            file, {"natsAuth": "broker", "natsUrls": [server]},
            AGENT_SECRETS_URL=BROKER_URL, AGENT_SECRETS_MACHINE_IDENTITY="pool",
            AGENT_SECRETS_MACHINE_TOKEN_FILE="/test/token", AGENT_SECRETS_MACHINE_AUDIENCE="agent-secrets-vm",
        )
    assert out == (
        "FAIL AGENT_SECRETS_POOL_AUDIENCE is required by AGENT_SECRETS_MACHINE_IDENTITY=pool: "
        "box sessions have no Envoy\n"
    )
    assert "AGENT_SECRETS_POOL_ACCOUNT" not in out


def test_an_invalid_NATS_AUTH_is_not_printed(tmp_path: Path) -> None:
    with nats_server() as server:
        out = run_check(
            tmp_path / "envoy.json", {"natsAuth": "broker", "natsUrls": [server]},
            NATS_AUTH="invalid-auth-marker", **METADATA_ROUTE,
        )
    assert out.startswith(probe_pass(server)), out
    assert "FAIL NATS_AUTH is neither broker nor none" in out
    assert "invalid-auth-marker" not in out


def test_env_seed_with_none_or_unset_auth_does_not_print_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for envoy in ({"natsAuth": "none"}, {}):
            assert run_check(file, {**envoy, "natsUrls": [server]}, NATS_NKEY_SEED="test-seed-marker") == (
                probe_pass(server) + "ok   nkey seed set by NATS_NKEY_SEED\n"
            )


def test_env_seed_file_does_not_print_path_or_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    _ = seed_file.write_text(" \ufefftest-seed-marker\u00a0\n", encoding="utf-8")
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "none", "natsUrls": [server]}, NATS_NKEY_SEED_FILE=str(seed_file))
    assert out == probe_pass(server) + "ok   nkey seed set by the file NATS_NKEY_SEED_FILE names\n"


def test_empty_env_seed_file_setting_fails_without_falling_back(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        assert run_check(file, {"natsUrls": [server]}, NATS_NKEY_SEED_FILE="") == (
            probe_pass(server) + "FAIL NATS_NKEY_SEED_FILE is set but empty: box sessions take no inbound messages\n"
        )


def test_missing_or_directory_env_seed_file_does_not_print_path(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for seed_file in (tmp_path / "missing-seed-path", tmp_path):
            assert run_check(file, {"natsUrls": [server]}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
                probe_pass(server)
                + "FAIL NATS_NKEY_SEED_FILE names a file that could not be read: box sessions take no inbound messages\n"
            )


def test_empty_or_blank_env_seed_file_does_not_print_path(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    with nats_server() as server:
        for value in ("", " \t\n\u00a0\ufeff"):
            _ = seed_file.write_text(value, encoding="utf-8")
            assert run_check(file, {"natsUrls": [server]}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
                probe_pass(server)
                + "FAIL NATS_NKEY_SEED_FILE names a file that is empty: box sessions take no inbound messages\n"
            )


def test_env_seed_file_rejects_internal_whitespace_or_control_without_printing_it(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    with nats_server() as server:
        for separator in (" ", "\u00a0", "\x00", "\x7f"):
            _ = seed_file.write_text(f"test{separator}seed\n", encoding="utf-8")
            assert run_check(file, {"natsUrls": [server]}, NATS_NKEY_SEED_FILE=str(seed_file)) == (
                probe_pass(server)
                + "FAIL NATS_NKEY_SEED_FILE names a file that holds whitespace or a control character: "
                + "box sessions take no inbound messages\n"
            )


def test_blank_env_seed_fails_with_none_or_unset_auth(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for envoy in ({"natsAuth": "none"}, {}):
            assert run_check(file, {**envoy, "natsUrls": [server]}, NATS_NKEY_SEED=" \t") == (
                probe_pass(server) + "FAIL NATS_NKEY_SEED is set but empty: box sessions take no inbound messages\n"
            )


def test_empty_env_seed_file_takes_precedence_over_env_seed(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "private-seed-path"
    _ = seed_file.write_text("", encoding="utf-8")
    with nats_server() as server:
        assert run_check(
            file, {"natsUrls": [server]}, NATS_NKEY_SEED_FILE=str(seed_file), NATS_NKEY_SEED="test-seed-marker",
        ) == (
            probe_pass(server)
            + "FAIL NATS_NKEY_SEED_FILE names a file that is empty: box sessions take no inbound messages\n"
        )


def test_file_broker_auth_rejects_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, FILE_BROKER_AUTH, ENVOY_NATS_URL=server, **METADATA_ROUTE)
    assert out == (
        probe_pass(server)
        + f"FAIL ENVOY_NATS_URL names other servers than {file}'s envoy.natsUrls; "
        + "set NATS_AUTH=broker for them: box sessions take no inbound messages\n"
    )


def test_file_broker_auth_accepts_equivalent_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(
            file, {"natsAuth": "broker", "natsUrls": [f"\u00a0{server}/\ufeff", "nats://host:4222/", f"{server}/entry\npath"]},
            ENVOY_NATS_URL=f" ,\ufeff{server.upper()}\u00a0, {server}, NATS://HOST, {server}/entry\npath,,",
            **METADATA_ROUTE,
        )
    assert out == (
        probe_pass(server)
        + "ok   box sessions present their broker token to the Envoy hub "
        + f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_nats_python_ignores_modules_in_working_directory(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    modules = ("json", "socket")
    markers = [cwd / f"imported-{module}" for module in modules]
    for module, marker in zip(modules, markers, strict=True):
        _ = (cwd / f"{module}.py").write_text(f"with open({marker.name!r}, 'w'): pass\n", encoding="utf-8")

    with nats_server() as server:
        envoy = {"natsAuth": "broker", "natsUrls": [server]}
        route = {**METADATA_ROUTE, "ENVOY_NATS_URL": server}
        out = run_check(file, envoy, cwd=cwd, **route)
    imported = [marker.name for marker in markers if marker.exists()]
    assert not imported, imported
    assert out == (
        probe_pass(server)
        + "ok   box sessions present their broker token to the Envoy hub "
        + f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_env_broker_auth_accepts_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, FILE_BROKER_AUTH, NATS_AUTH="broker", ENVOY_NATS_URL=server, **METADATA_ROUTE)
    assert out == (
        probe_pass(server)
        + "ok   box sessions present their broker token to the Envoy hub "
        + "(NATS_AUTH is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_file_seed_with_none_auth_rejects_different_environment_servers(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for seed in ("", "test-seed-marker"):
            assert run_check(file, {"natsAuth": "none", "natsSeed": seed}, ENVOY_NATS_URL=server) == (
                probe_pass(server)
                + f"FAIL ENVOY_NATS_URL names other servers than {file}'s envoy.natsUrls; "
                + "set NATS_NKEY_SEED_FILE for them: box sessions take no inbound messages\n"
            )


def test_file_seed_command_uses_config_directory(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    seed = "test-seed-marker"
    seed_file = tmp_path / "seed-file"
    _ = seed_file.write_text(seed + "\n", encoding="utf-8")
    with nats_server() as server:
        config = {"natsAuth": "none", "natsSeed": "!cat seed-file", "natsUrls": [server]}
        out = run_check(file, config, cwd=cwd)
        assert out == probe_pass(server) + "ok   natsSeed command prints a seed\n", out
        _ = seed_file.rename(cwd / seed_file.name)
        out = run_check(file, config, cwd=cwd)
    assert_file_seed_failure(out, server, file, "envoy.natsSeed's command", seed)


def assert_unusable_file_seed(tmp_path: Path, value: str, reason: str, private_value: str) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "none", "natsSeed": value, "natsUrls": [server]})
    assert_file_seed_failure(out, server, file, reason, private_value)


def assert_file_seed_failure(out: str, server: str, file: Path, reason: str, private_value: str) -> None:
    probe, failure = out.splitlines()
    assert probe == probe_pass(server).rstrip(), out
    assert failure.startswith(f"FAIL {file}: {reason}"), out
    assert failure.endswith(": box sessions take no inbound messages"), out
    assert private_value not in out


def test_file_seed_command_rejects_nonzero_exit(tmp_path: Path) -> None:
    seed = "test-seed-marker"
    assert_unusable_file_seed(tmp_path, f"!echo {seed}; exit 1", "envoy.natsSeed's command", seed)


def test_file_seed_command_rejects_internal_whitespace(tmp_path: Path) -> None:
    assert_unusable_file_seed(tmp_path, "!echo a b", "envoy.natsSeed's command", "a b")


def test_literal_file_seed_rejects_internal_nbsp(tmp_path: Path) -> None:
    seed = "test\u00a0seed-marker"
    assert_unusable_file_seed(tmp_path, seed, "envoy.natsSeed holds whitespace or a control character", "seed-marker")


def test_literal_and_empty_file_seed_keep_their_diagnostics(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        config = {"natsAuth": "none", "natsUrls": [server]}
        assert run_check(file, {**config, "natsSeed": "test-seed-marker"}) == (
            probe_pass(server) + f"ok   natsSeed set in {file}\n"
        )
        assert run_check(file, {**config, "natsSeed": ""}) == (
            probe_pass(server) + f"note box: {file} names no natsSeed (envoy connects without a credential)\n"
        )


# The plugin's natsCredential takes a seed from NATS_NKEY_SEED_FILE or NATS_NKEY_SEED before the
# file's envoy.natsSeed, and an envoy.natsSeed that is present but "" is still a seed
# (section.natsSeed !== undefined): beside broker each is refused, naming both settings
# (cybermonklabs/legion 3f98b94d, packages/envoy-client/src/envoy-settings.ts, natsSeed and
# natsCredential). The doctor must not report the broker token for either.
def test_broker_beside_an_empty_natsSeed_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        out = run_check(file, {"natsAuth": "broker", "natsSeed": "", "natsUrls": [server]}, **METADATA_ROUTE)
    assert out.startswith(probe_pass(server)), out
    assert f"FAIL envoy.natsAuth in {file} is broker, and envoy.natsSeed in {file}" in out, out
    assert "present their broker token" not in out


def test_broker_beside_a_seed_in_the_environment_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    seed_file = tmp_path / "seed"
    _ = seed_file.write_text("test-seed-marker\n", encoding="utf-8")
    with nats_server() as server:
        for variable, value in (("NATS_NKEY_SEED", "test-seed-marker"), ("NATS_NKEY_SEED_FILE", str(seed_file))):
            out = run_check(file, {"natsAuth": "broker", "natsUrls": [server]}, **{variable: value}, **METADATA_ROUTE)
            probe, failure = out.splitlines()
            assert probe == probe_pass(server).rstrip()
            assert failure.startswith(f"FAIL envoy.natsAuth in {file} is broker"), out
            assert variable in failure, out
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
        file, {"inbound": "listener", "natsUrls": []},
        ENVOY_NATS_URL=" ,\u00a0,\n\ufeff, ", **METADATA_ROUTE,
    )
    assert out.startswith("ok   box sessions take inbound messages through the listener relay"), out


def test_listener_with_metadata_route_skips_nats_credentials(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"inbound": "listener", "natsAuth": "broker", "natsSeed": ""}, **METADATA_ROUTE,
    )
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
    token = "test-token-marker"
    token_file = tmp_path / "token"
    _ = token_file.write_text(token + "\n", encoding="utf-8")
    for config, env in (
        ({"inbound": "listener"}, {"ENVOY_TOKEN": token}),
        ({"inbound": "listener"}, {"ENVOY_TOKEN_FILE": str(token_file)}),
        ({"inbound": "listener", "token": token}, {}),
    ):
        out = run_check(file, config, **env, **METADATA_ROUTE)
        assert token not in out
        assert out == (
            f"FAIL envoy.inbound in {file} is listener, but the listener's credential is a bearer "
            "(ENVOY_TOKEN, ENVOY_TOKEN_FILE or envoy.token), and the relay socket admits only the session's "
            "broker token: box sessions take no inbound messages\n"
        )


def assert_unusable_bearer_stops_envoy(
    tmp_path: Path, config: Mapping[str, object], *private_values: str, reason: str | None = None, **env: str,
) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        outputs = [
            run_check(file, {**inbound, **config}, **env, **METADATA_ROUTE)
            for inbound in ({"natsAuth": "broker", "natsUrls": [server]}, {"inbound": "listener"})
        ]
    for out in outputs:
        line, = out.splitlines()
        assert line.startswith("FAIL ") and not line.startswith("FAIL envoy: "), out
        assert line.endswith(": box sessions have no Envoy"), out
        assert all(value not in out for value in private_values)
        if reason is not None:
            assert line == f"FAIL {reason}: box sessions have no Envoy", out


def test_missing_bearer_file_stops_envoy(tmp_path: Path) -> None:
    marker = "missing-token-path-marker"
    assert_unusable_bearer_stops_envoy(
        tmp_path, {}, marker, reason="ENVOY_TOKEN_FILE names a file that could not be read",
        ENVOY_TOKEN_FILE=str(tmp_path / marker),
    )


def test_bearer_with_whitespace_stops_envoy(tmp_path: Path) -> None:
    assert_unusable_bearer_stops_envoy(tmp_path, {}, "token-marker", ENVOY_TOKEN="invalid token-marker")


def test_bearer_with_internal_nbsp_stops_envoy(tmp_path: Path) -> None:
    assert_unusable_bearer_stops_envoy(tmp_path, {}, "token-marker", ENVOY_TOKEN="invalid\u00a0token-marker")


def test_file_bearer_for_another_origin_stops_envoy(tmp_path: Path) -> None:
    token = "file-token-marker"
    assert_unusable_bearer_stops_envoy(
        tmp_path, {"url": "http://127.0.0.1:9020", "token": token}, token, ENVOY_URL="http://127.0.0.2:9020",
    )


def test_empty_file_bearer_stops_envoy(tmp_path: Path) -> None:
    assert_unusable_bearer_stops_envoy(tmp_path, {"token": ""})


def test_failed_bearer_command_stops_envoy_without_printing_output(tmp_path: Path) -> None:
    assert_unusable_bearer_stops_envoy(tmp_path, {"token": "!false"}, "!false")
    assert_unusable_bearer_stops_envoy(
        tmp_path,
        {"token": "!echo command-stdout-marker; echo command-stderr-marker >&2; false"},
        "command-stdout-marker", "command-stderr-marker",
    )


def test_bearer_command_uses_config_directory(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    token = "file-token-marker"
    token_file = tmp_path / "tok"
    _ = token_file.write_text(token + "\n", encoding="utf-8")
    with nats_server() as server:
        config = {"natsAuth": "broker", "natsUrls": [server]}
        literal = run_check(file, {**config, "token": token}, cwd=cwd, **METADATA_ROUTE)
        assert literal == (
            probe_pass(server)
            + "ok   box sessions present their broker token to the Envoy hub "
            + f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
        )
        command = {**config, "token": "!cat tok"}
        assert run_check(file, command, cwd=cwd, **METADATA_ROUTE) == literal
        _ = token_file.rename(cwd / token_file.name)
        out = run_check(file, command, cwd=cwd, **METADATA_ROUTE)
    line, = out.splitlines()
    assert line.startswith(f"FAIL {file}: envoy.token's command"), out
    assert line.endswith(": box sessions have no Envoy"), out
    assert token not in out


def test_listener_rejects_plain_http_off_machine(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for spelling, host in (
        ("hub.example", "hub.example"),
        ("128.0.0.1", "128.0.0.1"),
        ("0x80.0.0.1", "128.0.0.1"),
        ("\uff11\uff12\uff18.0.0.1", "128.0.0.1"),
        ("128.0.0.%31", "128.0.0.1"),
    ):
        envoy = {"inbound": "listener", "url": f"http://{spelling}:9020"}
        assert run_check(file, envoy, **METADATA_ROUTE) == (
            f"FAIL envoy.inbound in {file} is listener, but the listener's address is plain http to {host}, "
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
    with nats_server() as server:
        out = run_check(
            file, {"inbound": "nats", "natsAuth": "broker", "natsUrls": [server]},
            **METADATA_ROUTE,
        )
    assert out == (
        probe_pass(server)
        + "ok   box sessions present their broker token to the Envoy hub "
        + f"(envoy.natsAuth in {file} is broker; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_case_10_listener_without_nats_servers_does_not_probe_nats(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "listener"}, **METADATA_ROUTE)
    assert out == (
        "ok   box sessions take inbound messages through the listener relay with their broker token "
        f"(envoy.inbound in {file} is listener; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_case_11_listener_accepts_whatwg_ipv4_loopback_spellings(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for url in (
        "http://127.1:9020",
        "http://2130706433:9020",
        "http://127.0.0.%31:9020",
        "http://0x7f.0.0.1:9020",
        "http://0177.0.0.1:9020",
        "http://127.0.0.1.:9020",
        "http://１２７.0.0.1:9020",
    ):
        out = run_check(file, {"inbound": "listener", "url": url}, **METADATA_ROUTE)
        assert out == (
            "ok   box sessions take inbound messages through the listener relay with their broker token "
            f"(envoy.inbound in {file} is listener; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
        ), (url, out)


def test_case_12_listener_with_a_url_the_plugin_refuses_fails(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for url in ("http://127.0.0.1:65536", "http://127.0.0.256:9020"):
        out = run_check(file, {"inbound": "listener", "url": url}, **METADATA_ROUTE)
        assert out == f"FAIL {file}: envoy.url: must be an http or https URL: box sessions have no Envoy\n", out


def test_refuses_unrecognized_envoy_key_before_checking_inbound(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(file, {"inbound": "listener", "extra": 1}, **METADATA_ROUTE)
    assert out == f"FAIL {file}: unrecognized envoy key(s): envoy.extra: box sessions have no Envoy\n"


def test_a_refused_file_is_named_before_ENVOY_URL_and_the_listener_address(tmp_path: Path) -> None:
    # envoySettings refuses the whole file (config.kind "failed") before it reads ENVOY_URL or a
    # listener's address, so the doctor names the file's problem, not the later ones.
    file = tmp_path / "envoy.json"
    expected = f"FAIL {file}: unrecognized envoy key(s): envoy.extra: box sessions have no Envoy\n"
    envoy = {"inbound": "listener", "url": "http://hub.example:9020", "extra": 1}
    assert run_check(file, envoy, **METADATA_ROUTE) == expected
    assert run_check(file, envoy, ENVOY_URL="http://127.0.0.256:9020", **METADATA_ROUTE) == expected


def test_refuses_invalid_ENVOY_URL_for_listener_and_nats(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for envoy in ({"inbound": "listener"}, {"inbound": "nats", "natsUrls": [server]}):
            out = run_check(file, envoy, ENVOY_URL="http://127.0.0.256:9020", **METADATA_ROUTE)
            assert out == "FAIL ENVOY_URL must be an http or https URL: box sessions have no Envoy\n"


def test_empty_ENVOY_URL_uses_trimmed_file_url(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    out = run_check(
        file, {"inbound": "listener", "url": "\ufeffhttp://127.1:9020\u00a0"}, ENVOY_URL="", **METADATA_ROUTE,
    )
    assert out == (
        "ok   box sessions take inbound messages through the listener relay with their broker token "
        f"(envoy.inbound in {file} is listener; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
    )


def test_listener_file_url_fails_without_bun(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    path = "/usr/bin:/bin"
    assert shutil.which("bun", path=path) is None, path
    out = run_check(file, {"inbound": "listener", "url": "http://127.0.0.1:9020"}, PATH=path, **METADATA_ROUTE)
    line, = out.splitlines()
    assert line.startswith("FAIL http-url: bun is not on PATH"), out
    assert line.endswith(": box sessions have no Envoy"), out


def run_listener_with_http_url_stub(tmp_path: Path, body: str) -> str:
    dotfiles = tmp_path / "dotfiles"
    scripts = dotfiles / "scripts"
    scripts.mkdir(parents=True)
    (dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets", target_is_directory=True)
    (scripts / "envoy").symlink_to(DOTFILES / "scripts" / "envoy")
    helper = scripts / "http-url"
    _ = helper.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    helper.chmod(0o700)
    return run_check(
        tmp_path / "envoy.json", {"inbound": "listener", "url": "http://hub.example:9020"},
        dotfiles_dir=dotfiles, **METADATA_ROUTE,
    )


def test_http_url_stderr_does_not_hide_plain_http_listener(tmp_path: Path) -> None:
    real_helper = shlex.quote(str(DOTFILES / "scripts" / "http-url"))
    out = run_listener_with_http_url_stub(
        tmp_path, f"{real_helper} || exit $?\nprintf '%s\\n' 'helper warning' >&2\n",
    )
    line, = out.splitlines()
    assert line.startswith("FAIL ") and "plain http to hub.example" in line, out
    assert line.endswith(": box sessions have no Envoy"), out


def assert_http_url_rejects_reply(tmp_path: Path, reply: str) -> None:
    out = run_listener_with_http_url_stub(tmp_path, f"printf '%s\\n' {shlex.quote(reply)}\n")
    assert out == "FAIL http-url gave no reading of ENVOY_URL and envoy.url: box sessions have no Envoy\n"


def test_http_url_rejects_invalid_replies(tmp_path: Path) -> None:
    for i, reply in enumerate((
        "not json", "[]",
        "[null, false]", '[null, {"protocol": "http"}]',
        '[null, {"protocol": 1, "hostname": "hub.example"}]', "[null, null]\n[null, null]",
    )):
        assert_http_url_rejects_reply(tmp_path / str(i), reply)


def test_http_url_failure_reports_only_first_stderr_line(tmp_path: Path) -> None:
    out = run_listener_with_http_url_stub(
        tmp_path,
        "printf '%s\\n' 'not the verdict'\n"
        + "printf '%s\\n' 'http-url was unable to read URLs' 'detail' >&2\n"
        + "exit 1\n",
    )
    assert out == "FAIL http-url was unable to read URLs: box sessions have no Envoy\n"


def test_check_preserves_caller_LC_ALL(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    after_check = (
        'printf "shell LC_ALL=%s\\n" "${LC_ALL-unset}"\n'
        """bash -c 'printf "child LC_ALL=%s\\n" "${LC_ALL-unset}"'\n"""
    )
    for route in ({"LC_ALL": "POSIX"}, {}):
        out = run_check(file, {"inbound": "listener"}, after_check=after_check, **route, **METADATA_ROUTE)
        expected = route.get("LC_ALL", "unset")
        assert out == (
            "ok   box sessions take inbound messages through the listener relay with their broker token "
            f"(envoy.inbound in {file} is listener; AGENT_SECRETS_MACHINE_IDENTITY=metadata)\n"
            f"shell LC_ALL={expected}\nchild LC_ALL={expected}\n"
        )


def test_nats_inbound_without_a_server_reports_no_nats_server(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    for envoy in ({"inbound": "nats"}, {}):
        out = run_check(file, envoy, ENVOY_NATS_URL=" ,\ufeff, ", **METADATA_ROUTE)
        assert out == (
            "FAIL Envoy has no NATS server (envoy.natsUrls, ENVOY_NATS_URL): box sessions take no inbound messages\n"
        )


def test_nats_probe_uses_first_nonblank_environment_server_over_file(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server, socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # Reserve the port without listening.
        closed_url = f"nats://127.0.0.1:{closed.getsockname()[1]}"
        out = run_check(
            file, {"inbound": "nats", "natsAuth": "none", "natsUrls": [closed_url]},
            ENVOY_NATS_URL=f" ,\n\u00a0,\ufeff{server}\u00a0,{closed_url}",
        )
    assert out.startswith(probe_pass(server)), out
    assert "FAIL" not in out


def test_nats_probe_failure_does_not_print_userinfo(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # Reserve the port without listening.
        address = f"127.0.0.1:{closed.getsockname()[1]}"
        for userinfo in ("user:secret-marker", "user:secret-marker/with@slash"):
            server = f"nats://{userinfo}@{address}/path"
            for setting in ("ENVOY_NATS_URL", f"envoy.natsUrls in {file}"):
                if setting == "ENVOY_NATS_URL":
                    out = run_check(file, {"natsAuth": "none"}, ENVOY_NATS_URL=server)
                else:
                    out = run_check(file, {"natsAuth": "none", "natsUrls": [server]})
                assert "secret-marker" not in out and "user:" not in out, out
                assert out == (
                    f"FAIL envoy nats {address} (the first server of {setting}) unreachable\n"
                    f"note box: {file} names no natsSeed (envoy connects without a credential)\n"
                )


THROWING_ROUTES = (
    ({"AGENT_SECRETS_MACHINE_IDENTITY": "metadata"}, "AGENT_SECRETS_MACHINE_AUDIENCE is required"),
    ({"AGENT_SECRETS_MACHINE_IDENTITY": "unknown-kind"}, "AGENT_SECRETS_MACHINE_IDENTITY names no identity"),
    ({"AGENT_SECRETS_MACHINE_IDENTITY": "pool"}, "AGENT_SECRETS_MACHINE_TOKEN_FILE is required"),
    ({"AGENT_SECRETS_MACHINE_IDENTITY": "device-login", "HOME": ""}, "AGENT_SECRETS_DEVICE_LOGIN_FILE names no file"),
)


def test_throwing_broker_route_without_bearer_turns_envoy_off_before_inbound_checks(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    with nats_server() as server:
        for envoy in ({"inbound": "listener"}, {"inbound": "nats", "natsAuth": "none", "natsUrls": [server]}):
            for route, gap in THROWING_ROUTES:
                out = run_check(file, envoy, AGENT_SECRETS_URL=BROKER_URL, **route)
                line, = out.splitlines()
                assert line.startswith(f"FAIL {gap}"), out
                assert line.endswith(": box sessions have no Envoy"), out


def test_throwing_broker_route_with_bearer_only_turns_nats_inbound_off(tmp_path: Path) -> None:
    file = tmp_path / "envoy.json"
    token = "test-token-marker"
    with nats_server() as server:
        for route, gap in THROWING_ROUTES:
            out = run_check(
                file, {"inbound": "nats", "natsAuth": "broker", "natsUrls": [server]},
                AGENT_SECRETS_URL=BROKER_URL, ENVOY_TOKEN=token, **route,
            )
            probe, failure = out.splitlines()
            assert probe == probe_pass(server).rstrip()
            assert failure.startswith(f"FAIL envoy.natsAuth in {file} is broker, but {gap}"), out
            assert failure.endswith(": box sessions take no inbound messages"), out
            assert token not in out
