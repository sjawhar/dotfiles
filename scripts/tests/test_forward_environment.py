#!/usr/bin/env python3
"""Forward installer output, failure safety, relay environment, and legacy pairs."""

from __future__ import annotations

import os
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "forward.sh"
BASHRC = DOTFILES / ".bashrc"
FORWARD = DOTFILES / "forward"
TOKEN_ID = "fake-id.access"
TOKEN_SECRET = "fakesecret-forward-oryx"
TOKEN_FIXTURE = (
    f"TUNNEL_SERVICE_TOKEN_ID={TOKEN_ID}\n"
    f"TUNNEL_SERVICE_TOKEN_SECRET={TOKEN_SECRET}\n"
)
ORYX_TOKEN_COMMAND = (
    "secrets CF_ACCESS_ORYX_TUNNEL_ID CF_ACCESS_ORYX_TUNNEL_SECRET -- sh -c "
    "'printf \"TUNNEL_SERVICE_TOKEN_ID=%s\\nTUNNEL_SERVICE_TOKEN_SECRET=%s\\n\" "
    "\"$CF_ACCESS_ORYX_TUNNEL_ID\" \"$CF_ACCESS_ORYX_TUNNEL_SECRET\"'"
)

def write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class ForwardInstallerHarness(unittest.TestCase):
    """A scratch dotfiles and HOME with stubs; holds no tests of its own."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.overlay_ssh: Path

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.dotfiles = self.root / "dotfiles"
        self.home = self.root / "home"
        self.config_home = self.home / ".config"
        self.stub_dir = self.root / "bin"
        self.lookups = self.root / "tailscale"
        (self.dotfiles / "bin").mkdir(parents=True)
        shutil.copytree(FORWARD, self.dotfiles / "forward")
        self.home.mkdir()
        self.stub_dir.mkdir()
        self.lookups.mkdir()
        self.systemctl_log = self.root / "systemctl.log"
        self.call_log = self.root / "calls.log"
        self.legacy_units = self.root / "legacy-units"
        self.token_fixture = self.root / "token-fixture"
        self.enrol_stdin = self.root / "enrol-stdin"
        self.systemctl_enabled = self.root / "systemctl-enabled"
        self.systemctl_active = self.root / "systemctl-active"
        self.systemctl_main_pid = self.root / "systemctl-main-pid"
        self.systemctl_timestamp = self.root / "systemctl-timestamp"
        self.systemctl_timestamp_default = self.root / "systemctl-timestamp-default"
        self.legacy_units.write_text("", encoding="utf-8")
        self.call_log.write_text("", encoding="utf-8")
        self.token_fixture.write_text(TOKEN_FIXTURE, encoding="utf-8")
        self.systemctl_enabled.write_text("disabled\n", encoding="utf-8")
        self.systemctl_active.write_text("inactive\n", encoding="utf-8")
        self.systemctl_main_pid.write_text("4242\n", encoding="utf-8")
        self.systemctl_timestamp.write_text("", encoding="utf-8")
        self.systemctl_timestamp_default.write_text("", encoding="utf-8")
        for name, address in {
            "self": "100.80.0.1",
            "self-vm": "100.80.0.3",
            "sami": "100.80.0.1",
            "devbox-b": "100.80.0.2",
            "sami-devbox": "100.80.0.3",
            "devbox-c": "100.80.0.5",
        }.items():
            (self.lookups / name).write_text(address + "\n", encoding="utf-8")
        (self.dotfiles / "forward/hosts.toml").write_text(
            'laptop = "sami"\ndev_vms = ["sami-devbox", "devbox-c"]\n', encoding="utf-8",
        )
        (self.dotfiles / "agent-secrets").mkdir()
        shutil.copyfile(DOTFILES / "agent-secrets" / "broker-url.sh", self.dotfiles / "agent-secrets" / "broker-url.sh")
        (self.dotfiles / "scripts").mkdir()
        shutil.copyfile(DOTFILES / "scripts" / "overlay-env.sh", self.dotfiles / "scripts" / "overlay-env.sh")
        self.overlay_ssh = self.dotfiles / ".secrets" / "dotfiles" / "ssh"
        self.overlay_ssh.mkdir(parents=True)
        (self.overlay_ssh / "config").write_text("Host oryx oryx-ssm\n  HostKeyAlias oryx.example.ts.net\n", encoding="utf-8")
        (self.overlay_ssh / "known_hosts").write_text("oryx.example.ts.net ssh-ed25519 AAAAfixture\n", encoding="utf-8")
        (self.dotfiles / "installers").mkdir()
        write_executable(
            self.dotfiles / "installers" / "cloudflared.sh",
            '''printf 'cloudflared installer\\n' >> "$CALL_LOG"
if [[ -n "${CLOUDFLARED_FAIL:-}" ]]; then exit "$CLOUDFLARED_FAIL"; fi''',
        )
        self.relay_omp = self.root / "relay-omp"
        (self.relay_omp / "bin").mkdir(parents=True)
        write_executable(
            self.relay_omp / "bin" / "omp",
            '''[[ "$*" == "browser-relay install --dir $HOME/.omp/browser-relay/extension" ]] || { echo "unexpected omp arguments: $*" >&2; exit 2; }''',
        )
        write_executable(
            self.dotfiles / "bin" / "mise",
            '''case "$*" in
                "where github:sjawhar/oh-my-pi@"*) echo "$RELAY_OMP_DIR" ;;
                "which forward"|"activate --shims bash"|"install github:sjawhar/ctx-memory@0.3.9") exit 0 ;;
                *) echo "unexpected mise arguments: $*" >&2; exit 2 ;;
            esac''',
        )
        write_executable(
            self.stub_dir / "systemctl",
            '''printf '%s\\n' "$*" >> "$SYSTEMCTL_LOG"
printf 'systemctl %s\\n' "$*" >> "$CALL_LOG"
if [[ -n "${SYSTEMCTL_FAIL:-}" && "$*" == "$SYSTEMCTL_FAIL" ]]; then
    [[ -z "${SYSTEMCTL_FAIL_STDERR:-}" ]] || printf '%s\n' "$SYSTEMCTL_FAIL_STDERR" >&2
    exit 1
fi
case "$*" in
    *is-enabled?forward-oryx)
        cat "$SYSTEMCTL_ENABLED"
        [[ "$(<"$SYSTEMCTL_ENABLED")" == enabled ]]
        ;;
    *is-active?forward-oryx)
        cat "$SYSTEMCTL_ACTIVE"
        [[ "$(<"$SYSTEMCTL_ACTIVE")" == active ]]
        ;;
    *show*ExecMainStartTimestamp*)
        if [[ " $* " == *" --timestamp=us+utc "* ]]; then
            timestamp_file="$SYSTEMCTL_TIMESTAMP"
        else
            timestamp_file="$SYSTEMCTL_TIMESTAMP_DEFAULT"
        fi
        if [[ " $* " == *" --value "* ]]; then
            cat "$timestamp_file"
        else
            printf 'ExecMainStartTimestamp=%s\\n' "$(<"$timestamp_file")"
        fi
        ;;
    *show*MainPID*)
        if [[ " $* " == *" --value "* ]]; then
            cat "$SYSTEMCTL_MAIN_PID"
        else
            printf 'MainPID=%s\\n' "$(<"$SYSTEMCTL_MAIN_PID")"
        fi
        ;;
    *show*ActiveState*)
        if [[ " $* " == *" --value "* ]]; then
            cat "$SYSTEMCTL_ACTIVE"
        else
            printf 'ActiveState=%s\\n' "$(<"$SYSTEMCTL_ACTIVE")"
        fi
        ;;
    *enable?forward-oryx)
        printf 'enabled\\n' > "$SYSTEMCTL_ENABLED"
        ;;
    *start?forward-oryx|*restart?forward-oryx)
        printf 'active\\n' > "$SYSTEMCTL_ACTIVE"
        printf '4242\\n' > "$SYSTEMCTL_MAIN_PID"
        /usr/bin/python3 - "$SYSTEMCTL_TIMESTAMP" "$SYSTEMCTL_TIMESTAMP_DEFAULT" <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import sys

moment = datetime.now(timezone.utc)
Path(sys.argv[1]).write_text(
    moment.strftime("%a %Y-%m-%d %H:%M:%S.%f UTC\\n"), encoding="utf-8"
)
Path(sys.argv[2]).write_text(
    moment.strftime("%a %Y-%m-%d %H:%M:%S UTC\\n"), encoding="utf-8"
)
PY
        ;;
    *list-unit-files*--type=service) printf '%s\\n' "${PCSC_UNIT_FILES:-}" ;;
    *list-units*pcscd-bridge.service) printf '%s\\n' "${PCSC_ACTIVE_UNITS:-}" ;;
    *list-units*|*list-unit-files*) cat "$LEGACY_UNITS" ;;
esac''',
        )
        write_executable(self.stub_dir / "hostname", 'echo "${STUB_HOSTNAME:-sami-devbox}"')
        write_executable(
            self.stub_dir / "tailscale",
            '''[[ "$#" -ge 2 && "$#" -le 3 && "$1" == ip && "$2" == -4 ]] || exit 2
cat "$TAILSCALE_FIXTURES/${3:-$TAILSCALE_SELF}"''',
        )
        write_executable(
            self.stub_dir / "ssh",
            '''{
    printf 'ssh'
    for argument in "$@"; do printf ' [%s]' "$argument"; done
    printf '\\n'
} >> "$CALL_LOG"
if [[ "$#" -eq 2 && "$1" == oryx && "$2" == '~/.local/bin/oryx-tunnel-enrol' ]]; then
    cat > "$ENROL_STDIN"
    printf 'SHA256:fake (ED25519)\\n'
    exit "${ENROL_FAIL:-0}"
fi
if [[ "$#" -eq 2 && "$1" == oryx && "$2" == "$ORYX_TOKEN_COMMAND" ]]; then
    cat "$TOKEN_FIXTURE"
    if [[ "${SSH_CANARY:-}" == 1 ]]; then printf 'stub SSH canary\\n' >&2; fi
    exit "${TOKEN_FAIL:-0}"
fi
if [[ "$#" -eq 2 && "$1" == oryx && "$2" == 'cat ~/.local/share/ctx-personal/ctx-version' ]]; then
    printf '%s\\n' "${ORYX_CTX_VERSION-0.3.9}"
    exit "${CTX_VERSION_FAIL:-0}"
fi
if [[ " $* " == *" -O exit "* ]]; then exit 0; fi
echo "unexpected ssh call: $*" >&2
exit 97''',
        )
        write_executable(
            self.stub_dir / "ssh-keygen",
            '''{
    printf 'ssh-keygen'
    for argument in "$@"; do printf ' [%s]' "$argument"; done
    printf '\\n'
} >> "$CALL_LOG"
if [[ "$1" == -q ]]; then shift; fi
if [[ "$1" == -t && "$2" == ed25519 ]]; then
    for ((index = 1; index <= $#; index++)); do
        if [[ "${!index}" == -f ]]; then
            next=$((index + 1))
            key="${!next}"
            printf 'fake private key\\n' > "$key"
            printf 'ssh-ed25519 AAAAfake oryx-tunnel\\n' > "$key.pub"
            exit 0
        fi
    done
fi
if [[ "$1" == -y && "$2" == -f ]]; then
    printf 'ssh-ed25519 AAAAfake oryx-tunnel\\n'
    exit 0
fi
if [[ "$1" == -l && "$2" == -f ]]; then
    printf '256 SHA256:fake oryx-tunnel (ED25519)\\n'
    exit 0
fi
exit 98''',
        )
        write_executable(
            self.stub_dir / "pgrep",
            '''{
    printf 'pgrep'
    for argument in "$@"; do printf ' [%s]' "$argument"; done
    printf '\\n'
} >> "$CALL_LOG"
printf '%s\\n' "${PGREP_PIDS:-}"''',
        )
        write_executable(
            self.stub_dir / "ss",
            '''printf 'ss %s\\n' "$*" >> "$CALL_LOG"
if [[ "${SS_ALWAYS:-}" == 1 || "$(<"$SYSTEMCTL_ACTIVE")" == active ]]; then
    printf '%s\\n' "${SS_LINES//PID/${SS_PID}}"
fi''',
        )
        write_executable(
            self.stub_dir / "ps",
            '''{
    printf 'ps'
    for argument in "$@"; do printf ' [%s]' "$argument"; done
    printf '\\n'
} >> "$CALL_LOG"
[[ "$*" == "-o ppid= -p "* ]] || exit 2
printf ' %s\\n' "$PS_PPID"''',
        )
        write_executable(self.stub_dir / "flatpak", "exit 1")
        self.env = {
            "DOTFILES_DIR": str(self.dotfiles),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config_home),
            "PATH": f"{self.stub_dir}:/usr/bin:/bin",
            "SYSTEMCTL_LOG": str(self.systemctl_log),
            "CALL_LOG": str(self.call_log),
            "LEGACY_UNITS": str(self.legacy_units),
            "TOKEN_FIXTURE": str(self.token_fixture),
            "ENROL_STDIN": str(self.enrol_stdin),
            "ORYX_TOKEN_COMMAND": ORYX_TOKEN_COMMAND,
            "SYSTEMCTL_ENABLED": str(self.systemctl_enabled),
            "SYSTEMCTL_ACTIVE": str(self.systemctl_active),
            "SYSTEMCTL_MAIN_PID": str(self.systemctl_main_pid),
            "SYSTEMCTL_TIMESTAMP": str(self.systemctl_timestamp),
            "SYSTEMCTL_TIMESTAMP_DEFAULT": str(self.systemctl_timestamp_default),
            "TAILSCALE_FIXTURES": str(self.lookups),
            "SS_LINES": 'LISTEN 0 4096 127.0.0.1:12802 0.0.0.0:* users:(("forward",pid=PID,fd=3))',
            "SS_PID": "4243",
            "PS_PPID": "4242",
            "FORWARD_ORYX_SETTLE_SECONDS": "0",
            "FORWARD_ORYX_WAIT_SECONDS": "2",
            "RELAY_OMP_DIR": str(self.relay_omp),
        }
        self.config = self.config_home / "forward" / "config.toml"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def install(
        self, role: str, *, cwd: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALLER), role],
            capture_output=True,
            text=True,
            cwd=cwd,
            env={**self.env, "TAILSCALE_SELF": "self-vm" if role == "serve" else "self", **env},
            timeout=30,
            check=False,
        )

    def installed_config(self) -> dict:
        return tomllib.loads(self.config.read_text(encoding="utf-8"))


class ForwardInstaller(ForwardInstallerHarness):
    def test_serve_generates_own_tailnet_address_and_literal_laptop_peer(self) -> None:
        install = self.install("serve")
        self.assertEqual(install.returncode, 0, install.stderr)
        config = self.installed_config()
        self.assertEqual(config["listen"], "100.80.0.3")
        self.assertEqual(config["peer"], "100.80.0.1")
        self.assertNotIn("peers", config)
        self.assertEqual(config["forward_ttl_secs"], 300)
        self.assertEqual({key: config.get(key, value) for key, value in DEFAULT_PORTS.items()}, DEFAULT_PORTS)
        self.assertIn("--user enable --now forward-serve", self.systemctl_log.read_text().splitlines())

    def test_serve_does_not_require_a_legacy_pcsc_bridge(self) -> None:
        install = self.install("serve", SYSTEMCTL_FAIL="--user list-unit-files --no-legend --no-pager pcscd-bridge.service")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn("--user restart forward-serve", self.systemctl_log.read_text().splitlines())

    def test_serve_stops_enabled_or_active_pcsc_bridge_before_start_without_deleting_unit(self) -> None:
        unit = self.home / ".config/systemd/user/pcscd-bridge.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\n", encoding="utf-8")
        for state in (
            {"PCSC_UNIT_FILES": "pcscd-bridge.service enabled enabled"},
            {"PCSC_ACTIVE_UNITS": "pcscd-bridge.service loaded active running Bridge"},
        ):
            with self.subTest(state=state):
                if self.systemctl_log.exists():
                    self.systemctl_log.unlink()
                install = self.install("serve", STUB_HOSTNAME="sami-devbox", **state)
                self.assertEqual(install.returncode, 0, install.stderr)
                log = self.systemctl_log.read_text().splitlines()
                self.assertLess(log.index("--user disable --now pcscd-bridge.service"),
                                log.index("--user enable --now forward-serve"))
                self.assertEqual(unit.read_text(encoding="utf-8"), "[Service]\n")
                self.assertTrue((self.home / ".pcscd").is_dir())

    def test_serve_stops_and_clears_a_not_found_bridge_without_disabling_it(self) -> None:
        install = self.install("serve", PCSC_ACTIVE_UNITS="pcscd-bridge.service not-found failed failed Bridge",
                               SYSTEMCTL_FAIL="--user disable --now pcscd-bridge.service")
        self.assertEqual(install.returncode, 0, install.stderr)
        log = self.systemctl_log.read_text().splitlines()
        for command in ("--user stop pcscd-bridge.service", "--user reset-failed pcscd-bridge.service"):
            self.assertLess(log.index(command), log.index("--user enable --now forward-serve"))
        self.assertNotIn("--user disable --now pcscd-bridge.service", log)

    def test_not_found_bridge_stop_or_reset_failure_prevents_serve(self) -> None:
        for command in ("--user stop pcscd-bridge.service", "--user reset-failed pcscd-bridge.service"):
            with self.subTest(command=command):
                if self.systemctl_log.exists():
                    self.systemctl_log.unlink()
                install = self.install("serve", PCSC_ACTIVE_UNITS="pcscd-bridge.service not-found failed failed Bridge",
                                       SYSTEMCTL_FAIL=command)
                self.assertNotEqual(install.returncode, 0)
                self.assertIn("pcscd-bridge", install.stderr)
                self.assertFalse(any("forward-serve" in line for line in self.systemctl_log.read_text().splitlines()))

    def test_serve_does_not_start_if_pcsc_ownership_transition_fails(self) -> None:
        for command in (
            "--user list-unit-files --no-legend --no-pager --type=service",
            "--user list-units --all --full --plain --no-legend --no-pager pcscd-bridge.service",
            "--user disable --now pcscd-bridge.service",
        ):
            with self.subTest(command=command):
                if self.systemctl_log.exists():
                    self.systemctl_log.unlink()
                install = self.install("serve", PCSC_UNIT_FILES="pcscd-bridge.service disabled enabled",
                                       SYSTEMCTL_FAIL=command)
                self.assertNotEqual(install.returncode, 0)
                self.assertIn("pcscd-bridge", install.stderr)
                self.assertFalse(any("forward-serve" in line for line in self.systemctl_log.read_text().splitlines()))

    def test_daemon_installs_extension_at_the_flatpak_allowed_path(self) -> None:
        log = self.root / "relay-install-args"
        extension = self.home / ".omp/browser-relay/extension"
        write_executable(self.relay_omp / "bin/omp", f'''printf '%s\\n' "$@" > "{log}"
mkdir -p "{extension}" && rm -f "{extension}/m" && : >"{extension}/m"''')
        for _ in range(2):  # the second install writes into the extension that the first left read-only to other omps
            install = self.install("daemon")
            self.assertEqual(install.returncode, 0, install.stderr)
            self.assertEqual(log.read_text().splitlines(), ["browser-relay", "install", "--dir", str(extension)])
            self.assertEqual(extension.stat().st_mode & 0o222, 0)

    def test_daemon_without_omp_installs_the_pinned_release(self) -> None:
        log = self.root / "mise-installs"
        write_executable(self.dotfiles / "bin/mise", f'''case "$*" in
            where*) [[ -e "{log}" && "$(<"{log}")" == *oh-my-pi* ]] || exit 1; echo "$RELAY_OMP_DIR" ;;
            install*) printf '%s\\n' "$*" >> "{log}" ;;
        esac''')
        install = self.install("daemon")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertRegex(" ".join(line for line in log.read_text().splitlines() if "oh-my-pi" in line),
                         r"^install github:sjawhar/oh-my-pi@18\.\S+$")

    def test_daemon_generates_one_literal_peer_set_and_installs_one_daemon(self) -> None:
        install = self.install("daemon", STUB_HOSTNAME="sami")
        self.assertEqual(install.returncode, 0, install.stderr)
        config = self.installed_config()
        self.assertEqual(config["listen"], "100.80.0.1")
        self.assertEqual(config["peers"], ["100.80.0.3", "100.80.0.5"])
        self.assertNotIn("peer", config)
        self.assertEqual(config["mode"], "allowlist")
        self.assertEqual(config["opener"], ["/usr/bin/xdg-open"])
        self.assertEqual(config["clipboard"], ["wl-copy"])
        self.assertIn("github.com", config["allow"])
        self.assertNotIn("127.0.0.3:12802", config["allow"])
        self.assertEqual({key: config.get(key, value) for key, value in DEFAULT_PORTS.items()}, DEFAULT_PORTS)
        log = self.systemctl_log.read_text().splitlines()
        self.assertIn("--user enable --now forward-daemon", log)
        self.assertIn("--user enable --now omp-browser-relay", log)
        self.assertFalse(any("enable --now forward-daemon@" in line for line in log))
        unit = self.home / ".config/systemd/user/forward-daemon.service"
        self.assertEqual(unit.resolve(), self.dotfiles / "forward/forward-daemon.service")

    def test_hosts_excludes_oryx(self) -> None:
        hosts = tomllib.loads((FORWARD / "hosts.toml").read_text(encoding="utf-8"))
        self.assertNotIn("oryx", hosts["dev_vms"])

    def test_daemon_failure_before_oryx_keeps_its_old_units_running(self) -> None:
        self.legacy_units.write_text(
            "forward-daemon@oryx.service enabled enabled\n"
            "forward-tunnel@oryx.service loaded active running Tunnel\n",
            encoding="utf-8",
        )

        install = self.install("daemon", SYSTEMCTL_FAIL="--user enable --now forward-daemon")

        self.assertNotEqual(install.returncode, 0)
        log = self.systemctl_log.read_text().splitlines()
        self.assertNotIn("--user disable --now forward-daemon@oryx.service", log)
        self.assertNotIn("--user disable --now forward-tunnel@oryx.service", log)

    def test_serve_refuses_oryx_before_tailscale_or_service_changes(self) -> None:
        self.config.parent.mkdir(parents=True)
        self.config.write_text('listen = "127.0.0.1"\npeer = "127.0.0.1"\n', encoding="utf-8")
        previous = self.config.read_bytes()
        (self.stub_dir / "tailscale").unlink()

        install = self.install("serve", STUB_HOSTNAME="oryx")

        self.assertEqual(install.returncode, 1)
        self.assertIn(
            "forward.sh serve: oryx's forward serve config is written by "
            "oryx-edge-cutover (sjawhar/dojo platform/oryx-edge)",
            install.stderr,
        )
        self.assertEqual(self.config.read_bytes(), previous)
        self.assertFalse(self.systemctl_log.exists())

    def test_oryx_preview_url_is_allowed_by_its_daemon(self) -> None:
        serve = load("config-serve-oryx.toml")
        daemon = load("config-daemon-oryx.toml")
        preview_url = f"http://{serve['listen']}:12802"
        self.assertIn(preview_url.removeprefix("http://"), daemon["allow"])


    def test_inventory_alone_adds_a_vm_without_pair_files(self) -> None:
        (self.dotfiles / "forward/hosts.toml").write_text(
            'laptop = "sami"\ndev_vms = ["sami-devbox", "new-vm"]\n', encoding="utf-8",
        )
        (self.lookups / "new-vm").write_text("100.80.0.6\n", encoding="utf-8")
        install = self.install("daemon")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertEqual(self.installed_config()["peers"], ["100.80.0.3", "100.80.0.6"])

    def test_reinstall_keeps_configuration_identical(self) -> None:
        for role in ("daemon", "serve"):
            with self.subTest(role=role):
                first = self.install(role)
                self.assertEqual(first.returncode, 0, first.stderr)
                contents = self.config.read_bytes()
                self.systemctl_log.unlink()
                second = self.install(role)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertEqual(self.config.read_bytes(), contents)
                self.assertFalse(self.config.is_symlink())
                services = ("forward-daemon", "omp-browser-relay") if role == "daemon" else ("forward-serve",)
                log = self.systemctl_log.read_text().splitlines()
                for service in services:
                    self.assertIn(f"--user restart {service}", log)

    def test_retry_restarts_daemon_after_failed_install_already_replaced_config(self) -> None:
        first = self.install("daemon")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.installed_config()["peers"], ["100.80.0.3", "100.80.0.5"])
        (self.dotfiles / "forward/hosts.toml").write_text(
            'laptop = "sami"\ndev_vms = ["sami-devbox"]\n', encoding="utf-8",
        )
        failed = self.install("daemon", SYSTEMCTL_FAIL="--user enable --now forward-daemon")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.installed_config()["peers"], ["100.80.0.3"])
        replacement = self.config.read_bytes()
        self.systemctl_log.unlink()
        retry = self.install("daemon")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.config.read_bytes(), replacement)
        self.assertIn("--user restart forward-daemon", self.systemctl_log.read_text().splitlines())

    def test_noncanonical_config_home_is_rejected_before_writes_or_service_changes(self) -> None:
        for role in ("serve", "daemon"):
            for config_home in (str(self.root / "elsewhere"), "relative"):
                with self.subTest(role=role, config_home=config_home):
                    install = self.install(role, XDG_CONFIG_HOME=config_home)
                    self.assertNotEqual(install.returncode, 0)
                    self.assertIn("XDG_CONFIG_HOME", install.stderr)
                    self.assertFalse(self.config_home.exists())
                    self.assertFalse((self.root / "elsewhere").exists())
                    self.assertFalse(self.systemctl_log.exists())

    def test_unset_config_home_uses_the_systemd_and_box_config_path(self) -> None:
        self.env.pop("XDG_CONFIG_HOME")
        install = self.install("serve")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertEqual(self.installed_config()["listen"], "100.80.0.3")

    def test_role_units_pass_canonical_config_despite_user_manager_environment(self) -> None:
        write_executable(self.dotfiles / "bin/mise", 'printf "%s\\n" "$@"')
        for role, wrapper in (("serve", "forward-serve"), ("daemon", "forward-daemon")):
            with self.subTest(role=role):
                unit = (FORWARD / f"{wrapper}.service").read_text(encoding="utf-8")
                command = next(line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart="))
                arguments = shlex.split(command.replace("%h", str(self.home)))[1:]
                self.assertEqual(arguments, ["--config", str(self.config)])
                result = subprocess.run(
                    ["bash", str(FORWARD / wrapper), *arguments],
                    env={**self.env, "XDG_CONFIG_HOME": str(self.root / "user-manager-config")},
                    capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["exec", "--", "forward", role, "--config", str(self.config)])

    def test_serve_refuses_an_unknown_vm_before_changing_config_or_units(self) -> None:
        install = self.install("serve", STUB_HOSTNAME="unknown-vm")
        self.assertNotEqual(install.returncode, 0)
        self.assertIn("unknown-vm", install.stderr)
        self.assertIn("hosts.toml", install.stderr)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.systemctl_log.exists())

    def test_failed_or_invalid_lookup_preserves_previous_config_and_services(self) -> None:
        for role, lookup in (("daemon", "sami-devbox"), ("daemon", "self"), ("serve", "sami"), ("serve", "self-vm")):
            for answer in (None, "", "not-an-ip\n", "192.0.2.3\n", "100.80.0.8\n100.80.0.9\n"):
                with self.subTest(role=role, lookup=lookup, answer=answer):
                    self.config.parent.mkdir(parents=True, exist_ok=True)
                    self.config.write_text('listen = "127.0.0.9"\n', encoding="utf-8")
                    prior = self.config.read_bytes()
                    if self.systemctl_log.exists():
                        self.systemctl_log.unlink()
                    path = self.lookups / lookup
                    original = path.read_bytes()
                    if answer is None:
                        path.unlink()
                    else:
                        path.write_text(answer, encoding="utf-8")
                    install = self.install(role)
                    path.write_bytes(original)
                    self.assertNotEqual(install.returncode, 0)
                    self.assertIn("tailscale", install.stderr)
                    self.assertIn("ip -4", install.stderr)
                    self.assertEqual(self.config.read_bytes(), prior)
                    self.assertFalse(self.systemctl_log.exists())

    def test_invalid_inventory_fails_before_writing_config_or_changing_units(self) -> None:
        inventory = self.dotfiles / "forward/hosts.toml"
        for contents in (
            'laptop = "sami"\ndev_vms = []\n',
            'laptop = "sami"\ndev_vms = ["devbox-b", "devbox-b"]\n',
            'laptop = "sami"\ndev_vms = ["bad name"]\n',
            'laptop = "sami"\ndev_vms = ["sami"]\n',
        ):
            with self.subTest(contents=contents):
                inventory.write_text(contents, encoding="utf-8")
                install = self.install("daemon")
                self.assertNotEqual(install.returncode, 0)
                self.assertIn("hosts.toml", install.stderr)
                self.assertFalse(self.config.exists())
                self.assertFalse(self.systemctl_log.exists())

    def test_duplicate_peer_address_is_not_silently_accepted(self) -> None:
        (self.dotfiles / "forward/hosts.toml").write_text(
            'laptop = "sami"\ndev_vms = ["devbox-b", "sami-devbox"]\n',
            encoding="utf-8",
        )
        (self.lookups / "sami-devbox").write_text("100.80.0.2\n", encoding="utf-8")
        install = self.install("daemon")
        self.assertNotEqual(install.returncode, 0)
        self.assertIn("devbox-b", install.stderr)
        self.assertIn("sami-devbox", install.stderr)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.systemctl_log.exists())

    def test_migration_disables_legacy_instances_without_deleting_artifacts(self) -> None:
        self.legacy_units.write_text(
            "forward-daemon@devbox-b.service enabled enabled\n"
            "forward-tunnel@sami-devbox.service loaded active running Tunnel\n"
            "forward-tunnel@retired-vm.service enabled enabled\n"
            "forward-daemon@.service disabled enabled\n",
            encoding="utf-8",
        )
        user_dir = self.home / ".config/systemd/user"
        forward_dir = self.home / ".config/forward"
        ssh_dir = self.home / ".ssh"
        user_dir.mkdir(parents=True)
        forward_dir.mkdir(parents=True)
        ssh_dir.mkdir()
        legacy = {
            path: path.read_bytes()
            for path in (self.dotfiles / "forward").glob("config-*-*.toml")
        }
        for unit in ("forward-daemon@.service", "forward-tunnel@.service"):
            (user_dir / unit).symlink_to(self.dotfiles / "forward" / unit)
        (forward_dir / "config-oryx.toml").symlink_to(self.dotfiles / "forward/config-daemon-oryx.toml")
        for name in ("config.local", "authorized_keys", "forward-tunnel"):
            (ssh_dir / name).write_text("keep me\n", encoding="utf-8")
        self.config.symlink_to(self.dotfiles / "forward/config-daemon-oryx.toml")
        install = self.install("daemon")
        self.assertEqual(install.returncode, 0, install.stderr)
        log = self.systemctl_log.read_text().splitlines()
        for unit in ("forward-daemon@devbox-b.service", "forward-tunnel@sami-devbox.service", "forward-tunnel@retired-vm.service"):
            self.assertIn(f"--user disable --now {unit}", log)
        self.assertNotIn("--user disable --now forward-daemon@.service", log)
        for path, contents in legacy.items():
            self.assertEqual(path.read_bytes(), contents)
        for unit in ("forward-daemon@.service", "forward-tunnel@.service"):
            self.assertTrue((user_dir / unit).is_symlink())
        self.assertTrue((forward_dir / "config-oryx.toml").is_symlink())
        for name in ("config.local", "authorized_keys", "forward-tunnel"):
            self.assertEqual((ssh_dir / name).read_text(), "keep me\n")
        self.assertFalse(self.config.is_symlink())

    def test_migration_allows_no_legacy_unit_files(self) -> None:
        legacy_globs = (
            "--user list-unit-files --no-legend --no-pager "
            "forward-daemon@*.service forward-tunnel@*.service"
        )

        install = self.install("daemon", SYSTEMCTL_FAIL=legacy_globs)

        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn(legacy_globs, self.systemctl_log.read_text().splitlines())

    def test_migration_reports_legacy_unit_listing_failure(self) -> None:
        legacy_globs = (
            "--user list-unit-files --no-legend --no-pager "
            "forward-daemon@*.service forward-tunnel@*.service"
        )
        systemctl_error = "Failed to connect to bus: No medium found"

        install = self.install(
            "daemon",
            SYSTEMCTL_FAIL=legacy_globs,
            SYSTEMCTL_FAIL_STDERR=systemctl_error,
        )

        self.assertEqual(install.returncode, 1)
        self.assertIn(
            "forward.sh daemon: cannot list legacy unit files; "
            "check systemctl --user before retrying migration step 2.",
            install.stderr,
        )
        self.assertIn(systemctl_error, install.stderr)

    def test_systemd_failure_does_not_report_a_successful_install(self) -> None:
        for command in ("--user enable --now forward-daemon", "--user restart forward-daemon"):
            with self.subTest(command=command):
                install = self.install("daemon", SYSTEMCTL_FAIL=command)
                self.assertNotEqual(install.returncode, 0)
                self.assertIn("forward-daemon", install.stderr)

    def test_roles_remove_only_stale_ambient_relay_configuration(self) -> None:
        for role in ("serve", "daemon"):
            with self.subTest(role=role):
                environment_dir = self.config_home / "environment.d"
                environment_dir.mkdir(parents=True, exist_ok=True)
                (environment_dir / "browser-relay.conf").write_text("BROWSER_RELAY_URL=http://stale.test\n")
                omp_dir = self.config_home / "omp"
                omp_dir.mkdir(exist_ok=True)
                overlay = omp_dir / "browser-relay.yml"
                overlay.symlink_to(self.dotfiles / "gone.yml")
                install = self.install(role)
                self.assertEqual(install.returncode, 0, install.stderr)
                self.assertFalse((environment_dir / "browser-relay.conf").exists())
                self.assertFalse(overlay.is_symlink())

    def test_shell_does_not_gain_an_ambient_relay_endpoint(self) -> None:
        shell = subprocess.run(
            ["bash", "-c", 'source "$1"; printf "%s" "${BROWSER_RELAY_URL-}"', "--", str(BASHRC)],
            capture_output=True, text=True, env=self.env, timeout=30, check=False,
        )
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(shell.stdout, "")


class ForwardOryxInstaller(ForwardInstallerHarness):
    def call_lines(self) -> list[str]:
        return self.call_log.read_text(encoding="utf-8").splitlines()

    def clear_call_log(self) -> None:
        self.call_log.write_text("", encoding="utf-8")
        self.systemctl_log.unlink(missing_ok=True)
        self.enrol_stdin.unlink(missing_ok=True)

    def reset_oryx_service_state(self) -> None:
        self.systemctl_enabled.write_text("disabled\n", encoding="utf-8")
        self.systemctl_active.write_text("inactive\n", encoding="utf-8")
        self.systemctl_main_pid.write_text("4242\n", encoding="utf-8")
        self.systemctl_timestamp.write_text("", encoding="utf-8")
        self.systemctl_timestamp_default.write_text("", encoding="utf-8")

    @staticmethod
    def systemd_timestamp(timestamp_ns: int) -> str:
        seconds, nanoseconds = divmod(timestamp_ns, 1_000_000_000)
        moment = datetime.fromtimestamp(seconds, timezone.utc)
        return (
            f"{moment.strftime('%a %Y-%m-%d %H:%M:%S')}.{nanoseconds // 1_000:06d} UTC\n"
        )

    @staticmethod
    def systemd_default_timestamp(timestamp_ns: int) -> str:
        seconds, _ = divmod(timestamp_ns, 1_000_000_000)
        moment = datetime.fromtimestamp(seconds, timezone.utc)
        return moment.strftime("%a %Y-%m-%d %H:%M:%S UTC\n")

    def set_oryx_start(self, timestamp_ns: int) -> None:
        self.systemctl_timestamp.write_text(
            self.systemd_timestamp(timestamp_ns), encoding="utf-8"
        )
        self.systemctl_timestamp_default.write_text(
            self.systemd_default_timestamp(timestamp_ns), encoding="utf-8"
        )

    def token_file(self) -> Path:
        return self.config_home / "forward" / "tunnel-oryx.env"

    def assert_no_tokens(self, *streams: tuple[str, str]) -> None:
        for stream, text in streams:
            for value in (TOKEN_ID, TOKEN_SECRET):
                self.assertFalse(value in text, f"{stream} holds the fake token")

    def assert_oryx_success(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith(
            "forward.sh daemon: oryx: ctx: personal ctx 0.3.9 at http://127.0.0.1:47820\n"
        ))

    def add_old_token_dropin(self) -> Path:
        directory = self.home / ".config/systemd/user/forward-tunnel@oryx.service.d"
        directory.mkdir(parents=True)
        token_conf = directory / "token.conf"
        token_conf.symlink_to(self.dotfiles / "forward" / "missing-token.conf")
        return token_conf

    def path_state(self, path: Path) -> tuple[int, int, int]:
        state = os.lstat(path)
        return state.st_ino, state.st_mtime_ns, stat.S_IMODE(state.st_mode)

    def test_first_run_installs_and_cuts_over_oryx(self) -> None:
        self.legacy_units.write_text(
            "forward-daemon@oryx.service enabled enabled\n"
            "forward-tunnel@oryx.service loaded active running Tunnel\n",
            encoding="utf-8",
        )
        token_conf = self.add_old_token_dropin()
        decoy = subprocess.Popen(["sleep", "300"])
        self.addCleanup(
            lambda: decoy.terminate() if decoy.poll() is None else None
        )

        result = self.install("daemon", PGREP_PIDS=str(decoy.pid))

        self.assert_oryx_success(result)
        decoy.wait(timeout=5)
        lines = self.call_lines()
        cloudflared = lines.index("cloudflared installer")
        keygen = next(index for index, line in enumerate(lines) if line.startswith("ssh-keygen [-q] [-t]"))
        enrol = lines.index("ssh [oryx] [~/.local/bin/oryx-tunnel-enrol]")
        token = lines.index(f"ssh [oryx] [{ORYX_TOKEN_COMMAND}]")
        unit_reload = next(
            index
            for index, line in enumerate(lines)
            if index > token and line == "systemctl --user daemon-reload"
        )
        daemon_disable = lines.index("systemctl --user disable --now forward-daemon@oryx.service")
        tunnel_disable = lines.index("systemctl --user disable --now forward-tunnel@oryx.service")
        start = lines.index("systemctl --user start forward-oryx")
        self.assertLess(cloudflared, keygen)
        self.assertLess(keygen, enrol)
        self.assertLess(enrol, token)
        self.assertLess(token, unit_reload)
        self.assertLess(unit_reload, daemon_disable)
        self.assertLess(daemon_disable, tunnel_disable)
        self.assertLess(tunnel_disable, start)
        self.assertEqual(
            self.enrol_stdin.read_text(encoding="utf-8"),
            "ssh-ed25519 AAAAfake oryx-tunnel\n",
        )
        token = self.token_file()
        self.assertEqual(token.read_text(encoding="utf-8"), TOKEN_FIXTURE)
        self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
        unit = self.home / ".config/systemd/user/forward-oryx.service"
        self.assertTrue(unit.is_symlink())
        self.assertEqual(unit.resolve(), self.dotfiles / "forward/forward-oryx.service")
        self.assertFalse(token_conf.exists())
        self.assertFalse(token_conf.is_symlink())
        self.assertFalse(token_conf.parent.exists())
        for step in ("cloudflared", "key", "enrol", "token", "unit", "old units", "start", "connected", "ctx"):
            self.assertIn(f"forward.sh daemon: oryx: {step}:", result.stdout)
        ctx_root = self.home / ".local/share/ctx-personal"
        self.assertEqual((ctx_root / "server-url").read_text(encoding="utf-8"), "http://127.0.0.1:47820\n")
        self.assertEqual((ctx_root / "ctx-version").read_text(encoding="utf-8"), "0.3.9\n")
        self.assertEqual(stat.S_IMODE(ctx_root.stat().st_mode), 0o700)

    def test_an_unreadable_oryx_ctx_version_fails_and_writes_no_ctx_file(self) -> None:
        """A laptop that cannot read oryx's release must not name the server: shims/ctx would then
        run no release, or the wrong one, against it."""
        for env in ({"CTX_VERSION_FAIL": "1"}, {"ORYX_CTX_VERSION": "latest"}):
            with self.subTest(env=env):
                result = self.install("daemon", **env)
                self.assertEqual(result.returncode, 1)
                self.assertIn("forward.sh daemon: oryx: ctx failed:", result.stderr)
                self.assertFalse((self.home / ".local/share/ctx-personal/server-url").exists())

    def test_second_run_keeps_every_oryx_file_unchanged(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        files = [
            self.home / ".ssh/oryx-tunnel",
            self.home / ".ssh/oryx-tunnel.pub",
            self.token_file(),
            self.home / ".config/systemd/user/forward-oryx.service",
        ]
        before = {path: self.path_state(path) for path in files}
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertEqual({path: self.path_state(path) for path in files}, before)
        self.assertEqual(
            self.enrol_stdin.read_text(encoding="utf-8"),
            "ssh-ed25519 AAAAfake oryx-tunnel\n",
        )
        lines = self.call_lines()
        self.assertFalse(any(line.startswith("ssh-keygen [-q] [-t]") for line in lines))
        self.assertFalse("systemctl --user start forward-oryx" in lines)
        self.assertFalse("systemctl --user restart forward-oryx" in lines)
        self.assertEqual(list(self.token_file().parent.glob(".tunnel-oryx-*")), [])

    def test_run_after_the_old_units_are_gone_succeeds(self) -> None:
        no_old_unit_files = (
            "--user list-unit-files --no-legend --no-pager "
            "forward-daemon@oryx.service forward-tunnel@oryx.service"
        )
        self.legacy_units.write_text(
            "forward-tunnel@oryx.service enabled enabled\n", encoding="utf-8"
        )
        self.assert_oryx_success(self.install("daemon"))
        self.legacy_units.write_text("", encoding="utf-8")
        self.clear_call_log()

        result = self.install("daemon", SYSTEMCTL_FAIL=no_old_unit_files)

        self.assert_oryx_success(result)
        self.assertFalse("systemctl --user restart forward-oryx" in self.call_lines())

    def test_old_unit_listing_failure_reports_systemctl_error(self) -> None:
        old_unit_files = (
            "--user list-unit-files --no-legend --no-pager "
            "forward-daemon@oryx.service forward-tunnel@oryx.service"
        )
        systemctl_error = "Failed to connect to bus: No medium found"

        result = self.install(
            "daemon",
            SYSTEMCTL_FAIL=old_unit_files,
            SYSTEMCTL_FAIL_STDERR=systemctl_error,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: old units failed:", result.stderr)
        self.assertIn(systemctl_error, result.stderr)

    def test_failed_enrolment_stops_before_cutover_and_retries_the_key(self) -> None:
        failed = self.install("daemon", ENROL_FAIL="1")

        self.assertEqual(failed.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: enrol failed:", failed.stderr)
        lines = self.call_lines()
        self.assertFalse(f"ssh [oryx] [{ORYX_TOKEN_COMMAND}]" in lines)
        self.assertFalse(any("disable --now forward-" in line for line in lines))
        self.assertFalse("systemctl --user start forward-oryx" in lines)
        public_key = self.home / ".ssh/oryx-tunnel.pub"
        enrolled_key = public_key.read_text(encoding="utf-8")
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertEqual(public_key.read_text(encoding="utf-8"), enrolled_key)
        self.assertEqual(self.enrol_stdin.read_text(encoding="utf-8"), enrolled_key)
        self.assertFalse(any(line.startswith("ssh-keygen [-q] [-t]") for line in self.call_lines()))

    def test_token_rotation_restarts_even_at_the_same_second(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        token = self.token_file()
        self.set_oryx_start(token.stat().st_mtime_ns)
        rotated = (
            "TUNNEL_SERVICE_TOKEN_ID=fake-id-rotated.access\n"
            "TUNNEL_SERVICE_TOKEN_SECRET=fakesecret-rotated\n"
        )
        self.token_fixture.write_text(rotated, encoding="utf-8")
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertEqual(token.read_text(encoding="utf-8"), rotated)
        self.assertEqual(self.call_lines().count("systemctl --user restart forward-oryx"), 1)

    def test_failed_rotation_retries_when_the_service_is_stale(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        rotated = (
            "TUNNEL_SERVICE_TOKEN_ID=fake-id-retry.access\n"
            "TUNNEL_SERVICE_TOKEN_SECRET=fakesecret-retry\n"
        )
        self.token_fixture.write_text(rotated, encoding="utf-8")

        failed = self.install("daemon", SYSTEMCTL_FAIL="--user restart forward-oryx")

        self.assertEqual(failed.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: start failed:", failed.stderr)
        self.assertEqual(self.token_file().read_text(encoding="utf-8"), rotated)
        self.set_oryx_start(self.token_file().stat().st_mtime_ns - 1_000_000)
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertEqual(self.call_lines().count("systemctl --user restart forward-oryx"), 1)

    def test_token_failures_preserve_the_previous_file_and_cleanup(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        token = self.token_file()
        before = self.path_state(token)
        contents = token.read_text(encoding="utf-8")

        for name, fixture, extra in (
            ("ssh failure", TOKEN_FIXTURE, {"TOKEN_FAIL": "1"}),
            ("malformed output", "TUNNEL_SERVICE_TOKEN_ID=bad\n", {}),
        ):
            with self.subTest(name=name):
                self.token_fixture.write_text(fixture, encoding="utf-8")
                self.clear_call_log()
                result = self.install("daemon", **extra)
                self.assertEqual(result.returncode, 1)
                self.assertIn("forward.sh daemon: oryx: token failed:", result.stderr)
                self.assertEqual(self.path_state(token), before)
                self.assertEqual(token.read_text(encoding="utf-8"), contents)
                self.assertEqual(list(token.parent.glob(".tunnel-oryx-*")), [])
                self.assertFalse(
                    any("disable --now forward-" in line for line in self.call_lines())
                )

    def test_no_stream_holds_a_fake_token(self) -> None:
        results = [
            self.install("daemon", SSH_CANARY="1"),
            self.install("daemon"),
            self.install("daemon", ENROL_FAIL="1"),
            self.install("daemon", TOKEN_FAIL="1"),
        ]
        self.assertIn("stub SSH canary", results[0].stderr)

        for index, result in enumerate(results):
            self.assert_no_tokens(
                (f"stdout for run {index}", result.stdout),
                (f"stderr for run {index}", result.stderr),
            )
        self.assert_no_tokens(("installer call log", self.call_log.read_text(encoding="utf-8")))

    def test_failures_after_cutover_name_the_step(self) -> None:
        self.legacy_units.write_text("forward-tunnel@oryx.service enabled enabled\n", encoding="utf-8")
        old_units = self.install(
            "daemon",
            SYSTEMCTL_FAIL="--user disable --now forward-tunnel@oryx.service",
        )
        self.assertEqual(old_units.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: old units failed:", old_units.stderr)

        self.legacy_units.write_text("", encoding="utf-8")
        self.reset_oryx_service_state()
        for local_address in ("127.0.0.1:12802", "0.0.0.0:12802", "*:12805", "[::]:12801"):
            with self.subTest(local_address=local_address):
                self.reset_oryx_service_state()
                foreign = f"LISTEN 0 4096 {local_address} 0.0.0.0:* users:((\"other\",pid=999,fd=3))"
                start = self.install("daemon", SS_ALWAYS="1", SS_LINES=foreign)
                self.assertEqual(start.returncode, 1)
                self.assertIn("forward.sh daemon: oryx: start failed:", start.stderr)
                self.assertIn(foreign, start.stderr)

        self.reset_oryx_service_state()
        other_pair = "LISTEN 0 4096 127.0.0.2:12802 0.0.0.0:* users:((\"ssh\",pid=999,fd=3))"
        not_blocked = self.install("daemon", SS_ALWAYS="1", SS_LINES=other_pair)
        self.assertIn("forward.sh daemon: oryx: start: started forward-oryx", not_blocked.stdout)
        self.assertIn("forward.sh daemon: oryx: connected failed:", not_blocked.stderr)

        self.reset_oryx_service_state()
        wrong_parent = self.install("daemon", PS_PPID="999")
        self.assertEqual(wrong_parent.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: connected failed:", wrong_parent.stderr)

        self.reset_oryx_service_state()
        no_listener = self.install("daemon", SS_LINES="")
        self.assertEqual(no_listener.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: connected failed:", no_listener.stderr)

    def test_staleness_does_not_restart_when_start_is_later_in_same_second(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        timestamp = 1_900_000_000
        token_mtime = timestamp * 1_000_000_000 + 100_000_000
        os.utime(self.token_file(), ns=(token_mtime, token_mtime))
        self.set_oryx_start(timestamp * 1_000_000_000 + 500_000_000)
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        lines = self.call_lines()
        self.assertFalse("systemctl --user start forward-oryx" in lines)
        self.assertFalse("systemctl --user restart forward-oryx" in lines)
        self.assertIn("forward.sh daemon: oryx: connected: forward-oryx is running", result.stdout)

    def test_staleness_restarts_when_file_is_later_in_same_second(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        timestamp = 1_900_000_000
        token_mtime = timestamp * 1_000_000_000 + 500_000_000
        os.utime(self.token_file(), ns=(token_mtime, token_mtime))
        self.set_oryx_start(timestamp * 1_000_000_000 + 100_000_000)
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertEqual(self.call_lines().count("systemctl --user restart forward-oryx"), 1)

    def test_a_newer_overlay_host_key_restarts_forward_oryx(self) -> None:
        for name in ("config", "known_hosts"):
            with self.subTest(overlay=name):
                self.reset_oryx_service_state()
                self.assert_oryx_success(self.install("daemon"))
                timestamp = 1_900_000_000
                for path in (self.token_file(), *self.overlay_ssh.iterdir()):
                    os.utime(path, ns=(timestamp * 1_000_000_000, timestamp * 1_000_000_000))
                changed = timestamp * 1_000_000_000 + 500_000_000
                os.utime(self.overlay_ssh / name, ns=(changed, changed))
                self.set_oryx_start(timestamp * 1_000_000_000 + 100_000_000)
                self.clear_call_log()

                result = self.install("daemon")

                self.assert_oryx_success(result)
                self.assertEqual(self.call_lines().count("systemctl --user restart forward-oryx"), 1)

    def test_without_the_overlay_the_daemon_installs_and_oryx_is_left_out(self) -> None:
        shutil.rmtree(self.dotfiles / ".secrets")

        result = self.install("daemon")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--user enable --now forward-daemon", self.systemctl_log.read_text().splitlines())
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith(
            "forward.sh daemon: oryx: not installed: the pinned host key of oryx comes from the private overlay at"
            f" {self.dotfiles}/.secrets/dotfiles, "), lines[0])
        self.assertFalse(any(line.startswith(("ssh ", "ssh-keygen ", "cloudflared")) for line in self.call_lines()),
                         self.call_lines())
        self.assertNotIn("forward.sh daemon: oryx:", result.stdout)
        self.assertFalse((self.home / ".config/systemd/user/forward-oryx.service").exists())

    def old_tunnel_masters(self, *names: str) -> list[Path]:
        """A listening ssh master socket in ~/.ssh/sockets under each of NAMES."""
        sockets = self.home / ".ssh" / "sockets"
        sockets.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        for name in names:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(str(sockets / name))
            paths.append(sockets / name)
        return paths

    def test_only_the_old_tunnel_master_the_overlay_names_is_closed(self) -> None:
        """The old tunnel's socket is tunnel-agent@<oryx's old tailnet name>, the HostKeyAlias of Host oryx in the
        overlay's ssh/config (oryx.example.ts.net in this fixture). Another master whose host only starts with
        oryx. is someone else's connection and stays open."""
        named, other = self.old_tunnel_masters("tunnel-agent@oryx.example.ts.net", "tunnel-agent@oryx.other.example")

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertIn(f"ssh [-o] [ControlPath={named}] [-O] [exit] [oryx-old]", self.call_lines())
        self.assertIn(f"forward.sh daemon: oryx: old units: closed SSH master {named}", result.stdout)
        self.assertFalse(any(str(other) in line for line in self.call_lines()), self.call_lines())
        self.assertNotIn(str(other), result.stdout)

    def test_an_overlay_ssh_config_without_the_alias_closes_no_tailnet_master(self) -> None:
        """Without the HostKeyAlias line no tunnel-agent@oryx.* socket is closed; the Cloudflare one still is."""
        (self.overlay_ssh / "config").write_text("Host oryx oryx-ssm\n  User agent\n", encoding="utf-8")
        tailnet, pcsc = self.old_tunnel_masters("tunnel-agent@oryx.example.ts.net",
                                                "tunnel-agent@oryx-pcsc.thecybermonk.com")

        result = self.install("daemon")

        self.assert_oryx_success(result)
        self.assertIn(f"ssh [-o] [ControlPath={pcsc}] [-O] [exit] [oryx-old]", self.call_lines())
        self.assertFalse(any(str(tailnet) in line for line in self.call_lines()), self.call_lines())

    def test_staleness_python_failure_stops_without_restart(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        self.set_oryx_start(time.time_ns() + 60_000_000_000)
        self.clear_call_log()
        write_executable(
            self.stub_dir / "python3",
            '''if [[ "$#" -eq 11 && "$1" == -I && "$2" == - &&
    "$3" =~ ^[A-Z][a-z]{2}\\ [0-9]{4}-[0-9]{2}-[0-9]{2}\\ [0-9]{2}:[0-9]{2}:[0-9]{2}\\.[0-9]{6}\\ UTC$ ]]; then
    printf 'Traceback (most recent call last): unexpected test failure\\n' >&2
    exit 1
fi
exec /usr/bin/python3 "$@"''',
        )

        result = self.install("daemon")

        self.assertEqual(result.returncode, 1)
        self.assertIn("forward.sh daemon: oryx: start failed:", result.stderr)
        self.assertFalse(any("restart forward-oryx" in line for line in self.call_lines()))

    def test_staleness_ignores_calendar_in_installer_working_directory(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        cwd = self.root / "installer-cwd"
        cwd.mkdir()
        (cwd / "calendar.py").write_text(
            'raise RuntimeError("calendar must not be imported from the working directory")\n',
            encoding="utf-8",
        )
        started = time.time_ns()
        self.set_oryx_start(started)
        token_mtime = started + 1_000_000
        os.utime(self.token_file(), ns=(token_mtime, token_mtime))
        self.clear_call_log()

        result = self.install("daemon", cwd=cwd)

        self.assert_oryx_success(result)
        self.assertEqual(self.call_lines().count("systemctl --user restart forward-oryx"), 1)

    def test_already_running_and_fresh_stays_running(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        self.systemctl_enabled.write_text("enabled\n", encoding="utf-8")
        self.systemctl_active.write_text("active\n", encoding="utf-8")
        self.set_oryx_start(time.time_ns() + 60_000_000_000)
        self.clear_call_log()

        result = self.install("daemon")

        self.assert_oryx_success(result)
        lines = self.call_lines()
        self.assertFalse("systemctl --user start forward-oryx" in lines)
        self.assertFalse("systemctl --user restart forward-oryx" in lines)
        self.assertIn("forward.sh daemon: oryx: connected: forward-oryx is running", result.stdout)

    def test_pgrep_pattern_matches_only_the_old_tunnel_processes(self) -> None:
        self.assert_oryx_success(self.install("daemon"))
        expected = f"pgrep [-u] [{os.getuid()}] [-x] [-f] [ssh -N -f oryx(-cf)?-tunnel]"
        self.assertIn(expected, self.call_lines())

        processes = [
            subprocess.Popen(["perl", "-e", f'$0 = "{name}"; sleep 300;'])
            for name in (
                "ssh -N -f oryx-tunnel",
                "ssh -N -f oryx-cf-tunnel",
                "ssh -N -f oryx-tunnel-x",
            )
        ]
        try:
            time.sleep(0.1)
            result = subprocess.run(
                [
                    "pgrep",
                    "-x",
                    "-f",
                    "ssh -N -f oryx(-cf)?-tunnel",
                    "-P",
                    str(os.getpid()),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            matched = {int(value) for value in result.stdout.splitlines()}
            self.assertTrue(processes[0].pid in matched)
            self.assertTrue(processes[1].pid in matched)
            self.assertFalse(processes[2].pid in matched)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)

def preview_host(address: str) -> str:
    """How a preview URL's host reaches the allowlist: IPv6 keeps its brackets."""
    return f"[{address}]" if ":" in address else address


def preview_entries(allow: list[str], devbox_listen: str) -> set[str]:
    """Allow entries for a pair's preview host, the devbox's listen address: bare, or pinned to the preview port 12802."""
    host = preview_host(devbox_listen)
    return set(allow) & {host, f"{host}:12802"}


def load(name: str) -> dict:
    return tomllib.loads((FORWARD / name).read_text(encoding="utf-8"))


DEFAULT_PORTS = {"bridge_port": 12801, "relay_port": 12803, "pcsc_port": 12804, "grant_port": 12805, "pulse_port": 12806}


def port(config: dict, key: str) -> int:
    return config.get(key, DEFAULT_PORTS[key])


def is_tunnel(config: dict) -> bool:
    """A tunnelled pair listens on loopback and travels over forward-tunnel@<pair>."""
    return config["listen"].startswith("127.")


class CommittedLegacyForwardPairs(unittest.TestCase):
    """The committed pairs (oryx's, the one tunnelled pair) stay internally consistent, and a pair's
    laptop daemon keeps the URL policy every generated daemon config takes from daemon-policy.toml."""

    def pairs(self) -> list[tuple[str, str]]:
        pairs = []
        for serve in sorted(FORWARD.glob("config-serve-*.toml")):
            host = serve.name.removeprefix("config-serve-").removesuffix(".toml")
            pairs.append((serve.name, f"config-daemon-{host}.toml"))
        return pairs

    def test_each_devbox_and_laptop_daemon_trust_each_other(self) -> None:
        daemons = {daemon_name for _, daemon_name in self.pairs()}
        self.assertEqual({path.name for path in FORWARD.glob("config-daemon-*.toml")}, daemons, "a laptop daemon has no devbox side")
        for serve_name, daemon_name in self.pairs():
            with self.subTest(pair=serve_name):
                self.assertTrue((FORWARD / daemon_name).is_file(), f"{serve_name} has no laptop side {daemon_name}")
                serve, daemon = load(serve_name), load(daemon_name)
                if is_tunnel(daemon):
                    self.assertEqual((serve["peer"], daemon["peer"]), ("127.0.0.1", "127.0.0.1"))
                    self.assertEqual(serve["listen"], daemon["listen"])
                else:
                    self.assertEqual(serve["peer"], daemon["listen"])
                    self.assertEqual(serve["listen"], daemon["peer"])
                for key in DEFAULT_PORTS:
                    self.assertEqual(port(serve, key), port(daemon, key), key)

    def test_laptop_daemons_share_one_url_policy(self) -> None:
        """Every pair's daemon has daemon-policy.toml's URL policy; only its own preview host differs."""
        pairs = self.pairs()
        self.assertTrue(pairs, "nothing to compare")
        policy = load("daemon-policy.toml")
        for serve_name, daemon_name in pairs:
            with self.subTest(pair=daemon_name):
                daemon = load(daemon_name)
                own = preview_entries(daemon["allow"], load(serve_name)["listen"])
                self.assertTrue(own, f"{daemon_name} does not allow its own preview host")
                for key in ("mode", "opener", "clipboard"):
                    self.assertEqual(daemon[key], policy[key], key)
                self.assertEqual(set(daemon["allow"]) - own, set(policy["allow"]))


if __name__ == "__main__":
    unittest.main()
