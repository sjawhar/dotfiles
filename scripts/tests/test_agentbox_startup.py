#!/usr/bin/env python3
"""Box startup changes only its own home directories, before user processes start."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
ENTRYPOINT = DOTFILES / "agentbox" / "entrypoint.sh"
SSH_CONFIG = DOTFILES / "agentbox" / "box-ssh-config"
MISE_TRUST_MARKER = "# mise trusts this box's own directory"
# The real mise, as the tests find it on sami-devbox and in CI (the checkout's bin/), else on PATH.
MISE = next((str(p) for p in (DOTFILES / "bin" / "mise",) if os.access(p, os.X_OK)), None) or shutil.which("mise")


def mise_trust_block() -> str:
    """The entrypoint's mise trust step alone, so the tests need no container."""
    text = ENTRYPOINT.read_text()
    assert MISE_TRUST_MARKER in text, "the mise trust step is no longer findable in agentbox/entrypoint.sh"
    return MISE_TRUST_MARKER + text.split(MISE_TRUST_MARKER, 1)[1].split("# The session's HOME starts empty", 1)[0]


# setpriv as the session user: the tests already run as one, so the stub runs what follows `env`.
SETPRIV = 'setpriv() { while [ "$1" != env ]; do shift; done; "$@"; }\n'


