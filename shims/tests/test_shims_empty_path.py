#!/usr/bin/env python3
"""Ten shims run their real tool, or give their own error, when PATH is empty or holds none of the utilities they call.

On 2027-01-01, run as `env -i PATH= HOME=<dir> shims/<name>`, shims/az, bq, secrets, ssh-keygen, gcloud, gws and dispatch
exited 127 because readlink or dirname was not found; shims/systemd-run printed the same errors before its own; and
shims/pyright and shims/basedpyright never ended: their walk up from the working directory to a .venv repeated a failed
dirname without end. With a PATH of the shims dir and a dir holding only the real tool, shims/bq and shims/systemd-run
found no readlink, took themselves for the real tool and ran themselves again without end. PR #1092 fixed shims/pulumi
the same way: the shims now run readlink, dirname and the other utilities they call with `command -p`, from the
system's default path.

Technique: stand-in real tools that print their arguments, put where each shim looks: past the shim's own entry on
PATH, behind a stand-in mise under DOTFILES_DIR, in the Cloud SDK's place under HOME, or beside a copy of the shim. Each
case runs the shim in a cgroup under a timeout (BoundedTestCase.launch), so a shim that loops fails the case instead of
running on.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
TIMEOUT = 30
SESSION = "01a27c74-0000-7000-8000-000000000000"


def stand_in(path: Path, label: str) -> Path:
    """A stand-in real tool at PATH that prints LABEL and its arguments."""
    return write_executable(path, f'#!/bin/sh\nprintf "%s\\n" "{label} $*"\n')


class ShimsWithAnEmptyPath(BoundedTestCase):
    dotfiles: Path = Path()
    real: Path = Path()
    work: Path = Path()
    empty: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.dotfiles, self.real, self.work, self.empty = (
            self.root / name for name in ("dotfiles", "real", "work", "empty"))
        for directory in (self.real, self.work, self.empty):
            directory.mkdir()
        _ = write_executable(self.dotfiles / "bin" / "mise", (
            "#!/bin/sh\n"
            f"real={shlex.quote(str(self.real))}\n"
            'case "${1-}" in\n'
            '    which) for arg; do [ -f "$real/$arg" ] && [ -x "$real/$arg" ] && { printf "%s\\n" "$real/$arg"; exit 0; }; done ;;\n'
            '    exec) printf "%s\\n" "mise $*"; exit 0 ;;\n'
            "esac\n"
            "exit 1\n"))

    def run_shim(self, shim: Path, *args: str, path: str, cwd: Path | None = None,
                 **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": path,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "DOTFILES_DIR": str(self.dotfiles),
            "MISE_DATA_DIR": str(self.root / "mise"),
            **extra,
        }
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            [str(shim), *args], cwd=cwd or self.work, env=env, timeout=TIMEOUT)

    def past_own_entry(self) -> str:
        """A PATH of the shims dir, then a dir that holds only the stand-in real tools: none of the utilities a shim
        calls is on it."""
        return f"{SHIMS}:{self.real}"

    def assert_ran(self, result: subprocess.CompletedProcess[str], stdout: str) -> None:
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, stdout, ""))

    def copy_shim(self, name: str) -> Path:
        """A copy of shims/NAME in DOTFILES_DIR/shims, where it finds its package relative to itself."""
        (self.dotfiles / "shims").mkdir(exist_ok=True)
        return Path(shutil.copy2(SHIMS / name, self.dotfiles / "shims" / name))

    def test_az_runs_the_real_az_and_keeps_its_refusal_of_a_user_login(self) -> None:
        _ = write_executable(self.real / "az", '#!/bin/sh\nprintf "%s\\n" "az $* config=${AZURE_CONFIG_DIR-unset}"\n')
        for path in ("", self.past_own_entry()):
            with self.subTest(path=path):
                self.assert_ran(self.run_shim(SHIMS / "az", "account", "show", path=path),
                                "az account show config=unset\n")
        (self.home / ".azure").mkdir()
        _ = (self.home / ".azure" / "azureProfile.json").write_text(
            '{"subscriptions": [{"user": {"name": "person@example.com", "type": "user"}}]}', encoding="utf-8")
        for path in ("", self.past_own_entry()):
            with self.subTest(path=path, agent=True):
                result = self.run_shim(SHIMS / "az", "account", "show", path=path, OMP_SESSION_ID=SESSION,
                                       GCE_METADATA_HOST="127.0.0.1:9")
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertIn("holds no box identity", result.stderr)

    def test_bq_runs_the_real_bq(self) -> None:
        _ = stand_in(self.home / ".gcloud" / "google-cloud-sdk" / "bin" / "bq", "sdk bq")
        _ = stand_in(self.real / "bq", "bq")
        self.assert_ran(self.run_shim(SHIMS / "bq", "version", path=""), "sdk bq version\n")
        self.assert_ran(self.run_shim(SHIMS / "bq", "version", path=self.past_own_entry()), "bq version\n")

    def test_secrets_runs_the_real_secrets(self) -> None:
        _ = stand_in(self.real / "secrets", "secrets")
        for path in ("", self.past_own_entry()):
            with self.subTest(path=path):
                self.assert_ran(self.run_shim(SHIMS / "secrets", "list", path=path), "secrets list\n")

    def test_ssh_keygen_runs_the_real_ssh_keygen_or_says_there_is_none(self) -> None:
        _ = write_executable(self.real / "ssh-keygen",
                             '#!/bin/sh\nprintf "%s\\n" "ssh-keygen $* sock=${SSH_AUTH_SOCK-unset}"\n')
        result = self.run_shim(SHIMS / "ssh-keygen", "-Y", "sign", path="")
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (127, "", "shims/ssh-keygen: no real ssh-keygen on PATH\n"))
        self.assert_ran(self.run_shim(SHIMS / "ssh-keygen", "-Y", "sign", path=self.past_own_entry(),
                                      SSH_AUTH_SOCK="/tmp/agent.sock"), "ssh-keygen -Y sign sock=unset\n")

    def test_gcloud_runs_the_real_gcloud_and_keeps_its_refusal_of_a_persons_login(self) -> None:
        _ = stand_in(self.home / ".gcloud" / "google-cloud-sdk" / "bin" / "gcloud", "sdk gcloud")
        _ = stand_in(self.real / "gcloud", "gcloud")
        for args in (["version"], ["config", "list"]):
            for path, label in (("", "sdk gcloud"), (self.past_own_entry(), "gcloud")):
                with self.subTest(args=args, path=path):
                    self.assert_ran(self.run_shim(SHIMS / "gcloud", *args, path=path), f"{label} {' '.join(args)}\n")
        configurations = self.home / ".config" / "gcloud" / "configurations"
        configurations.mkdir(parents=True)
        _ = (configurations.parent / "active_config").write_text("theorem", encoding="utf-8")
        _ = (configurations / "config_theorem").write_text("[core]\naccount = person@example.com\n", encoding="utf-8")
        _ = (configurations / "config_default").write_text("[core]\n", encoding="utf-8")
        for path in ("", self.past_own_entry()):
            with self.subTest(path=path, agent=True):
                result = self.run_shim(SHIMS / "gcloud", "compute", "instances", "list", path=path,
                                       OMP_SESSION_ID=SESSION)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertIn("REFUSED in an agent session", result.stderr)
                self.assertIn("person@example.com", result.stderr)

    def test_gws_runs_its_package_wrapper(self) -> None:
        shim = self.copy_shim("gws")
        os.symlink("gws", shim.parent / "gwscli")
        for name in ("gws", "gwscli"):
            _ = stand_in(self.dotfiles / "omp/plugins/node_modules/gws-accounts/bin" / name, f"wrapper {name}")
            for path in ("", str(self.empty)):
                with self.subTest(name=name, path=path):
                    self.assert_ran(self.run_shim(shim.parent / name, "drive", "about", path=path),
                                    f"wrapper {name} drive about\n")

    def test_dispatch_runs_its_package_cli(self) -> None:
        shim = self.copy_shim("dispatch")
        _ = stand_in(self.dotfiles / "omp/plugins/node_modules/@sjawhar/pi-envoy/bin/dispatch", "dispatch cli")
        for path in ("", str(self.empty)):
            with self.subTest(path=path):
                self.assert_ran(self.run_shim(shim, "read", "X-1", path=path), "dispatch cli read X-1\n")

    def test_systemd_run_runs_the_real_systemd_run_or_says_there_is_none(self) -> None:
        _ = stand_in(self.real / "systemd-run", "systemd-run")
        no_box = str(self.root / "no-box-identity")
        result = self.run_shim(SHIMS / "systemd-run", "--version", path="", AGENTBOX_IDENTITY_FILE=no_box)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", "shims/systemd-run: no real systemd-run on PATH\n"))
        self.assert_ran(self.run_shim(SHIMS / "systemd-run", "--version", path=self.past_own_entry(),
                                      AGENTBOX_IDENTITY_FILE=no_box), "systemd-run --version\n")

    def assert_reaches_basedpyright(self, shim: str) -> None:
        """SHIM, run two directories below work/, runs mise's basedpyright, then work/.venv's once it exists."""
        below = self.work / "a" / "b"
        below.mkdir(parents=True)
        for directory in (below, *below.parents):
            self.assertFalse((directory / ".venv/bin/basedpyright").exists(),
                             f"{directory}/.venv/bin/basedpyright would answer for mise's")
        for path in ("", str(self.empty)):
            with self.subTest(path=path):
                self.assert_ran(self.run_shim(SHIMS / shim, "--version", path=path, cwd=below),
                                "mise exec npm:basedpyright -- basedpyright --version\n")
        _ = stand_in(self.work / ".venv/bin/basedpyright", "venv basedpyright")
        for path in ("", str(self.empty)):
            with self.subTest(path=path, venv=True):
                self.assert_ran(self.run_shim(SHIMS / shim, "--version", path=path, cwd=below),
                                "venv basedpyright --version\n")

    def test_pyright_runs_a_basedpyright(self) -> None:
        self.assert_reaches_basedpyright("pyright")

    def test_basedpyright_runs_a_basedpyright(self) -> None:
        self.assert_reaches_basedpyright("basedpyright")
