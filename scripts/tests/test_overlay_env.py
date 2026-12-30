"""Tests of scripts/overlay-env.sh and of the readers of the secrets broker's address.

The private overlay is $DOTFILES_DIR/.secrets/dotfiles. A value it holds is read only through
overlay-env.sh. A caller's own value wins. Without the value, a required reader stops and says
where the value comes from; it never carries on with a value of its own.

Each case builds a scratch DOTFILES_DIR that holds the files under test (copied from this
checkout) and, when the case wants one, an overlay env.sh with neutral values.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
OVERLAY_ENV = DOTFILES / "scripts/overlay-env.sh"
BROKER_URL = DOTFILES / "agent-secrets/broker-url.sh"
INSTALLER = DOTFILES / "installers/agent-secrets.sh"
UNIT = DOTFILES / "agent-secrets/agent-secrets-helper.service"
MISSING = "comes from the private overlay at"
URL = "https://broker.example.test"


class Scratch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.dotfiles = self.home / ".dotfiles"
        for rel in ("scripts/overlay-env.sh", "agent-secrets/broker-url.sh", "agent-secrets/agent-secrets-helper.service",
                    "agent-secrets/agent-secrets-helper", "installers/agent-secrets.sh", "installers/lib.sh"):
            target = self.dotfiles / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(DOTFILES / rel, target)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "DOTFILES_DIR": str(self.dotfiles),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def overlay(self, text: str) -> Path:
        path = self.dotfiles / ".secrets/dotfiles/env.sh"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def env_local(self, text: str) -> None:
        path = self.home / ".config/agent-secrets/env.local"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_sh(self, shell: str, script: str, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([shell, "-c", script, "_", *args], env={**self.env, **extra},
                              capture_output=True, text=True, check=False)


class OverlayEnvTest(Scratch):
    VALUE = '. "$1"; dotfiles_overlay_value "$2"; echo "rc=$?"'

    def value(self, name: str, shell: str = "sh", **extra: str) -> tuple[str, str]:
        done = self.run_sh(shell, self.VALUE, str(OVERLAY_ENV), name, **extra)
        return done.stdout, done.stderr

    def test_reads_a_value_without_running_the_file(self) -> None:
        marker = self.root / "ran"
        self.overlay(f'# comment\nA=one\nB="two words"\n$(touch {marker})\nC=x$(touch {marker})\n')
        for shell in ("sh", "bash"):
            self.assertEqual(self.value("A", shell), ("one\nrc=0\n", ""))
            self.assertEqual(self.value("B", shell), ("two words\nrc=0\n", ""))
            self.assertEqual(self.value("C", shell), (f"x$(touch {marker})\nrc=0\n", ""))
        self.assertFalse(marker.exists())

    def test_a_missing_name_or_file_is_status_1(self) -> None:
        self.assertEqual(self.value("A"), ("rc=1\n", ""))
        self.overlay("A=one\n")
        self.assertEqual(self.value("Z"), ("rc=1\n", ""))

    def test_an_empty_value_is_present_on_any_line(self) -> None:
        for text in ("A=1\nB=\n", "B=\nA=1\n", "A=1\nB="):
            self.overlay(text)
            for shell in ("sh", "bash"):
                self.assertEqual(self.value("B", shell), ("\nrc=0\n", ""), (text, shell))

    def test_env_exports_only_what_the_caller_lacks(self) -> None:
        self.overlay("A=overlay\nB=overlay\nC=overlay\n")
        script = '. "$1"; dotfiles_overlay_env; echo "rc=$? A=$A B=$B C=$C"; sh -c \'echo "child C=$C"\''
        done = self.run_sh("sh", script, str(OVERLAY_ENV), A="caller", B="")
        self.assertEqual(done.stdout, "rc=0 A=caller B=overlay C=overlay\nchild C=overlay\n")

    def test_env_is_status_1_without_env_sh(self) -> None:
        done = self.run_sh("sh", '. "$1"; dotfiles_overlay_env; echo "rc=$?"', str(OVERLAY_ENV))
        self.assertEqual(done.stdout, "rc=1\n")

    def test_missing_names_what_and_where(self) -> None:
        done = self.run_sh("sh", '. "$1"; dotfiles_overlay_missing "THE_NAME"', str(OVERLAY_ENV))
        self.assertEqual(done.stdout, "")
        self.assertIn(f"THE_NAME {MISSING} {self.dotfiles}/.secrets/dotfiles", done.stderr)
        self.assertIn(f"git -C {self.dotfiles}/.secrets pull --ff-only", done.stderr)


class OverlayParserTest(Scratch):
    """A line of env.sh counts only as NAME=value with NAME a shell name ([A-Za-z_][A-Za-z0-9_]*), and
    the last line of a NAME wins in dotfiles_overlay_value and dotfiles_overlay_env alike, as systemd's
    EnvironmentFile= and a shell that sources the file both take it. Each case runs under sh and bash."""

    VALUE: str = '. "$1"; dotfiles_overlay_value "$2"; echo "rc=$?"'
    EXPORTED: str = '. "$1"; dotfiles_overlay_env; sh -c \'echo "$0=[${WORD-unset}] VALUE=[${VALUE-unset}]"\' "rc=$?"'

    def test_a_line_without_an_equals_sign_is_no_value(self) -> None:
        _ = self.overlay("VALUE\nexport WORD\n1WORD=digit\nWORD=one\n")
        for shell in ("sh", "bash"):
            for name in ("VALUE", "export WORD", "1WORD"):
                done = self.run_sh(shell, self.VALUE, str(OVERLAY_ENV), name)
                self.assertEqual((done.stdout, done.stderr), ("rc=1\n", ""), (shell, name))
            done = self.run_sh(shell, self.VALUE, str(OVERLAY_ENV), "WORD")
            self.assertEqual(done.stdout, "one\nrc=0\n", shell)
            done = self.run_sh(shell, self.EXPORTED, str(OVERLAY_ENV))
            self.assertEqual((done.stdout, done.stderr), ("rc=0=[one] VALUE=[unset]\n", ""), shell)

    def test_the_last_line_of_a_name_wins_in_both_readers(self) -> None:
        for text, want in (("WORD=first\nOTHER=x\nWORD=last\n", "last"), ("WORD=first\nWORD=\n", "")):
            _ = self.overlay(text)
            for shell in ("sh", "bash"):
                done = self.run_sh(shell, self.VALUE, str(OVERLAY_ENV), "WORD")
                self.assertEqual(done.stdout, f"{want}\nrc=0\n", (text, shell))
                done = self.run_sh(shell, self.EXPORTED, str(OVERLAY_ENV))
                self.assertEqual(done.stdout, f"rc=0=[{want}] VALUE=[unset]\n", (text, shell))

    def test_the_callers_value_still_wins_over_every_line_of_its_name(self) -> None:
        _ = self.overlay("WORD=first\nWORD=last\n")
        for shell in ("sh", "bash"):
            done = self.run_sh(shell, self.EXPORTED, str(OVERLAY_ENV), WORD="caller")
            self.assertEqual(done.stdout, "rc=0=[caller] VALUE=[unset]\n", shell)


class BrokerUrlTest(Scratch):
    READ = '. "$1"; rc=$?; echo "rc=$rc url=${AGENT_SECRETS_URL-unset}"'

    def read(self, shell: str = "sh", **extra: str) -> subprocess.CompletedProcess[str]:
        return self.run_sh(shell, self.READ, str(self.dotfiles / "agent-secrets/broker-url.sh"), **extra)

    def test_takes_the_overlay_value(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        for shell in ("sh", "bash"):
            done = self.read(shell)
            self.assertEqual((done.stdout, done.stderr), (f"rc=0 url={URL}\n", ""))

    def test_env_local_wins_over_the_overlay(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        self.env_local("AGENT_SECRETS_URL=https://local.example.test\n")
        self.assertEqual(self.read().stdout, "rc=0 url=https://local.example.test\n")

    def test_the_callers_value_wins(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        self.assertEqual(self.read(AGENT_SECRETS_URL="https://caller.example.test").stdout,
                         "rc=0 url=https://caller.example.test\n")

    def test_without_any_value_it_stops_and_says_so(self) -> None:
        for overlay in (None, "OTHER=1\n"):
            if overlay is not None:
                self.overlay(overlay)
            done = self.read()
            self.assertEqual(done.stdout, "rc=1 url=\n")
            self.assertIn("AGENT_SECRETS_URL", done.stderr)
            self.assertIn(MISSING, done.stderr)

    def test_executed_rather_than_sourced_it_exits_1(self) -> None:
        done = subprocess.run(["sh", str(self.dotfiles / "agent-secrets/broker-url.sh")], env=self.env,
                              capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn(MISSING, done.stderr)

    def test_no_url_is_written_in_the_public_files(self) -> None:
        for path in (BROKER_URL, INSTALLER, UNIT):
            self.assertNotRegex(path.read_text(), r"https?://(?!broker\.example)[a-z0-9.-]+\.(?:net|com|dev|io)\b", path)


class HelperUnitTest(Scratch):
    def test_reads_the_overlay_then_env_local_and_no_public_broker_file(self) -> None:
        lines = UNIT.read_text().splitlines()
        files = [line for line in lines if line.startswith("EnvironmentFile=")]
        self.assertEqual(files, ["EnvironmentFile=-%h/.dotfiles/.secrets/dotfiles/env.sh",
                                 "EnvironmentFile=-%h/.config/agent-secrets/env.local"])
        self.assertNotIn("broker.env", UNIT.read_text())

    def test_start_is_refused_without_an_address(self) -> None:
        pre = next(line for line in UNIT.read_text().splitlines() if line.startswith("ExecStartPre="))
        command = pre.removeprefix("ExecStartPre=/bin/sh -c ").strip("'").replace("$$", "$")
        refused = subprocess.run(["/bin/sh", "-c", command], env={"PATH": "/usr/bin:/bin"},
                                 capture_output=True, text=True, check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("no AGENT_SECRETS_URL", refused.stderr)
        allowed = subprocess.run(["/bin/sh", "-c", command], env={"PATH": "/usr/bin:/bin", "AGENT_SECRETS_URL": URL},
                                 capture_output=True, text=True, check=False)
        self.assertEqual((allowed.returncode, allowed.stderr), (0, ""))


class InstallerTest(Scratch):
    """installers/agent-secrets.sh with a stand-in mise, helper, systemctl and agent-secrets."""

    def setUp(self) -> None:
        super().setUp()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        helper_dir = self.root / "mise/agent-secrets/1.2.3"
        (helper_dir / "bin").mkdir(parents=True)
        self.log = self.root / "calls.log"
        stubs = {
            bin_dir / "mise": f'#!/bin/sh\n[ "$1 $2" = "where agent-secrets" ] && echo {helper_dir}\n',
            helper_dir / "bin/agent-secrets-helper": f'#!/bin/sh\necho "helper $*" >> {self.log}\n',
            bin_dir / "systemctl": (f'#!/bin/sh\necho "systemctl $*" >> {self.log}\n'
                                    'case "$*" in *is-active*|*is-enabled*) exit 3 ;; esac\n'),
            bin_dir / "agent-secrets": "#!/bin/sh\necho issued\n",
        }
        for path, body in stubs.items():
            path.write_text(body)
            path.chmod(0o755)

    def install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.dotfiles / "installers/agent-secrets.sh")], env=self.env,
                              capture_output=True, text=True, check=False)

    def marker(self) -> str:
        return (self.home / ".config/agent-secrets/helper.installed").read_text()

    def test_without_an_address_it_stops_before_touching_the_unit(self) -> None:
        done = self.install()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(MISSING, done.stderr)
        self.assertFalse((self.home / ".config/systemd/user/agent-secrets-helper.service").exists())
        self.assertFalse(self.log.exists() and "systemctl" in self.log.read_text())

    def test_the_overlay_address_installs_and_is_part_of_the_record(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        done = self.install()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        unit = self.home / ".config/systemd/user/agent-secrets-helper.service"
        self.assertEqual(os.readlink(unit), str(self.dotfiles / "agent-secrets/agent-secrets-helper.service"))
        first = self.marker()
        self.assertTrue(first.startswith("1.2.3 "))
        digest = hashlib.sha256(
            (self.dotfiles / "agent-secrets/agent-secrets-helper.service").read_bytes()
            + (self.dotfiles / "agent-secrets/agent-secrets-helper").read_bytes()
            + f"{URL}\n".encode()
        ).hexdigest()
        self.assertEqual(first, f"1.2.3 {digest}\n")

    def test_env_local_wins_over_the_overlay(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        self.env_local("AGENT_SECRETS_URL=https://local.example.test\n")
        self.assertEqual(self.install().returncode, 0)
        digest = hashlib.sha256(
            (self.dotfiles / "agent-secrets/agent-secrets-helper.service").read_bytes()
            + (self.dotfiles / "agent-secrets/agent-secrets-helper").read_bytes()
            + b"https://local.example.test\n"
        ).hexdigest()
        self.assertEqual(self.marker(), f"1.2.3 {digest}\n")

    def test_a_callers_address_alone_installs_and_says_the_unit_lacks_it(self) -> None:
        """The caller's AGENT_SECRETS_URL lets the install go on (the login check reads it), and one
        line says the unit, which reads only env.local and the overlay, has no address."""
        self.env["AGENT_SECRETS_URL"] = "https://caller.example.test"
        done = self.install()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("systemctl --user enable --now agent-secrets-helper.service", self.log.read_text())
        lines = [line for line in done.stderr.splitlines() if MISSING in line]
        self.assertEqual(len(lines), 1, done.stderr)
        self.assertIn("reads it only from", lines[0])

    def test_an_overlay_address_that_env_local_overrides_leaves_the_record(self) -> None:
        self.overlay(f"AGENT_SECRETS_URL={URL}\n")
        self.env_local("AGENT_SECRETS_URL=https://local.example.test\n")
        self.assertEqual(self.install().returncode, 0)
        first = self.marker()
        self.overlay("AGENT_SECRETS_URL=https://moved.example.test\n")
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.marker(), first)


if __name__ == "__main__":
    unittest.main()
