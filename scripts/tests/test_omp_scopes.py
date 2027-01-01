#!/usr/bin/env python3
"""Oh My Pi selects committed per-context settings without writing overrides into its agent dir.

A context is a word with both its files, config.<word>.yml and mcp.<word>.json, in the checkout's
omp/ or in the private overlay's (DOTFILES_DIR/.secrets/dotfiles/omp, read through
scripts/overlay-env.sh), each file read from omp/ first. The profile names the context when it is
one, else OMP_CONTEXT, else the machine's file, else OMP_DEFAULT_CONTEXT (the caller's, else the
overlay's), else personal, the one context this checkout carries. A word that lacks a file is passed
over. Each case builds its own overlay; `work` is a context only the overlay has."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import unittest
from functools import cached_property
from pathlib import Path
from typing import cast

from scripts.tests import test_omp_profile_links as links
from shims.tests.bounded_launch import BoundedTestCase

OVERLAY_NOTICE = "comes from the private overlay at"


def shim_notices(stderr: str) -> list[str]:
    """The shim's own overlay lines; agent-session, which the shim execs, says its own."""
    return [line for line in stderr.splitlines() if line.startswith("omp: ") and OVERLAY_NOTICE in line]


def fields_of(stdout: str) -> dict[str, str]:
    return {name: value for name, _, value in (line.partition(" ") for line in stdout.splitlines())}