class AgentboxStartup(unittest.TestCase):
    def test_passwd_home_precedes_home_ownership_and_mounts_are_not_chowned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            own = home / ".config"
            mounted = home / ".gcloud"
            own.mkdir(parents=True)
            (mounted / "sdk").mkdir(parents=True)
            # Both directories have the same st_dev. Bind mounts cannot be detected by device.
            self.assertEqual(own.stat().st_dev, mounted.stat().st_dev)
            prefix = ENTRYPOINT.read_text().split("mkdir -p /var/log", 1)[0]
            setup = r'''
getent() { printf 'ubuntu:x:1000:1000::/home/ubuntu:/bin/bash\n'; }
usermod() { printf 'usermod %s\n' "$*" >>"$EVENTS"; }
chown() { printf 'chown %s\n' "$*" >>"$EVENTS"; }
findmnt() { printf '%s\n' "$FINDMNT_JSON"; }
'''
            events = root / "events"
            result = subprocess.run(
                ["bash"], input=setup + prefix, capture_output=True, text=True, timeout=30,
                env={**os.environ, "HOME": str(home), "EVENTS": str(events),
                     "FINDMNT_JSON": json.dumps({"filesystems": [{"target": str(home)}, {"target": str(mounted)}]}),
                     "AGENTBOX_USER": "ubuntu", "AGENTBOX_IMDS_FORWARDER": "172.31.0.1:8169",
                     "AGENTBOX_ENVOY_FORWARDER": "172.31.0.1:9020"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = events.read_text().splitlines()
            self.assertEqual(lines[0], f"usermod -d {home} ubuntu")
            self.assertIn(f"chown ubuntu:ubuntu {own}", lines)
            self.assertFalse(any(str(mounted) in line for line in lines), lines)

    def test_ssh_config_gives_the_user_its_parent_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir()
            binary = root / "bin"
            binary.mkdir()
            chown = binary / "chown"
            chown.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >>"$EVENTS"\n')
            chown.chmod(0o755)
            events = root / "events"
            result = subprocess.run(
                [str(SSH_CONFIG), str(home), "ubuntu"], capture_output=True, text=True, timeout=30,
                env={**os.environ, "PATH": f"{binary}:/usr/bin:/bin", "EVENTS": str(events),
                     "AGENTBOX_SSH_SYSTEM_DIR": str(root / "etc")},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = events.read_text().splitlines()
            self.assertIn(f"ubuntu:ubuntu {home}/.ssh {home}/.ssh/config.d", lines)

    def test_docker_startup_preserves_host_routes_and_context(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            docker_dir = root / ".docker"
            docker_dir.mkdir()
            original = {
                "auths": {"ghcr.io": {"auth": "fixture-only"}},
                "credsStore": "host-store",
                "credHelpers": {"private.example": "host-helper"},
                "currentContext": "host-context",
            }
            config = docker_dir / "config.json"
            config.write_text(json.dumps(original))
            binary = root / "bin"
            binary.mkdir()
            for name in ("docker-credential-secretsd", "docker-credential-gcloud"):
                helper = binary / name
                helper.write_text("#!/bin/sh\nexit 0\n")
                helper.chmod(0o755)
            source = ENTRYPOINT.read_text()
            block = source.split("# Private agent-c images:", 1)[1].split("# A mounted host SSH", 1)[0]
            # Restore the opening comment after extracting the production startup block.
            block = "# Private agent-c images:" + block
            setup = r'''
setpriv() { while [ "$1" != env ]; do shift; done; "$@"; }
secrets() { echo unexpected-login >&2; return 1; }
'''
            result = subprocess.run(
                ["bash"], input=setup + block, capture_output=True, text=True, timeout=30,
                env={**os.environ, "HOME": str(root), "PATH": f"{binary}:/usr/bin:/bin",
                     "AGENTBOX_USER": "ubuntu", "AGENTBOX_CRED_HELPERS":
                     '{"us-west1-docker.pkg.dev":"gcloud"}'},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(config.read_text()), original)
            self.assertNotIn("unexpected-login", result.stderr)
            self.assertNotIn("ghcr.io login failed", result.stderr)

    def test_shared_ssh_startup_leaves_host_state_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            ssh = home / ".ssh"
            ssh.mkdir(parents=True)
            config = ssh / "config"
            config.write_text("Host custom\n  Port 2222\n")
            config.chmod(0o640)
            (ssh / "sami-rocqperf").write_text("fixture key")
            before = {path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                      for path in ssh.iterdir()}
            binary = root / "bin"
            binary.mkdir()
            chown = binary / "chown"
            chown.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >>"$EVENTS"\n')
            chown.chmod(0o755)
            events = root / "events"
            result = subprocess.run(
                [str(SSH_CONFIG), str(home), "ubuntu"], capture_output=True, text=True, timeout=30,
                env={**os.environ, "PATH": f"{binary}:/usr/bin:/bin", "EVENTS": str(events),
                     "AGENTBOX_SSH_SYSTEM_DIR": str(root / "etc"), "AGENTBOX_SSH_SHARED": "1",
                     "XDG_RUNTIME_DIR": str(root / "runtime")},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            after = {path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                     for path in ssh.iterdir()}
            self.assertEqual(after, before)
            self.assertNotIn(str(ssh), events.read_text())
            generated = (root / "etc/50-agentbox-sami-rocqperf.conf").read_text()
            self.assertIn(f"IdentityFile {ssh}/sami-rocqperf", generated)

    def test_an_empty_home_gets_the_image_users_bashrc_and_an_existing_one_is_kept(self) -> None:
        """omp's bash tool reads its functions from ~/.bashrc alone, and a box's HOME starts empty:
        the image user's .bashrc, which gives a shell mise's not-found handler, is copied there."""
        marker = "# The session's HOME starts empty"
        block = marker + ENTRYPOINT.read_text().split(marker, 1)[1].split("# The session runs as", 1)[0]
        setup = 'install() { printf "install %s\\n" "$*" >>"$EVENTS"; }\n'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = root / "events"
            env = {**os.environ, "HOME": str(root), "EVENTS": str(events), "AGENTBOX_USER": "ubuntu"}
            result = subprocess.run(["bash"], input=setup + block, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(events.read_text().splitlines(),
                             [f"install -m 0644 -o ubuntu -g ubuntu /opt/agentbox/bashrc {root}/.bashrc"])
            events.unlink()
            (root / ".bashrc").write_text("the session's own\n")
            result = subprocess.run(["bash"], input=setup + block, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(events.exists(), "an existing ~/.bashrc was replaced")

    @unittest.skipUnless(MISE, "no mise binary in bin/ or on PATH")
    def test_mise_trusts_the_boxs_own_directory_and_no_other_path(self) -> None:
        """A clone in the box's own directory loads its mise config after startup; a path outside it
        stays untrusted, and the global config keeps its own roots. Control first: the same clone
        is refused before the step runs, so the check can fail."""
        assert MISE is not None
        mise = MISE
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            (home / "src").mkdir(parents=True)
            workspace = root / "boxes" / "agentbox-trusttest"
            clone, outside = workspace / "repo", root / "elsewhere" / "repo"
            for directory in (clone, outside):
                directory.mkdir(parents=True)
                (directory / "mise.toml").write_text('[env]\nAGENTBOX_TRUST_PROBE = "loaded"\n')
            config = root / "global.toml"
            # The image's global config in small: paranoid, trusting its own roots only.
            config.write_text('[settings]\nparanoid = true\ntrusted_config_paths = ["~/src"]\n')
            env = {k: v for k, v in os.environ.items() if not k.startswith("MISE_")}
            env |= {"HOME": str(home), "PATH": f"{Path(mise).parent}:/usr/bin:/bin",
                    "MISE_DATA_DIR": str(root / "data"), "MISE_GLOBAL_CONFIG_FILE": str(config),
                    "AGENTBOX_USER": "ubuntu", "AGENTBOX_WORKSPACE": str(workspace)}

            def mise_env(directory: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run([mise, "env", "-s", "bash"], cwd=directory, env=env,
                                      capture_output=True, text=True, timeout=60)

            before = mise_env(clone)
            self.assertNotEqual(before.returncode, 0, before.stdout)
            self.assertIn("not trusted", before.stderr)

            result = subprocess.run(["bash"], input=SETPRIV + mise_trust_block(), capture_output=True,
                                    text=True, timeout=60, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("agentbox:", result.stderr)

            trusted = mise_env(clone)
            self.assertEqual(trusted.returncode, 0, trusted.stderr)
            self.assertIn("AGENTBOX_TRUST_PROBE=loaded", trusted.stdout)
            untrusted = mise_env(outside)
            self.assertNotEqual(untrusted.returncode, 0, untrusted.stdout)
            self.assertIn("not trusted", untrusted.stderr)
            paths = subprocess.run([mise, "settings", "get", "trusted_config_paths"], cwd="/", env=env,
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(paths.returncode, 0, paths.stderr)
            trusted_paths: list[str] = json.loads(paths.stdout)
            self.assertEqual(sorted(trusted_paths), sorted(["~/src", str(workspace)]))

    def test_a_missing_workspace_or_a_failed_mise_is_said_and_startup_goes_on(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls, stubs = root / "calls", root / "bin"
            stubs.mkdir()
            # An executable, not a shell function: the step runs mise through `env`.
            stub = ('#!/bin/sh\nprintf "%s|%s|%s\\n" "$PWD" "$MISE_GLOBAL_CONFIG_FILE" "$*" >>"$CALLS"\n'
                    + 'echo "mise ERROR read-only file" >&2\nexit 1\n')
            (stubs / "mise").write_text(stub)
            (stubs / "mise").chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MISE_", "AGENTBOX_"))}
            # CALLS reaches the stub because the test's setpriv keeps the environment; the real one resets it.
            env |= {"HOME": str(root), "PATH": f"{stubs}:/usr/bin:/bin", "CALLS": str(calls),
                    "AGENTBOX_USER": "ubuntu", "MISE_GLOBAL_CONFIG_FILE": "/opt/mise/config.toml"}
            block = mise_trust_block() + "echo after\n"
            result = subprocess.run(["bash"], input=SETPRIV + block, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual((result.returncode, result.stdout), (0, "after\n"), result.stderr)
            self.assertIn("AGENTBOX_WORKSPACE is not set, so mise trusts no clone in this box", result.stderr)
            self.assertFalse(calls.exists(), "mise ran with no workspace to trust")
            result = subprocess.run(["bash"], input=SETPRIV + block, capture_output=True, text=True, timeout=30,
                                    env={**env, "AGENTBOX_WORKSPACE": "/boxes/agentbox-t"})
            self.assertEqual((result.returncode, result.stdout), (0, "after\n"), result.stderr)
            self.assertEqual(calls.read_text(),
                             "/|/opt/mise/config.toml|settings add trusted_config_paths /boxes/agentbox-t\n")
            self.assertIn("mise does not trust /boxes/agentbox-t", result.stderr)
            self.assertIn("mise ERROR read-only file", result.stderr)

    def test_agentbox_does_not_add_a_metadata_firewall(self) -> None:
        self.assertNotIn("iptables -I DOCKER-USER", ENTRYPOINT.read_text())


if __name__ == "__main__":
    unittest.main()
