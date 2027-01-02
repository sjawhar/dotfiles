#!/usr/bin/env python3
"""shims/ctx: which ctx deployment a call reaches, and the memory graph's address of the work one.

The personal deployment ($XDG_DATA_HOME/ctx-personal) serves the personal profile, and a machine whose
omp context file says personal while that deployment names a server. A profile names a context only
when omp/config.<profile>.yml is in the checkout or in its private overlay (.secrets/dotfiles,
scripts/overlay-env.sh); config.probe.yml is no context. Every other call runs the ctx mise.toml pins
against CTX_SERVER: the caller's, else the overlay's. Without either the shim refuses and says where the
address comes from. The overlay is the shim's own checkout's, never one under HOME.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

ROOT = Path(__file__).resolve().parents[2]
OVERLAY_NOTICE = "comes from the private overlay at"


class CtxShim(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "shims").mkdir(parents=True)
        (self.dotfiles / "scripts").symlink_to(ROOT / "scripts")
        _ = shutil.copy2(ROOT / "shims" / "ctx", self.dotfiles / "shims" / "ctx")
        (self.dotfiles / "omp").mkdir()
        for name in ("config.personal.yml", "config.probe.yml"):
            _ = (self.dotfiles / "omp" / name).write_text("{}\n", encoding="utf-8")
        data = self.root / "data"
        personal = data / "ctx-personal"
        _ = write_executable(personal / "bin" / "ctx", '#!/bin/bash\necho "personal ${CTX_SERVER-unset}"\n')
        _ = (personal / "server-url").write_text("http://personal.example.com\n", encoding="utf-8")
        work = write_executable(self.root / "work" / "ctx", '#!/bin/bash\necho "work ${CTX_SERVER-unset}"\n')
        bin_dir = self.root / "bin"
        _ = write_executable(bin_dir / "mise", f'#!/bin/bash\n[[ "$1" == which ]] && echo "{work}"\nexit 0\n')
        self.env = {"HOME": str(self.home), "PATH": f"{bin_dir}:/usr/bin:/bin", "XDG_CONFIG_HOME": str(self.xdg),
                    "XDG_DATA_HOME": str(data), "TMPDIR": str(self.tmpdir)}

    def machine_says(self, context: str) -> None:
        (self.xdg / "omp").mkdir(exist_ok=True)
        _ = (self.xdg / "omp" / "context").write_text(f"{context}\n", encoding="utf-8")

    def overlay(self, env: str | None, contexts: tuple[str, ...] = (), dotfiles: Path | None = None) -> None:
        """An overlay in DOTFILES (the test's checkout by default): ENV as its env.sh (none when None)
        and a config.<context>.yml for each of CONTEXTS."""
        root = (dotfiles or self.dotfiles) / ".secrets" / "dotfiles"
        (root / "omp").mkdir(parents=True, exist_ok=True)
        if env is not None:
            _ = (root / "env.sh").write_text(env, encoding="utf-8")
        for context in contexts:
            _ = (root / "omp" / f"config.{context}.yml").write_text("{}\n", encoding="utf-8")

    def ctx(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return self.launch([str(self.dotfiles / "shims" / "ctx"), "--version"], env={**self.env, **extra})

    def reached(self, **extra: str) -> str:
        result = self.ctx(**extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_a_profile_is_a_context_only_where_a_config_names_it(self) -> None:
        """The machine says personal. A profile with no config anywhere is no context, so the call stays
        personal; once the overlay has config.work.yml, the work profile reaches the work deployment."""
        self.machine_says("personal")
        dotfiles = str(self.dotfiles)
        for profile in ("work", "probe", "personal"):
            with self.subTest(profile=profile, overlay=False):
                self.assertEqual(self.reached(DOTFILES_DIR=dotfiles, OMP_PROFILE=profile),
                                 "personal http://personal.example.com")
        self.overlay("CTX_SERVER=http://ctx.example.com\n", ("work",))
        self.assertEqual(self.reached(DOTFILES_DIR=dotfiles, OMP_PROFILE="work"), "work http://ctx.example.com")
        self.assertEqual(self.reached(DOTFILES_DIR=dotfiles, PI_PROFILE="work"), "work http://ctx.example.com")
        self.assertEqual(self.reached(DOTFILES_DIR=dotfiles, OMP_PROFILE="probe"), "personal http://personal.example.com")

    def test_the_work_deployment_takes_the_overlays_address_unless_the_caller_has_one(self) -> None:
        self.overlay('CTX_SERVER="http://ctx.example.com"\n')
        self.assertEqual(self.reached(), "work http://ctx.example.com")
        self.assertEqual(self.reached(CTX_SERVER="http://caller.example.com"), "work http://caller.example.com")

    def test_without_the_overlays_address_the_work_deployment_refuses(self) -> None:
        """No overlay, or one whose env.sh has no CTX_SERVER: the shim runs no ctx and says, once, where
        the address comes from. The controls: the caller's address alone still reaches the work one."""
        for env in (None, "OTHER=1\n"):
            with self.subTest(env=env):
                if env is not None:
                    self.overlay(env)
                result = self.ctx()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                notices = [line for line in result.stderr.splitlines() if OVERLAY_NOTICE in line]
                self.assertEqual(len(notices), 1, result.stderr)
                self.assertIn("CTX_SERVER", notices[0])
                self.assertEqual(self.reached(CTX_SERVER="http://caller.example.com"), "work http://caller.example.com")

    def test_the_overlay_is_the_checkouts_never_homes(self) -> None:
        """Without DOTFILES_DIR the shim reads the overlay of the checkout it is in. One under HOME, as a
        test pane's HOME may hold, is never read."""
        self.overlay("CTX_SERVER=http://home.example.com\n", dotfiles=self.home / ".dotfiles")
        result = self.ctx()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("home.example.com", result.stdout)
        self.overlay("CTX_SERVER=http://ctx.example.com\n")
        self.assertEqual(self.reached(), "work http://ctx.example.com")