class OmpScopes(BoundedTestCase):
    @cached_property
    def scratch(self) -> links.Scratch:
        return links.default_layout(self.root)

    @property
    def dot(self) -> Path:
        return self.scratch.dotfiles / "omp"

    @property
    def private(self) -> Path:
        """The overlay's omp/ in the scratch checkout."""
        return self.scratch.dotfiles / ".secrets" / "dotfiles" / "omp"

    def work_overlay(self, default: str | None = "work", contexts: tuple[str, ...] = ("work",)) -> None:
        """An overlay with CONTEXTS' files whose env.sh names DEFAULT as OMP_DEFAULT_CONTEXT (no name when None)."""
        _ = links.write_overlay(self.scratch.dotfiles, {"OMP_DEFAULT_CONTEXT": default} if default else {}, contexts)

    def config_of(self, context: str) -> Path:
        public = self.dot / f"config.{context}.yml"
        return public if public.exists() else self.private / f"config.{context}.yml"

    def mcp_of(self, context: str) -> Path:
        public = self.dot / f"mcp.{context}.json"
        return public if public.exists() else self.private / f"mcp.{context}.json"

    def context_file(self, text: str) -> None:
        path = self.scratch.home / ".config" / "omp" / "context"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def agent(self, profile: str | None = None) -> Path:
        return self.scratch.omp / "agent" if profile is None else self.scratch.omp / "profiles" / profile / "agent"

    def run_omp(self, *args: str, shim: Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        shim = shim or self.scratch.dotfiles / "shims" / "omp"
        return cast("subprocess.CompletedProcess[str]", self.launch(  # pyright: ignore[reportUnknownMemberType]
            [str(shim), *args], env={**self.scratch.env, **extra}, text=True, timeout=60,
        ))

    def omp(self, *args: str, shim: Path | None = None, **extra: str) -> dict[str, str]:
        result = self.run_omp(*args, shim=shim, **extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = fields_of(result.stdout)
        self.assertIn("AGENT", fields, result.stdout)
        return fields

    def assert_context(self, fields: dict[str, str], context: str, *later: Path) -> None:
        self.assertEqual(fields["CONFIG"].split(":"), [
            str(self.dot / "config.yml"), str(self.config_of(context)), *map(str, later),
        ])
        self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [])

    def test_profile_env_machine_then_the_overlays_default(self) -> None:
        """probe is no context though omp/config.probe.yml exists: a shim that took it would load that
        file as the context's."""
        self.work_overlay()
        for profile, variable, machine, context in (
            (None, "", None, "work"),
            (None, "", "  personal\n", "personal"),
            (None, "work", "personal\n", "work"),
            ("other", "personal", "work\n", "personal"),
            ("personal", "work", "work\n", "personal"),
            ("work", "personal", "personal\n", "work"),
            (None, "invalid", "personal\n", "personal"),
            (None, "invalid", "invalid\n", "work"),
            (None, "probe", "probe\n", "work"),
        ):
            with self.subTest(profile=profile, variable=variable, machine=machine):
                if machine is not None:
                    self.context_file(machine)
                args = ("--profile", profile) if profile else ()
                self.assert_context(self.omp(*args, OMP_CONTEXT=variable), context)
                mcp = self.agent(profile) / "mcp.json"
                self.assertFalse(mcp.is_symlink())
                self.assertEqual(mcp.read_bytes(), self.mcp_of(context).read_bytes())

    def test_without_the_overlays_default_a_session_starts_personal_and_says_so(self) -> None:
        """No overlay, or one whose env.sh names no OMP_DEFAULT_CONTEXT: the session starts in personal
        with personal's files alone, and one line says where the work context comes from. A context
        asked for that this machine has no files for is passed over, and the line names it."""
        machine = self.scratch.home / ".config" / "omp" / "context"
        for overlay, variable, asked in (
            (False, "", None), (False, "work", None), (False, "", "work\n"), (True, "", None), (True, "work", None),
        ):
            with self.subTest(overlay=overlay, variable=variable, machine=asked):
                machine.unlink(missing_ok=True)
                if overlay:
                    self.work_overlay(None, ("other",))
                if asked is not None:
                    self.context_file(asked)
                result = self.run_omp(OMP_CONTEXT=variable)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_context(fields_of(result.stdout), "personal")
                self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.personal.json").read_bytes())
                notices = shim_notices(result.stderr)
                self.assertEqual(len(notices), 1, result.stderr)
                if variable:
                    self.assertIn("context work (OMP_CONTEXT)", notices[0])
                elif asked is not None:
                    self.assertIn(f"context work ({machine})", notices[0])
                else:
                    self.assertIn("OMP_DEFAULT_CONTEXT", notices[0])

    def test_a_session_whose_context_is_named_says_nothing_of_the_overlay(self) -> None:
        """The control for the line above: a machine that names personal, with no overlay, hears
        nothing about one."""
        self.context_file("personal\n")
        result = self.run_omp()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_context(fields_of(result.stdout), "personal")
        self.assertEqual(shim_notices(result.stderr), [])

    def test_a_default_the_overlay_has_no_files_for_is_passed_over(self) -> None:
        """An old copy of the overlay names a work context it holds no files for: the default is passed
        over like any word asked for, the session starts in personal with personal's mcp.json, and one
        line names the context it passed over."""
        _ = links.write_overlay(self.scratch.dotfiles, {"OMP_DEFAULT_CONTEXT": "work"})
        result = self.run_omp()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_context(fields_of(result.stdout), "personal")
        self.assertNotIn("missing context configuration", result.stderr)
        notices = shim_notices(result.stderr)
        self.assertEqual(len(notices), 1, result.stderr)
        self.assertIn("context work (the overlay's OMP_DEFAULT_CONTEXT), so this session starts in personal", notices[0])
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.personal.json").read_bytes())

    def test_a_context_without_both_files_is_passed_over_and_the_mcp_copy_follows(self) -> None:
        """After a work launch, a default that names an unknown context, or one that has its
        config.<word>.yml and no mcp.<word>.json, is passed over: the session starts in personal, and
        the work mcp.json the last launch copied becomes personal's. A profile with its config alone is
        passed over too, and named. A mcp.json someone edited stays."""
        omp = links.write_overlay(self.scratch.dotfiles, {"OMP_DEFAULT_CONTEXT": "half"}, ("work", "half"))
        (omp / "mcp.half.json").unlink()
        mcp = self.agent() / "mcp.json"
        for variable, default, named in (
            ("", "", "half (the overlay's OMP_DEFAULT_CONTEXT)"),
            ("", "nonexistent", "nonexistent (OMP_DEFAULT_CONTEXT)"),
            ("half", "nonexistent", "half (OMP_CONTEXT), nonexistent (OMP_DEFAULT_CONTEXT)"),
        ):
            with self.subTest(OMP_CONTEXT=variable, OMP_DEFAULT_CONTEXT=default):
                self.assert_context(self.omp(OMP_CONTEXT="work"), "work")
                self.assertEqual(mcp.read_bytes(), (omp / "mcp.work.json").read_bytes())
                result = self.run_omp(OMP_CONTEXT=variable, OMP_DEFAULT_CONTEXT=default)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_context(fields_of(result.stdout), "personal")
                self.assertEqual(mcp.read_bytes(), (self.dot / "mcp.personal.json").read_bytes())
                self.assertNotIn("missing context configuration", result.stderr)
                notices = shim_notices(result.stderr)
                self.assertEqual(len(notices), 1, result.stderr)
                self.assertIn(f"context {named}, so this session starts in personal", notices[0])
        result = self.run_omp("--profile", "half", OMP_DEFAULT_CONTEXT="work")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_context(fields_of(result.stdout), "work")
        self.assertEqual((self.agent("half") / "mcp.json").read_bytes(), (omp / "mcp.work.json").read_bytes())
        notices = shim_notices(result.stderr)
        self.assertEqual(len(notices), 1, result.stderr)
        self.assertIn("context half (profile), so this session starts in work", notices[0])
        self.assert_context(self.omp(OMP_CONTEXT="work"), "work")
        edited = b'{"mcpServers": {"mine": {}}}\n'
        _ = mcp.write_bytes(edited)
        self.assert_context(self.omp(OMP_DEFAULT_CONTEXT="nonexistent"), "personal")
        self.assertEqual(mcp.read_bytes(), edited)

    def test_the_checkouts_file_wins_and_so_does_the_callers_default(self) -> None:
        """A context file in both places is read from the checkout; a caller's OMP_DEFAULT_CONTEXT is
        used and the overlay's is not."""
        self.work_overlay("work", ("work", "other", "personal"))
        self.assert_context(self.omp(OMP_CONTEXT="personal"), "personal")
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.personal.json").read_bytes())
        self.assert_context(self.omp(), "work")
        self.assert_context(self.omp(OMP_DEFAULT_CONTEXT="other"), "other")
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.private / "mcp.other.json").read_bytes())

    def test_nested_launch_replaces_context_before_local_and_caller_overlays(self) -> None:
        self.work_overlay(None)
        self.context_file("personal\n")
        caller = self.root / "caller.yml"
        parent_local = self.dot / "config.local.yml"
        child_local = self.dot / "config.other.local.yml"
        for path in (caller, parent_local, child_local):
            _ = path.write_text("{}\n", encoding="utf-8")
        parent = self.omp(PI_CONFIG_FILES=str(caller))
        self.assert_context(parent, "personal", parent_local, caller)
        home = self.scratch.home / ".dotfiles"
        inherited = (f"{parent['CONFIG']}:{home}/omp/config.work.yml:{self.private}/config.work.yml:"
                     f"{home}/.secrets/dotfiles/omp/config.other.yml:{self.root}/alternate/omp/config.personal.yml:"
                     f"{self.agent()}/config.scopes.work.yml:{self.agent()}/config.scopes.yml")
        child = self.omp("--profile", "other", PI_CONFIG_FILES=inherited, OMP_CONTEXT="work")
        self.assert_context(child, "work", child_local, caller)

    def test_a_callers_config_file_stays_whatever_its_name(self) -> None:
        """A nested launch drops only the context files a launch adds, those in the checkout's omp/ or
        the overlay's under either spelling of the checkout, and any omp/config.personal.yml. A
        caller's own file elsewhere stays, though its name looks like a context's."""
        self.work_overlay(None)
        self.context_file("personal\n")
        extra = [self.root / "extra" / "omp" / name for name in ("config.custom.yml", "config.work.yml")]
        self.assert_context(self.omp(PI_CONFIG_FILES=":".join(map(str, extra))), "personal", *extra)

    def test_stamped_release_keeps_context_between_base_and_local_overlays(self) -> None:
        self.work_overlay()
        versions = self.scratch.home / ".mise" / "installs" / "github-sjawhar-oh-my-pi"
        stamped = versions / "18.18.6-sami.20261117-053702"
        _ = (versions / "1.0.0").rename(stamped)
        links.write_stub(self.scratch.stubs, "mise", f"echo 'export PATH=\"{stamped / 'bin'}:$PATH\"'")
        local = self.dot / "config.local.yml"
        caller = self.root / "caller.yml"
        for path in (local, caller):
            _ = path.write_text("{}\n", encoding="utf-8")

        files = self.omp(PI_CONFIG_FILES=str(caller))["CONFIG"].split(":")

        probe = str(self.dot / "config.probe.yml")
        self.assertIn(probe, files)
        self.assertEqual([entry for entry in files if entry != probe],
                         [str(path) for path in (self.dot / "config.yml", self.private / "config.work.yml",
                                                local, caller)])
        self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [])

    def test_marked_profile_still_gets_the_context_settings_but_not_mcp(self) -> None:
        profile = self.agent("personal").parent
        profile.mkdir(parents=True)
        (profile / ".no-shared-setup").touch()
        claude = str(self.root / "claude")
        fields = self.omp("--profile", "personal", CLAUDE_CONFIG_DIR=claude)
        self.assert_context(fields, "personal")
        self.assertEqual(fields["CLAUDE"], claude)
        self.assertFalse((profile / "agent" / "mcp.json").exists())

    def test_an_older_checkout_keeps_existing_mcp_when_a_context_file_is_missing(self) -> None:
        target = self.root / "existing-mcp.json"
        original = b'{"mcpServers":{"existing":{}}}\n'
        _ = target.write_bytes(original)
        mcp = self.agent() / "mcp.json"
        config_names = ("config.personal.yml", "mcp.personal.json")
        for index, missing in enumerate(((config_names[0],), (config_names[1],), config_names)):
            with self.subTest(missing=missing):
                alternate = links.dotfiles_tree(self.root / f"old-{index}")
                mcp.unlink(missing_ok=True)
                mcp.symlink_to(target)
                for name in missing:
                    (alternate / "omp" / name).unlink()
                result = self.run_omp(DOTFILES_DIR=str(alternate), OMP_CONTEXT="personal")
                self.assertEqual(result.returncode, 0, result.stderr)
                fields = fields_of(result.stdout)
                self.assertIn("AGENT", fields)
                overlay = str(alternate / "omp" / config_names[0])
                self.assertEqual(overlay in fields["CONFIG"].split(":"), config_names[0] not in missing)
                self.assertTrue(mcp.is_symlink(), "the shim replaced or removed the existing MCP link")
                self.assertEqual(mcp.readlink(), target)
                self.assertEqual(mcp.read_bytes(), original)
                warnings = [line for line in result.stderr.splitlines() if "missing context configuration" in line]
                self.assertEqual(len(warnings), 1, result.stderr)
                for name in missing:
                    self.assertIn(str(alternate / "omp" / name), warnings[0])
                self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [])
                self.assertEqual(shim_notices(result.stderr), [], "personal was named, so no line of the overlay")

    def private_agent(self, stderr: str, profile: str | None) -> Path:
        """The agent dir of the private configuration a launch from a checkout that is not the
        installed one uses, read from the shim's notice."""
        notice = next((line for line in stderr.splitlines() if "using private agent configuration in" in line), "")
        self.assertTrue(notice, stderr)
        root = Path(notice.rsplit(" ", 1)[-1])
        return root / "agent" if profile is None else root / "profiles" / profile / "agent"

    def test_other_checkout_builds_privately_without_writing_machine_state(self) -> None:
        self.context_file("personal\n")
        _ = self.overlay_rules()
        for args in ((), ("--profile", "work")):
            result = self.scratch.run(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        for profile in (None, "work"):
            self.assertTrue((self.agent(profile) / "SAMI-RULES.md").exists())
        before = links.record(self.scratch.omp)

        other = links.dotfiles_tree(self.root / "other")
        claude = str(self.root / "claude")
        for profile in (None, "work"):
            args = ("--profile", profile) if profile else ()
            result = self.scratch.run(
                *args, DOTFILES_DIR=str(other), TMPDIR=str(self.root), CLAUDE_CONFIG_DIR=claude,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(links.record(self.scratch.omp), before, "machine rules, MCP and mirrors changed")
            self.assertIn("private", result.stderr)
            self.assertIn(str(other / "omp" / "config.personal.yml"), fields_of(result.stdout)["CONFIG"].split(":"))
            agent = self.private_agent(result.stderr, profile)
            self.assertFalse(agent.is_relative_to(self.scratch.omp))
            self.assertTrue((agent / "mcp.json").is_file())
            with self.subTest(profile=profile, check="private rules"):
                self.assertFalse(os.path.lexists(agent / "SAMI-RULES.md"))
            with self.subTest(profile=profile, check="Claude fallback"):
                self.assertEqual(fields_of(result.stdout)["CLAUDE"], claude)
            with self.subTest(profile=profile, check="fallback notice"):
                self.assertEqual(result.stderr.count("keeps CLAUDE_CONFIG_DIR"), 1, result.stderr)

    def run_bound_omp(self, checkout: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        shim = checkout / "shims/omp"
        command = [str(shim)]
        if bun := shutil.which("bun"):
            command = [bun, str(checkout / "scripts/agentbox-run.ts"), "omp"]
            run_dir = self.root / "box-runtime"
            run_dir.mkdir(exist_ok=True)
            env = {**env, "PATH": f"{shim.parent}:{env['PATH']}", "XDG_RUNTIME_DIR": str(run_dir)}
        return subprocess.run(command, capture_output=True, text=True, env=env, check=False, timeout=60)

    def test_a_box_bound_worktree_cannot_rewrite_shared_state(self) -> None:
        self.context_file("personal\n")
        result = self.scratch.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = links.record(self.scratch.omp)
        other = links.dotfiles_tree(self.root / "bound")
        (other / "shims").unlink()
        (other / "shims").mkdir()
        _ = shutil.copy2(links.DOTFILES / "shims/omp", other / "shims/omp")
        env = {**self.scratch.env, "DOTFILES_DIR": str(other), "AGENTBOX_BOX": "agentbox-guard-test",
               "TMPDIR": str(self.root)}
        result = self.run_bound_omp(other, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(links.record(self.scratch.omp), before)
        self.assertIn("private", result.stderr)
        if shutil.which("bun"):
            self.assertRegex(result.stderr, r"agentbox-run \S+ agentbox-guard-test: omp ")

    def test_non_live_shim_cannot_write_even_with_inherited_live_checkout(self) -> None:
        self.context_file("personal\n")
        result = self.scratch.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = links.record(self.scratch.omp)
        other = self.root / "other-shim"
        (other / "shims").mkdir(parents=True)
        _ = shutil.copy2(links.DOTFILES / "shims/omp", other / "shims/omp")
        result = subprocess.run([str(other / "shims/omp")], capture_output=True, text=True,
                                env=self.scratch.env, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("private", result.stderr)
        self.assertEqual(links.record(self.scratch.omp), before)

    def test_the_image_checkout_outside_a_box_builds_privately(self) -> None:
        """The image's DOTFILES_DIR selected outside a box is not the installed checkout: its launch
        uses private configuration, names the image's committed files and leaves the machine's alone."""
        self.context_file("personal\n")
        result = self.scratch.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = links.record(self.scratch.omp)
        image = links.dotfiles_tree(self.root / "opt" / "sami")
        result = self.scratch.run(DOTFILES_DIR=str(image), OMP_CONTEXT="personal", TMPDIR=str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("private", result.stderr)
        self.assertEqual(links.record(self.scratch.omp), before)
        config = fields_of(result.stdout)["CONFIG"].split(":")
        self.assertEqual(config[:2], [str(image / "omp" / "config.yml"), str(image / "omp" / "config.personal.yml")])

    def box_session_env(self) -> dict[str, str]:
        script = shlex.quote(str(links.DOTFILES / "scripts" / "agentbox"))
        env = {
            **{name: value for name, value in os.environ.items() if name not in ("OMP_CONTEXT", "OMP_DEFAULT_CONTEXT")},
            **self.scratch.env,
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"), "AGENTBOX_BOX": "",
            "AGENTBOX_HOST": "test-host", "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_DISKS": str(self.root / "disks"), "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
        }
        shell = (f"source {script}\nNETWORK_GATEWAY=172.31.0.1; forward_channels() {{ :; }}; "
                 "loopback_services() { :; }; session_env agentbox-scopestest")
        result = subprocess.run(["bash", "-c", shell], env=env, text=True, capture_output=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        values = [lines[i + 1] for i, line in enumerate(lines[:-1]) if line == "-e"]
        return {name: value for name, sep, value in (entry.partition("=") for entry in values) if sep}

    def test_box_uses_host_checkout_and_the_overlays_context(self) -> None:
        """A box session gets the work context from the host checkout's overlay (session_env in
        scripts/agentbox), and its shim reads that context's files there, not in the image's checkout,
        which has no overlay."""
        host = self.scratch.dotfiles
        shim = host / "shims" / "omp"
        image = links.dotfiles_tree(self.root / "opt" / "sami")
        self.work_overlay()
        self.context_file("personal\n")
        box = self.box_session_env()
        self.assertEqual(box.get("OMP_CONTEXT"), "work")
        fields = self.omp(shim=shim, DOTFILES_DIR=str(image), AGENTBOX_BOX=box["AGENTBOX_BOX"],
                          OMP_CONTEXT=box["OMP_CONTEXT"])
        self.assert_context(fields, "work")
        self.assertFalse(os.path.lexists(self.agent() / "SAMI-RULES.md"))
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.private / "mcp.work.json").read_bytes())

    def test_default_mcp_link_becomes_a_copy_and_local_edits_win(self) -> None:
        self.work_overlay()
        shared = self.private / "mcp.work.json"
        before = shared.read_bytes()
        profile = self.agent() / "mcp.json"
        profile.symlink_to(shared)
        self.assert_context(self.omp(), "work")
        self.assertFalse(profile.is_symlink())
        self.assertEqual(profile.read_bytes(), before)
        edited = b'{"mcpServers": {}}\n'
        _ = profile.write_bytes(edited)
        self.context_file("personal\n")
        self.assert_context(self.omp(), "personal")
        self.assertEqual(shared.read_bytes(), before)
        self.assertEqual(profile.read_bytes(), edited)

    def test_shared_state_profile_uses_its_own_mcp_and_leaves_legacy_settings_alone(self) -> None:
        self.work_overlay(None)
        self.context_file("personal\n")
        self.assert_context(self.omp(), "personal")
        default_mcp = (self.agent() / "mcp.json").read_bytes()
        profile = links.shared_profile(self.scratch, "work")
        watching = self.agent() / "config.scopes.yml"
        _ = watching.write_text("skills: {}\n", encoding="utf-8")
        for _ in range(2):
            fields = self.omp("--profile", "work")
            self.assertEqual(fields["CONFIG"], f"{self.dot}/config.yml:{self.private}/config.work.yml")
            self.assertFalse((profile / "mcp.json").is_symlink())
            self.assertEqual((profile / "mcp.json").read_bytes(), (self.private / "mcp.work.json").read_bytes())
            self.assertEqual((self.agent() / "mcp.json").read_bytes(), default_mcp)
            self.assertEqual(watching.read_text(encoding="utf-8"), "skills: {}\n")
            self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [watching])

    def overlay_rules(self) -> Path:
        """~/.omp/agent/SAMI-RULES.md as a private overlay's installer leaves it: a link to a file of
        that overlay, not to this checkout. The target file."""
        rules = self.root / "overlay" / "session-rules" / "SAMI-RULES.md"
        rules.parent.mkdir(parents=True, exist_ok=True)
        _ = rules.write_text("# Rules\n", encoding="utf-8")
        link = self.agent() / "SAMI-RULES.md"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(rules)
        return rules

    def test_a_launch_makes_no_rules_link(self) -> None:
        """The launcher neither makes nor moves ~/.omp/agent/SAMI-RULES.md: whoever installs Sami's
        rules owns that path."""
        _ = self.omp(CLAUDE_CONFIG_DIR=str(self.root / "claude"))
        self.assertFalse(os.path.lexists(self.agent() / "SAMI-RULES.md"))

    def test_a_launch_keeps_another_rules_link_and_managed_profiles_drop_claude_config_dir(self) -> None:
        """A link to a rules file outside this checkout stays as it is, and with it readable a launch
        drops CLAUDE_CONFIG_DIR (omp/config.yml names SAMI-RULES.md in contextFiles.extra). A mirrored
        profile then holds a copy of it and a profile with models.overlay.yml a link to it."""
        claude = str(self.root / "claude")
        rules = self.overlay_rules()
        link = self.agent() / "SAMI-RULES.md"
        self.assertEqual(self.omp("--profile", "mirrored", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual(link.readlink(), rules)
        mirrored_rules = self.agent("mirrored") / "SAMI-RULES.md"
        self.assertFalse(mirrored_rules.is_symlink())
        self.assertEqual(mirrored_rules.read_bytes(), rules.read_bytes())
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        _ = links.shared_profile(self.scratch, "shared")
        self.assertEqual(self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual((self.agent("shared") / "SAMI-RULES.md").readlink(), link)
        self.assertEqual(link.readlink(), rules)

    def test_a_launch_without_readable_rules_keeps_claude_config_dir(self) -> None:
        """With no readable SAMI-RULES.md, CLAUDE_CONFIG_DIR is how the session gets Sami's rules: the
        launch keeps it and says so once."""
        claude = str(self.root / "claude")
        for args in ((), ("--profile", "work")):
            with self.subTest(args=args):
                result = self.run_omp(*args, CLAUDE_CONFIG_DIR=claude)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(fields_of(result.stdout)["CLAUDE"], claude)
                self.assertEqual(result.stderr.count("CLAUDE_CONFIG_DIR"), 1, result.stderr)

    def test_a_rules_file_or_stale_link_someone_put_there_stays(self) -> None:
        link = self.agent() / "SAMI-RULES.md"
        _ = link.write_text("# Own rules\n", encoding="utf-8")
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=str(self.root / "claude"))["CLAUDE"], "unset")
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(encoding="utf-8"), "# Own rules\n")
        link.unlink()
        old = self.root / "old-checkout" / ".claude" / "CLAUDE.md"
        link.symlink_to(old)
        claude = str(self.root / "claude")
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=claude)["CLAUDE"], claude)
        self.assertEqual(link.readlink(), old)

    def test_a_shared_profiles_own_rules_file_gives_way_only_to_an_installed_default(self) -> None:
        """The launcher never writes the default rules path. A shared profile's own copy stays while no
        readable default rules file resolves: none, a dangling link, a directory or a file it cannot
        read. Once an installer puts one there, the launch moves the copy aside, links the default and
        starts, whatever the copy held."""
        agent = links.shared_profile(self.scratch, "shared")
        own = agent / "SAMI-RULES.md"
        _ = own.write_text("# Profile rules\n", encoding="utf-8")
        default = self.agent() / "SAMI-RULES.md"
        claude = str(self.root / "claude")

        def clear_default() -> None:
            if default.is_dir() and not default.is_symlink():
                default.rmdir()
            elif os.path.lexists(default):
                default.unlink()

        for state in ("absent", "dangling", "directory", "unreadable"):
            with self.subTest(default=state):
                clear_default()
                if state == "dangling":
                    default.symlink_to(self.root / "overlay" / "missing" / "SAMI-RULES.md")
                elif state == "directory":
                    default.mkdir()
                elif state == "unreadable":
                    if os.geteuid() == 0:
                        self.skipTest("root reads a file of any mode")
                    unreadable = self.root / "overlay" / "unreadable" / "SAMI-RULES.md"
                    unreadable.parent.mkdir(parents=True)
                    _ = unreadable.write_text("# Rules\n", encoding="utf-8")
                    unreadable.chmod(0)
                    default.symlink_to(unreadable)
                _ = self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)
                self.assertEqual(os.path.lexists(default), state != "absent")
                self.assertEqual(default.is_dir() and not default.is_symlink(), state == "directory")
                self.assertFalse(own.is_symlink())
                self.assertEqual(own.read_text(encoding="utf-8"), "# Profile rules\n")
                self.assertEqual(list(agent.glob("SAMI-RULES.md.replaced-*")), [])
        clear_default()
        rules = self.overlay_rules()
        result = self.run_omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(default.readlink(), rules)
        self.assertEqual(own.readlink(), default)
        aside = list(agent.glob("SAMI-RULES.md.replaced-*"))
        self.assertEqual([path.read_text(encoding="utf-8") for path in aside], ["# Profile rules\n"])
        self.assertIn(f"the profile's copy is {aside[0]}", result.stderr)
        self.assertNotIn("remove the copy", result.stderr)

    def test_a_profile_directory_named_like_the_rules_file_stays(self) -> None:
        """Only a regular file in a profile gives way to an installed default; a directory there is left
        as it is."""
        agent = links.shared_profile(self.scratch, "shared")
        own = agent / "SAMI-RULES.md"
        own.mkdir()
        _ = (own / "note").write_text("the profile's own", encoding="utf-8")
        _ = self.overlay_rules()
        result = self.run_omp("--profile", "shared", CLAUDE_CONFIG_DIR=str(self.root / "claude"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(own.is_symlink())
        self.assertEqual((own / "note").read_text(encoding="utf-8"), "the profile's own")
        self.assertEqual(list(agent.glob("SAMI-RULES.md.replaced-*")), [])

    def test_a_copy_moved_aside_stays_in_its_profile(self) -> None:
        """A copy a launch moved aside, a rules file whatever it held or a copy with the default's
        bytes, is the profile's own: the next launch neither moves it into the default configuration
        nor links it into another shared profile. A launch creates no new link to a copy an older
        launch already moved into the default configuration."""
        agent = links.shared_profile(self.scratch, "shared")
        _ = (agent / "SAMI-RULES.md").write_text("# Profile rules\n", encoding="utf-8")
        _ = (agent / "notes.md").write_text("# Notes\n", encoding="utf-8")
        _ = (self.agent() / "notes.md").write_text("# Notes\n", encoding="utf-8")
        _ = self.overlay_rules()
        claude = str(self.root / "claude")
        for _ in range(2):
            _ = self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)
        for name, text in (("SAMI-RULES.md", "# Profile rules\n"), ("notes.md", "# Notes\n")):
            with self.subTest(name=name):
                self.assertEqual((agent / name).readlink(), self.agent() / name)
                aside = list(agent.glob(f"{name}.replaced-*"))
                self.assertEqual(len(aside), 1, aside)
                self.assertFalse(aside[0].is_symlink())
                self.assertEqual(aside[0].read_text(encoding="utf-8"), text)
        self.assertEqual(list(self.agent().glob("*.replaced-*")), [])
        _ = (self.agent() / "notes.md.replaced-20261230T000000Z").write_text("# Old notes\n", encoding="utf-8")
        other = links.shared_profile(self.scratch, "other")
        _ = self.omp("--profile", "other", CLAUDE_CONFIG_DIR=claude)
        self.assertEqual((other / "SAMI-RULES.md").readlink(), self.agent() / "SAMI-RULES.md")
        self.assertEqual(list(other.glob("*.replaced-*")), [])

    def test_two_profiles_moving_their_rules_aside_in_the_same_second_both_start(self) -> None:
        """A copy moved aside stays in its profile, so two profiles' copies of other bytes, moved aside
        in the same second, never meet."""
        stamp = "20261231T000000Z"
        links.write_stub(self.scratch.stubs, "date",
                         f'if [[ "$*" == "-u +%Y%m%dT%H%M%SZ" ]]; then echo {stamp}; else exec /usr/bin/date "$@"; fi')
        _ = self.overlay_rules()
        names = ("one", "two")
        for name in names:
            _ = (links.shared_profile(self.scratch, name) / "SAMI-RULES.md").write_text(
                f"# {name} rules\n", encoding="utf-8")
        claude = str(self.root / "claude")
        for launch in range(2):
            for name in names:
                with self.subTest(launch=launch, profile=name):
                    result = self.run_omp("--profile", name, CLAUDE_CONFIG_DIR=claude)
                    self.assertEqual(result.returncode, 0, result.stderr)
        for name in names:
            aside = list(self.agent(name).glob("SAMI-RULES.md.replaced-*"))
            self.assertEqual(len(aside), 1, aside)
            self.assertIn(stamp, aside[0].name)
            self.assertFalse(aside[0].is_symlink())
            self.assertEqual(aside[0].read_text(encoding="utf-8"), f"# {name} rules\n")

    def test_a_path_moved_aside_twice_in_one_second_keeps_both_copies(self) -> None:
        """Each copy moved aside has a name of its own, so a second copy of the same profile path, moved
        aside in the same second, keeps the first."""
        links.write_stub(self.scratch.stubs, "date",
                         'if [[ "$*" == "-u +%Y%m%dT%H%M%SZ" ]]; then echo 20261231T000000Z; else exec /usr/bin/date "$@"; fi')
        agent = links.shared_profile(self.scratch, "shared")
        _ = (self.agent() / "notes.md").write_text("# Notes\n", encoding="utf-8")
        _ = self.overlay_rules()
        claude = str(self.root / "claude")
        copies = {"SAMI-RULES.md": ("# First\n", "# Second\n"), "notes.md": ("# Notes\n", "# Notes\n")}
        for launch in range(2):
            for name, texts in copies.items():
                (agent / name).unlink(missing_ok=True)
                _ = (agent / name).write_text(texts[launch], encoding="utf-8")
            _ = self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)
        for name, texts in copies.items():
            with self.subTest(name=name):
                self.assertEqual((agent / name).readlink(), self.agent() / name)
                aside = sorted(path.read_text(encoding="utf-8") for path in agent.glob(f"{name}.replaced-*"))
                self.assertEqual(aside, sorted(texts))

    def test_the_notice_names_the_checkout_that_is_not_installed(self) -> None:
        """A shim from another checkout with the installed DOTFILES_DIR inherited names its own checkout;
        the installed shim with another DOTFILES_DIR names that one."""
        other = self.root / "other-shim"
        (other / "shims").mkdir(parents=True)
        _ = shutil.copy2(links.DOTFILES / "shims/omp", other / "shims/omp")
        image = links.dotfiles_tree(self.root / "image")
        for shim, extra, named in (
            (other / "shims/omp", {}, other.resolve()),
            (None, {"DOTFILES_DIR": str(image)}, image),
        ):
            with self.subTest(named=named):
                result = self.run_omp(shim=shim, TMPDIR=str(self.root), **extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"omp: {named} is not the installed checkout;", result.stderr)

    def test_scope_selection_does_not_need_yq(self) -> None:
        links.write_stub(self.scratch.stubs, "yq", "exit 1")
        self.assert_context(self.omp(OMP_CONTEXT="personal"), "personal")
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.personal.json").read_bytes())


class CommittedScopes(unittest.TestCase):
    @staticmethod
    def read_list(name: str, expression: str) -> list[str]:
        return subprocess.run([links.REAL_YQ, "-r", expression, str(links.DOTFILES / "omp" / name)],
                              capture_output=True, text=True, check=True).stdout.splitlines()

    def test_the_checkout_carries_personal_alone_with_both_its_files(self) -> None:
        """Each context of this checkout has its settings and its MCP servers. Any other context is
        in the private overlay; config.local.yml, config.<profile>.local.yml and config.probe.yml are
        overlays of another kind."""
        omp = links.DOTFILES / "omp"
        configs = {path.name.removeprefix("config.").removesuffix(".yml") for path in omp.glob("config.*.yml")}
        configs = {word for word in configs if "." not in word} - {"local", "probe"}
        servers = {path.name.removeprefix("mcp.").removesuffix(".json") for path in omp.glob("mcp.*.json")}
        self.assertEqual(configs, {"personal"})
        self.assertEqual(servers, {"personal"})

    def test_personal_hides_the_shared_skills(self) -> None:
        ignored = set(self.read_list("config.personal.yml", ".skills.ignoredSkills[]"))
        self.assertLessEqual({"ctx-memory-ingest", "making-explainer-videos", "outside-message"}, ignored)

    def test_mcp_contexts_enable_and_deny_the_expected_servers(self) -> None:
        self.assertEqual(set(self.read_list("mcp.personal.json", ".mcpServers | keys | .[]")), {"apify", "chathub", "retell"})
        self.assertEqual(set(self.read_list("mcp.personal.json", ".disabledServers[]")), {"slack", "slack:slack"})
        self.assertFalse(os.path.lexists(links.DOTFILES / ".omp" / "mcp.json"))
