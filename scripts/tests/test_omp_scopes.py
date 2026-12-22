#!/usr/bin/env python3
"""Oh My Pi selects committed per-context settings without writing overrides into its agent dir."""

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


def fields_of(stdout: str) -> dict[str, str]:
    return {name: value for name, _, value in (line.partition(" ") for line in stdout.splitlines())}


class OmpScopes(BoundedTestCase):
    @cached_property
    def scratch(self) -> links.Scratch:
        return links.default_layout(self.root)

    @property
    def dot(self) -> Path:
        return self.scratch.dotfiles / "omp"

    def context_file(self, text: str) -> None:
        path = self.scratch.home / ".config" / "omp" / "context"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def agent(self, profile: str | None = None) -> Path:
        return self.scratch.omp / "agent" if profile is None else self.scratch.omp / "profiles" / profile / "agent"

    def run_omp(self, *args: str, shim: Path = links.SHIM, **extra: str) -> subprocess.CompletedProcess[str]:
        # BoundedTestCase.launch returns strings when text=True.
        return cast("subprocess.CompletedProcess[str]", self.launch(  # pyright: ignore[reportUnknownMemberType]
            [str(shim), *args], env={**self.scratch.env, **extra}, text=True, timeout=60,
        ))

    def omp(self, *args: str, shim: Path = links.SHIM, **extra: str) -> dict[str, str]:
        result = self.run_omp(*args, shim=shim, **extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = fields_of(result.stdout)
        self.assertIn("AGENT", fields, result.stdout)
        return fields

    def assert_context(self, fields: dict[str, str], context: str, *later: Path) -> None:
        self.assertEqual(fields["CONFIG"].split(":"), [
            str(self.dot / "config.yml"), str(self.dot / f"config.{context}.yml"), *map(str, later),
        ])
        self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [])

    def test_profile_env_machine_then_theorem(self) -> None:
        for profile, variable, machine, context in (
            (None, "", None, "theorem"),
            (None, "", "  personal\n", "personal"),
            (None, "theorem", "personal\n", "theorem"),
            ("other", "personal", "theorem\n", "personal"),
            ("personal", "theorem", "theorem\n", "personal"),
            ("theorem", "personal", "personal\n", "theorem"),
            (None, "invalid", "personal\n", "personal"),
            (None, "invalid", "invalid\n", "theorem"),
        ):
            with self.subTest(profile=profile, variable=variable, machine=machine):
                if machine is not None:
                    self.context_file(machine)
                args = ("--profile", profile) if profile else ()
                self.assert_context(self.omp(*args, OMP_CONTEXT=variable), context)
                mcp = self.agent(profile) / "mcp.json"
                self.assertFalse(mcp.is_symlink())
                self.assertEqual(mcp.read_bytes(), (links.DOTFILES / "omp" / f"mcp.{context}.json").read_bytes())

    def test_nested_launch_replaces_context_before_local_and_caller_overlays(self) -> None:
        self.context_file("personal\n")
        caller = self.root / "caller.yml"
        parent_local = self.dot / "config.local.yml"
        child_local = self.dot / "config.other.local.yml"
        for path in (caller, parent_local, child_local):
            _ = path.write_text("{}\n", encoding="utf-8")
        parent = self.omp(PI_CONFIG_FILES=str(caller))
        self.assert_context(parent, "personal", parent_local, caller)
        self.assertEqual(parent["CONTEXT"], "theorem")
        inherited = (f"{parent['CONFIG']}:{self.root}/alternate/omp/config.theorem.yml:"
                     f"{self.agent()}/config.scopes.theorem.yml:{self.agent()}/config.scopes.yml")
        child = self.omp("--profile", "other", PI_CONFIG_FILES=inherited, OMP_CONTEXT=parent["CONTEXT"])
        self.assert_context(child, "theorem", child_local, caller)

    def test_stamped_release_keeps_context_between_base_and_local_overlays(self) -> None:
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
                         [str(path) for path in (self.dot / "config.yml", self.dot / "config.theorem.yml",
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

    def test_worktree_launch_leaves_shared_settings_untouched(self) -> None:
        alternate = links.dotfiles_tree(self.root / "worktree")
        # An older checkout still supplies the inputs the original shim would generate from.
        _ = (alternate / "omp" / "scopes.yml").write_text("{}\n", encoding="utf-8")
        _ = (alternate / "omp" / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
        pools = alternate / "skills-sources.json"
        pools.unlink(missing_ok=True)
        _ = pools.write_text('{"sources":[{"root":"vendor/compound-engineering"}]}\n', encoding="utf-8")
        shared = self.agent()
        watching = shared / "config.scopes.theorem.yml"
        original = "skills:\n  customDirectories:\n    - ~/.dotfiles/vendor/compound-engineering/skills\n"
        _ = watching.write_text(original, encoding="utf-8")
        original_stat = watching.stat()
        base = shared / "config.yml"
        settings_before = base.read_bytes()
        other_overlay = links.shared_profile(self.scratch, "other") / watching.name
        _ = other_overlay.write_text("skills: {}\n", encoding="utf-8")

        _ = self.omp(DOTFILES_DIR=str(alternate), OMP_CONTEXT="theorem")

        self.assertEqual(watching.read_text(encoding="utf-8"), original)
        self.assertEqual(watching.stat().st_ino, original_stat.st_ino)
        self.assertEqual(watching.stat().st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(base.read_bytes(), settings_before)
        self.assertEqual(other_overlay.read_text(encoding="utf-8"), "skills: {}\n")
        self.assertEqual(set(self.scratch.omp.rglob("config.scopes*")), {watching, other_overlay})

    def box_session_env(self) -> dict[str, str]:
        script = shlex.quote(str(links.DOTFILES / "scripts" / "agentbox"))
        env = {
            **os.environ, **self.scratch.env,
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

    def test_box_uses_host_checkout_and_theorem_context(self) -> None:
        host = self.scratch.dotfiles
        (host / "shims").unlink()
        (host / "shims").mkdir()
        shim = host / "shims" / "omp"
        _ = shutil.copy2(links.SHIM, shim)
        image = links.dotfiles_tree(self.root / "opt" / "sami")
        self.context_file("personal\n")
        box = self.box_session_env()
        fields = self.omp(shim=shim, DOTFILES_DIR=str(image), AGENTBOX_BOX=box["AGENTBOX_BOX"],
                          OMP_CONTEXT=box["OMP_CONTEXT"])
        self.assertEqual(box["OMP_CONTEXT"], "theorem")
        self.assert_context(fields, "theorem")
        self.assertEqual((self.agent() / "SAMI-RULES.md").readlink(), host / ".claude" / "CLAUDE.md")
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.theorem.json").read_bytes())

    def test_default_mcp_link_becomes_a_copy_and_local_edits_win(self) -> None:
        shared = self.dot / "mcp.theorem.json"
        before = shared.read_bytes()
        profile = self.agent() / "mcp.json"
        profile.symlink_to(shared)
        self.assert_context(self.omp(), "theorem")
        self.assertFalse(profile.is_symlink())
        self.assertEqual(profile.read_bytes(), before)
        edited = b'{"mcpServers": {}}\n'
        _ = profile.write_bytes(edited)
        self.context_file("personal\n")
        self.assert_context(self.omp(), "personal")
        self.assertEqual(shared.read_bytes(), before)
        self.assertEqual(profile.read_bytes(), edited)

    def test_shared_state_profile_uses_its_own_mcp_and_leaves_legacy_settings_alone(self) -> None:
        self.context_file("personal\n")
        self.assert_context(self.omp(), "personal")
        default_mcp = (self.agent() / "mcp.json").read_bytes()
        profile = links.shared_profile(self.scratch, "theorem")
        watching = self.agent() / "config.scopes.yml"
        _ = watching.write_text("skills: {}\n", encoding="utf-8")
        for _ in range(2):
            fields = self.omp("--profile", "theorem")
            self.assertEqual(fields["CONFIG"], f"{self.dot}/config.yml:{self.dot}/config.theorem.yml")
            self.assertFalse((profile / "mcp.json").is_symlink())
            self.assertEqual((profile / "mcp.json").read_bytes(), (self.dot / "mcp.theorem.json").read_bytes())
            self.assertEqual((self.agent() / "mcp.json").read_bytes(), default_mcp)
            self.assertEqual(watching.read_text(encoding="utf-8"), "skills: {}\n")
            self.assertEqual(list(self.scratch.omp.rglob("config.scopes*")), [watching])

    def test_one_launch_links_rules_and_managed_profiles_drop_claude_config_dir(self) -> None:
        """Most machines take a change through scripts/dotfiles-follow, which never runs
        installers/omp.sh, so the shim links ~/.omp/agent/SAMI-RULES.md to .claude/CLAUDE.md itself
        (omp/config.yml names it in contextFiles.extra) before it drops CLAUDE_CONFIG_DIR. A mirrored
        profile then holds a copy of it and a profile with models.overlay.yml a link to it."""
        claude = str(self.root / "claude")
        link = self.agent() / "SAMI-RULES.md"
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(self.omp("--profile", "theorem", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual(link.readlink(), self.scratch.dotfiles / ".claude" / "CLAUDE.md")
        theorem_rules = self.agent("theorem") / "SAMI-RULES.md"
        self.assertFalse(theorem_rules.is_symlink())
        self.assertEqual(theorem_rules.read_bytes(), link.read_bytes())
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        _ = links.shared_profile(self.scratch, "shared")
        self.assertEqual(self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual((self.agent("shared") / "SAMI-RULES.md").readlink(), link)

    def test_a_launch_without_readable_rules_keeps_claude_config_dir(self) -> None:
        """With no .claude/CLAUDE.md to link to, CLAUDE_CONFIG_DIR is how the session gets Sami's
        rules: the launch keeps it and says so once."""
        claude = str(self.root / "claude")
        (self.scratch.dotfiles / ".claude").unlink()
        (self.scratch.dotfiles / ".claude").mkdir()
        for args in ((), ("--profile", "theorem")):
            with self.subTest(args=args):
                result = self.run_omp(*args, CLAUDE_CONFIG_DIR=claude)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(fields_of(result.stdout)["CLAUDE"], claude)
                self.assertEqual(result.stderr.count("CLAUDE_CONFIG_DIR"), 1, result.stderr)

    def test_a_rules_file_someone_put_there_stays_and_a_stale_link_moves(self) -> None:
        link = self.agent() / "SAMI-RULES.md"
        _ = link.write_text("# Own rules\n", encoding="utf-8")
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=str(self.root / "claude"))["CLAUDE"], "unset")
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(encoding="utf-8"), "# Own rules\n")
        link.unlink()
        link.symlink_to(self.root / "old-checkout" / ".claude" / "CLAUDE.md")
        _ = self.omp()
        self.assertEqual(link.readlink(), self.scratch.dotfiles / ".claude" / "CLAUDE.md")

    def test_scope_selection_does_not_need_yq(self) -> None:
        links.write_stub(self.scratch.stubs, "yq", "exit 1")
        self.assert_context(self.omp(OMP_CONTEXT="personal"), "personal")
        self.assertEqual((self.agent() / "mcp.json").read_bytes(), (self.dot / "mcp.personal.json").read_bytes())


class CommittedScopes(unittest.TestCase):
    @staticmethod
    def read_list(name: str, expression: str) -> list[str]:
        return subprocess.run([links.REAL_YQ, "-r", expression, str(links.DOTFILES / "omp" / name)],
                              capture_output=True, text=True, check=True).stdout.splitlines()

    def test_ignored_skills_only_differ_by_context(self) -> None:
        theorem, personal = [set(self.read_list(f"config.{context}.yml", ".skills.ignoredSkills[]"))
                             for context in ("theorem", "personal")]
        self.assertEqual(theorem - personal, {"skiplagged", "story-development", "chat-hub"})
        self.assertEqual(personal - theorem, {"disk-hygiene", "making-explainer-videos", "outside-message",
                                              "skill-librarian", "writing-a-standup-recap"})
        self.assertIn("ctx-memory-ingest", theorem & personal)

    def test_mcp_contexts_enable_and_deny_the_expected_servers(self) -> None:
        for context, servers, disabled in (
            ("theorem", {"apify", "slack"}, {"chathub", "retell"}),
            ("personal", {"apify", "chathub", "retell"}, {"slack", "slack:slack"}),
        ):
            with self.subTest(context=context):
                name = f"mcp.{context}.json"
                self.assertEqual(set(self.read_list(name, ".mcpServers | keys | .[]")), servers)
                self.assertEqual(set(self.read_list(name, ".disabledServers[]")), disabled)
        self.assertFalse(os.path.lexists(links.DOTFILES / ".omp" / "mcp.json"))
