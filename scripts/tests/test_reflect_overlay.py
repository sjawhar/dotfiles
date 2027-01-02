"""The reflect skill's scripts read their work values from the private overlay.

fetch-legion.py needs the kube context of Legion's cluster to copy sessions (--copy-to): --context,
else the caller's KUBE_DEFAULT_CONTEXT, else the overlay's; with none it stops non-zero and says so.
enumerate-messages.py excludes typed rows on other people's hosts (not-his-machine) by a regex:
--other-people-hosts, else the caller's REFLECT_OTHER_PEOPLE_HOSTS, else the overlay's; with none it
excludes nothing for that reason and says so once.

Each case runs a copy of the script inside a scratch checkout (the script finds scripts/overlay-env.sh
from its own path), with HOME pointing at an empty directory, so neither the real checkout nor its
overlay can answer.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import final

DOTFILES = Path(__file__).resolve().parents[2]
SKILL_SCRIPTS = Path("plugins") / "sjawhar" / "skills" / "reflect" / "scripts"
MISSING = "comes from the private overlay at"
OVERLAY_CONTEXT = "gke_example-project_us-west1_example"
OVERLAY_HOSTS = "^other-person-"

LOAD = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('enumerate_messages', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "found = mod.other_people_hosts(sys.argv[2] or None)\n"
    "print(found.pattern if found is not None else 'NONE')\n"
)


@final
class Checkout:
    """A scratch checkout holding the two reflect scripts, scripts/overlay-env.sh and, when asked,
    an overlay env.sh; a fake kubectl that logs its arguments; and an empty HOME."""

    def __init__(self, root: Path, overlay: dict[str, str] | None) -> None:
        self.root = root
        scripts = root / SKILL_SCRIPTS
        scripts.mkdir(parents=True)
        for name in ("fetch-legion.py", "enumerate-messages.py"):
            _ = shutil.copy2(DOTFILES / SKILL_SCRIPTS / name, scripts / name)
        (root / "scripts").mkdir()
        _ = shutil.copy2(DOTFILES / "scripts" / "overlay-env.sh", root / "scripts" / "overlay-env.sh")
        if overlay is not None:
            (root / ".secrets" / "dotfiles").mkdir(parents=True)
            _ = (root / ".secrets" / "dotfiles" / "env.sh").write_text(
                "".join(f"{k}={v}\n" for k, v in overlay.items()), encoding="utf-8")
        self.bin = root / "bin"
        self.bin.mkdir()
        self.kubectl_log = root / "kubectl.log"
        kubectl = self.bin / "kubectl"
        _ = kubectl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.kubectl_log}"\necho \'{{"items": []}}\'\n',
                               encoding="utf-8")
        kubectl.chmod(0o755)
        self.home = root / "home"
        self.home.mkdir()
        self.fetch = scripts / "fetch-legion.py"
        self.enumerate = scripts / "enumerate-messages.py"

    def env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if k not in ("DOTFILES_DIR", "KUBE_DEFAULT_CONTEXT", "REFLECT_OTHER_PEOPLE_HOSTS")}
        env.update(HOME=str(self.home), PATH=f"{self.bin}:{env.get('PATH', '/usr/bin:/bin')}", **extra)
        return env

    def contexts(self) -> list[str]:
        """The --context of every kubectl call, in order; [] when kubectl never ran."""
        if not self.kubectl_log.exists():
            return []
        out: list[str] = []
        for line in self.kubectl_log.read_text(encoding="utf-8").splitlines():
            words = line.split()
            out.append(words[words.index("--context") + 1])
        return out


class OverlayCase(unittest.TestCase):
    def checkout(self, overlay: dict[str, str] | None) -> Checkout:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Checkout(Path(tmp.name), overlay)


class FetchLegionContext(OverlayCase):
    def copy(self, co: Checkout, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        out = co.root / "rows.jsonl"
        return subprocess.run(
            [sys.executable, str(co.fetch), "--copy-to", str(co.root / "copy"), "--from", "2026-11-01",
             "--to", "2026-11-02", "--out", str(out), *args],
            capture_output=True, text=True, env=co.env(**env), timeout=60)

    def test_the_overlay_gives_the_context(self) -> None:
        co = self.checkout({"KUBE_DEFAULT_CONTEXT": OVERLAY_CONTEXT})
        run = self.copy(co)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(MISSING, run.stderr)
        self.assertEqual(co.contexts(), [OVERLAY_CONTEXT, OVERLAY_CONTEXT])

    def test_without_the_overlay_it_stops_and_says_so_and_runs_no_kubectl(self) -> None:
        co = self.checkout(None)
        run = self.copy(co)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn(MISSING, run.stderr)
        self.assertIn("KUBE_DEFAULT_CONTEXT", run.stderr)
        self.assertEqual(co.contexts(), [])
        self.assertFalse((co.root / "rows.jsonl").exists())

    def test_an_overlay_without_the_name_stops_the_same_way(self) -> None:
        co = self.checkout({"KUBE_PROJECT": "example-project"})
        run = self.copy(co)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn(MISSING, run.stderr)
        self.assertEqual(co.contexts(), [])

    def test_the_callers_value_wins_over_the_overlay(self) -> None:
        co = self.checkout({"KUBE_DEFAULT_CONTEXT": OVERLAY_CONTEXT})
        run = self.copy(co, KUBE_DEFAULT_CONTEXT="callers-context")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(co.contexts(), ["callers-context", "callers-context"])

    def test_the_flag_wins_over_both(self) -> None:
        co = self.checkout({"KUBE_DEFAULT_CONTEXT": OVERLAY_CONTEXT})
        run = self.copy(co, "--context", "flag-context", KUBE_DEFAULT_CONTEXT="callers-context")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(co.contexts(), ["flag-context", "flag-context"])

    def test_reading_an_earlier_copy_needs_no_context(self) -> None:
        co = self.checkout(None)
        (co.root / "sessions").mkdir()
        out = co.root / "rows.jsonl"
        run = subprocess.run(
            [sys.executable, str(co.fetch), "--sessions", str(co.root / "sessions"), "--from", "2026-11-01",
             "--to", "2026-11-02", "--out", str(out)],
            capture_output=True, text=True, env=co.env(), timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(MISSING, run.stderr)
        self.assertEqual(co.contexts(), [])
        self.assertEqual(out.read_text(encoding="utf-8"), "")


class EnumerateOtherPeopleHosts(OverlayCase):
    def hosts(self, co: Checkout, flag: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-c", LOAD, str(co.enumerate), flag],
                              capture_output=True, text=True, env=co.env(**env), timeout=60)

    def test_the_overlay_gives_the_regex(self) -> None:
        run = self.hosts(self.checkout({"REFLECT_OTHER_PEOPLE_HOSTS": OVERLAY_HOSTS}))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), OVERLAY_HOSTS)
        self.assertNotIn(MISSING, run.stderr)

    def test_without_the_overlay_no_host_is_excluded_and_it_says_so_once(self) -> None:
        run = self.hosts(self.checkout(None))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "NONE")
        self.assertEqual(run.stderr.count(MISSING), 1, run.stderr)
        self.assertIn("REFLECT_OTHER_PEOPLE_HOSTS", run.stderr)

    def test_the_callers_value_and_the_flag_win(self) -> None:
        co = self.checkout({"REFLECT_OTHER_PEOPLE_HOSTS": OVERLAY_HOSTS})
        self.assertEqual(self.hosts(co, REFLECT_OTHER_PEOPLE_HOSTS="^callers-").stdout.strip(), "^callers-")
        self.assertEqual(self.hosts(co, "^flag-", REFLECT_OTHER_PEOPLE_HOSTS="^callers-").stdout.strip(), "^flag-")

    def test_the_script_holds_no_host_of_its_own(self) -> None:
        """With no flag, environment or overlay, nothing is excluded: no committed default remains."""
        co = self.checkout({"KUBE_PROJECT": "example-project"})
        run = self.hosts(co)
        self.assertEqual(run.stdout.strip(), "NONE")
        self.assertIn(MISSING, run.stderr)


if __name__ == "__main__":
    unittest.main()
