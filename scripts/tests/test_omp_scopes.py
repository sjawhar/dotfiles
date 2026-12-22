#!/usr/bin/env python3
"""shims/omp loads an MCP server or a skill only where omp/scopes.yml says it is used, and starts omp
without CLAUDE_CONFIG_DIR for every profile it sets up.

A session's context is its profile when that is `personal` or `theorem`, else OMP_CONTEXT when it is
one of the two, else the word in the machine's $XDG_CONFIG_HOME/omp/context. None of them, or a word
that is neither, is UNKNOWN, which loads no context-scoped entry. scripts/agent-session exports
OMP_CONTEXT=theorem into a session's environment after the shim has read the session's own context,
so each omp the session starts is `theorem`; session_env in scripts/agentbox sets it for a box's
session. A `host:` entry loads only on that short hostname, in every context. The shim builds the
profile's mcp.json from omp/mcp.json without the servers excluded here, and names a settings overlay
of the context's own right after the dotfiles overlays whose skills.ignoredSkills is omp/config.yml's
list, the machine's local overlay's, and every skill excluded here, and whose
skills.customDirectories is every directory those overlays and the profile's own config.yml list,
then each skill pool of skills-sources.json."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.tests import test_omp_profile_links as links

DOTFILES = links.DOTFILES
REAL_YQ = links.REAL_YQ
AGENTBOX = DOTFILES / "scripts" / "agentbox"
# The short hostname, as the shim reads it (`hostname -s`), and one that is not this machine's.
HOST = os.uname().nodename.split(".")[0]
ELSEWHERE = f"not-{HOST}"

SERVERS: dict[str, dict[str, object]] = {
    "everywhere": {"command": "true"},
    "here": {"command": "here"},
    "elsewhere": {"command": "elsewhere"},
    "work": {"type": "http", "url": "https://work.example/mcp"},
    "home": {"command": "home", "args": ["--flag"]},
}
MANIFEST = f"""# The test's omp/scopes.yml.
mcp:
  here: {{host: "{HOST}"}}
  elsewhere: {{host: "{ELSEWHERE}"}}
  work: {{context: theorem}}
  home: {{context: personal}}
  # A plugin's server, which omp/mcp.json does not define.
  "plugin:work": {{context: theorem}}
skills:
  here-skill: {{host: "{HOST}"}}
  elsewhere-skill: {{host: "{ELSEWHERE}"}}
  "work-*": {{context: theorem}}
  home-skill: {{context: personal}}
"""
# omp/mcp.json's own denylist, which the built file keeps.
DISABLED = ["kept"]
CONFIG_IGNORED = ["config-a", "config-b"]
UNKNOWN = "UNKNOWN"
# Per context: the servers a profile's mcp.json keeps, the servers its disabledServers adds after
# omp/mcp.json's own, and the skills its overlay adds after the configured ones. Host entries count
# in every context.
LOADS: dict[str, tuple[set[str], list[str], list[str]]] = {
    "personal": ({"everywhere", "here", "home"}, ["elsewhere", "work", "plugin:work"], ["elsewhere-skill", "work-*"]),
    "theorem": ({"everywhere", "here", "work"}, ["elsewhere", "home"], ["elsewhere-skill", "home-skill"]),
    UNKNOWN: ({"everywhere", "here"}, ["elsewhere", "work", "home", "plugin:work"],
              ["elsewhere-skill", "work-*", "home-skill"]),
}
# The test's skills-sources.json: a pool under the dotfiles root, one elsewhere, one turned off.
POOL_SOURCES = {"sources": [{"root": "plugins/a"}, {"root": "../elsewhere", "ompSkillsDir": "~/elsewhere/skills"},
                            {"root": "vendor/off", "omp": False},
                            {"root": "../ops", "ompSkillsDir": "~/ops/skills", "marketplace": "org/ops"}]}


def yaml_json(path: Path) -> object:
    """PATH's YAML as JSON, read by the yq the shim uses."""
    return json.loads(subprocess.run([REAL_YQ, "-o=json", ".", str(path)], capture_output=True, text=True,
                                     check=True).stdout)


def fields_of(stdout: str) -> dict[str, str]:
    """The stub omp's lines, each `NAME VALUE`, as a mapping."""
    fields: dict[str, str] = {}
    for line in stdout.splitlines():
        name, _, value = line.partition(" ")
        fields[name] = value
    return fields


class OmpScopes(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.scratch = links.default_layout(self.root)
        self.dot = self.scratch.dotfiles / "omp"
        (self.dot / "config.yml").unlink()
        (self.dot / "config.yml").write_text(
            "theme:\n  dark: titanium\nskills:\n  ignoredSkills:\n    - config-a\n    - config-b\n", encoding="utf-8")
        (self.dot / "mcp.json").write_text(
            json.dumps({"$schema": "x", "mcpServers": SERVERS, "disabledServers": DISABLED}, indent=2) + "\n",
            encoding="utf-8")
        (self.dot / "scopes.yml").write_text(MANIFEST, encoding="utf-8")
        self.caller = self.root / "caller.yml"
        self.caller.write_text("{}\n", encoding="utf-8")
        pools = self.scratch.dotfiles / "skills-sources.json"
        pools.unlink()
        pools.write_text(json.dumps(POOL_SOURCES) + "\n", encoding="utf-8")
        self.pools = [str(self.scratch.dotfiles / "plugins" / "a" / "skills"), "~/elsewhere/skills", "~/ops/skills"]

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def context_file(self, text: str | None) -> None:
        """The machine's context file holds TEXT, or there is none."""
        path = self.scratch.home / ".config" / "omp" / "context"
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text, encoding="utf-8")

    def agent(self, profile: str | None) -> Path:
        return self.scratch.omp / "agent" if profile is None else self.scratch.omp / "profiles" / profile / "agent"

    def omp(self, *args: str, **extra: str) -> dict[str, str]:
        """Launch the shim; omp's view of the launch, a field per line the stub omp printed."""
        result = self.scratch.run(*args, **extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = fields_of(result.stdout)
        self.assertIn("AGENT", fields, result.stdout)
        return fields

    def generated(self, profile: str | None, fields: dict[str, str], local: Path | None = None,
                  caller: tuple[str, ...] = ()) -> Path:
        """omp's overlay list is omp/config.yml, LOCAL when given, one overlay the shim built in the
        profile's agent directory, then CALLER's entries; that overlay. The local and scope overlays
        go between omp/config.yml and the caller's entries."""
        entries = fields["CONFIG"].split(":")
        head = [str(self.dot / "config.yml"), *([str(local)] if local else [])]
        self.assertEqual(entries[:len(head)], head, fields["CONFIG"])
        self.assertEqual(entries[len(head) + 1:], [*caller], fields["CONFIG"])
        overlay = Path(entries[len(head)])
        self.assertEqual(overlay.parent, self.agent(profile), fields["CONFIG"])
        return overlay

    def ignored(self, overlay: Path) -> list[str]:
        """The overlay's skills.ignoredSkills; beside it the overlay sets only skills.customDirectories,
        so it overrides nothing else."""
        data = yaml_json(overlay)
        assert isinstance(data, dict)
        self.assertEqual(list(data), ["skills"])
        self.assertLessEqual(set(data["skills"]), {"ignoredSkills", "customDirectories"})
        return data["skills"]["ignoredSkills"]

    def mcp(self, profile: str | None) -> dict[str, object]:
        path = self.agent(profile) / "mcp.json"
        self.assertFalse(path.is_symlink(), path)
        data = links.read_json(path)
        assert isinstance(data, dict)
        return data

    def servers(self, profile: str | None) -> object:
        return self.mcp(profile)["mcpServers"]

    def assert_scoped(self, profile: str | None, fields: dict[str, str], context: str) -> None:
        """PROFILE's launch loaded what CONTEXT loads: its mcp.json keeps those servers, each as
        omp/mcp.json defines it, and denies the excluded ones from any source; its overlay ignores
        the configured skills and the excluded ones."""
        servers, disabled, skills = LOADS[context]
        self.assertEqual(self.servers(profile), {name: SERVERS[name] for name in sorted(servers)})
        self.assertEqual(self.mcp(profile)["disabledServers"], DISABLED + disabled)
        self.assertEqual(self.ignored(self.generated(profile, fields)), CONFIG_IGNORED + skills)

    def test_other_checkout_builds_privately_without_writing_machine_state(self) -> None:
        # A machine install uses this checkout; a later launch from a different tree must
        # not repoint its existing rules or rebuild its default or named profile files.
        self.context_file("theorem\n")
        self.assert_scoped(None, self.omp(), "theorem")
        self.assert_scoped("theorem", self.omp("--profile", "theorem"), "theorem")
        for profile in (None, "theorem"):
            self.assertTrue((self.agent(profile) / "SAMI-RULES.md").exists())
        before = links.record(self.scratch.omp)

        other = links.dotfiles_tree(self.root / "other")
        for profile in (None, "theorem"):
            args = ("--profile", profile) if profile else ()
            result = self.scratch.run(*args, DOTFILES_DIR=str(other), TMPDIR=str(self.root))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(links.record(self.scratch.omp), before, "machine rules, overlays, MCP and mirrors changed")
            self.assertIn("private", result.stderr)
            scope = next(Path(p) for p in fields_of(result.stdout)["CONFIG"].split(":")
                         if Path(p).name == "config.scopes.theorem.yml")
            self.assertFalse(scope.is_relative_to(self.scratch.omp))
            self.assertTrue((scope.parent / "mcp.json").is_file())
            self.assertTrue((scope.parent / "SAMI-RULES.md").is_file())

    def run_bound_omp(self, checkout: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # Run with the same PATH ordering as agentbox, without a shared Docker daemon.
        shim = checkout / "shims/omp"
        command = [str(shim)]
        if bun := shutil.which("bun"):
            command = [bun, str(checkout / "scripts/agentbox-run.ts"), "omp"]
            run_dir = self.root / "box-runtime"
            run_dir.mkdir(exist_ok=True)
            env = {**env, "PATH": f"{shim.parent}:{env['PATH']}", "XDG_RUNTIME_DIR": str(run_dir)}
        return subprocess.run(command, capture_output=True, text=True, env=env, check=False, timeout=60)

    def test_a_box_bound_worktree_cannot_rewrite_shared_state(self) -> None:
        self.context_file("theorem\n")
        self.assert_scoped(None, self.omp(), "theorem")
        before = links.record(self.scratch.omp)
        other = links.dotfiles_tree(self.root / "bound")
        (other / "shims").unlink()
        (other / "shims").mkdir()
        _ = shutil.copy2(DOTFILES / "shims/omp", other / "shims/omp")
        env = {**self.scratch.env, "DOTFILES_DIR": str(other), "AGENTBOX_BOX": "agentbox-guard-test",
               "TMPDIR": str(self.root)}
        result = self.run_bound_omp(other, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(links.record(self.scratch.omp), before)
        self.assertIn("private", result.stderr)
        if shutil.which("bun"):
            self.assertRegex(result.stderr, r"agentbox-run \S+ agentbox-guard-test: omp ")

    def test_non_live_shim_cannot_write_even_with_inherited_live_checkout(self) -> None:
        self.context_file("theorem\n")
        self.assert_scoped(None, self.omp(), "theorem")
        before = links.record(self.scratch.omp)
        other = self.root / "other-shim"
        (other / "shims").mkdir(parents=True)
        _ = shutil.copy2(DOTFILES / "shims/omp", other / "shims/omp")
        result = subprocess.run([str(other / "shims/omp")], capture_output=True, text=True,
                                env=self.scratch.env, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("private", result.stderr)
        self.assertEqual(links.record(self.scratch.omp), before)

    def test_the_profile_name_is_the_context(self) -> None:
        for profile, machine in (("personal", "theorem\n"), ("theorem", "personal\n")):
            with self.subTest(profile=profile):
                self.context_file(machine)
                self.assert_scoped(profile, self.omp("--profile", profile), profile)

    def test_the_machine_file_is_the_context_of_any_other_profile(self) -> None:
        for word in ("personal", "theorem"):
            for profile in (None, "other"):
                with self.subTest(word=word, profile=profile):
                    self.context_file(f"  {word}\n")
                    args = ("--profile", profile) if profile else ()
                    self.assert_scoped(profile, self.omp(*args), word)

    def test_an_unknown_context_loads_no_context_entry(self) -> None:
        """A launch with no OMP_CONTEXT (a person's terminal, a pane opened with plain tmux, an
        `ssh <host> omp`) on a machine without the file: agents' sessions can be among them."""
        for text in (None, "", "work\n"):
            for profile in (None, "other"):
                with self.subTest(file=text, profile=profile):
                    self.context_file(text)
                    args = ("--profile", profile) if profile else ()
                    self.assert_scoped(profile, self.omp(*args), UNKNOWN)

    def test_omp_context_comes_after_the_profile_and_before_the_machine_file(self) -> None:
        """A word that is neither `personal` nor `theorem` leaves the context to the file."""
        for profile, variable, machine, context in (
            (None, "theorem", "personal\n", "theorem"),
            ("other", "theorem", "personal\n", "theorem"),
            (None, "personal", None, "personal"),
            ("personal", "theorem", None, "personal"),
            ("theorem", "personal", "personal\n", "theorem"),
            (None, "work", "personal\n", "personal"),
            (None, "", None, UNKNOWN),
        ):
            with self.subTest(profile=profile, variable=variable, machine=machine):
                self.context_file(machine)
                args = ("--profile", profile) if profile else ()
                self.assert_scoped(profile, self.omp(*args, OMP_CONTEXT=variable), context)

    def test_each_omp_a_session_starts_is_theorem(self) -> None:
        """scripts/agent-session exports OMP_CONTEXT=theorem, in place of a caller's value, after the
        shim has read the session's own context: a session the machine's file makes `personal` keeps
        its entries, and an omp started from its environment (an `omp -p` its tools run) loads no
        `personal` entry. Each context has an overlay of its own, so that launch leaves the session's
        overlay, which the running session watches, as it was."""
        self.context_file("personal\n")
        self.assertEqual(self.omp(OMP_CONTEXT="personal")["CONTEXT"], "theorem")
        parent = self.omp()
        self.assert_scoped(None, parent, "personal")
        self.assertEqual(parent["CONTEXT"], "theorem")
        overlay = self.generated(None, parent)
        before = overlay.read_bytes()
        child = self.omp(OMP_CONTEXT=parent["CONTEXT"], PI_CONFIG_FILES=parent["CONFIG"])
        self.assert_scoped(None, child, "theorem")
        self.assertNotEqual(self.generated(None, child), overlay)
        self.assertEqual(overlay.read_bytes(), before)

    def box_session_env(self) -> dict[str, str]:
        """The variables session_env in scripts/agentbox gives a box, from its `-e NAME=VALUE` lines. A
        bare `-e NAME` (`-e OMP_PROFILE`) passes the launcher's own value, or none, so it is left out."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = {**os.environ, "AGENTBOX_IDENTITY_FILE": str(root / "not-a-box"), "AGENTBOX_BOX": "",
               "AGENTBOX_HOST": HOST, "AGENTBOX_BOXES": str(root / "boxes"), "AGENTBOX_DISKS": str(root / "disks"),
               "AGENTBOX_CACHE_ROOT": str(root / "box-cache"), "XDG_CONFIG_HOME": str(root / "config"),
               "DOTFILES_DIR": str(DOTFILES)}
        body = ("NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; "
                "session_env agentbox-scopestest")
        result = subprocess.run(["bash", "-c", f"source {shlex.quote(str(AGENTBOX))}\n{body}"], env=env, text=True,
                                capture_output=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        values = [lines[i + 1] for i, line in enumerate(lines[:-1]) if line == "-e"]
        return dict(value.split("=", 1) for value in values if "=" in value)

    def test_a_box_session_is_theorem(self) -> None:
        """session_env in scripts/agentbox gives a box OMP_CONTEXT=theorem. A box mounts its machine's
        ~/.config/omp, so without it oryx's file would make each box session there `personal`."""
        box = self.box_session_env()
        self.assertEqual(box.get("OMP_CONTEXT"), "theorem")
        self.context_file("personal\n")
        self.assert_scoped(None, self.omp(OMP_CONTEXT=box["OMP_CONTEXT"], AGENTBOX_HOST=box["AGENTBOX_HOST"]),
                           "theorem")

    def test_a_host_entry_loads_only_on_its_host_in_every_context(self) -> None:
        for profile, text in (("personal", None), ("theorem", None), (None, None), (None, "personal")):
            with self.subTest(profile=profile, file=text):
                self.context_file(text)
                fields = self.omp(*(("--profile", profile) if profile else ()))
                servers = self.servers(profile)
                self.assertIn("here", servers)
                self.assertNotIn("elsewhere", servers)
                skills = self.ignored(self.generated(profile, fields))
                self.assertIn("elsewhere-skill", skills)
                self.assertNotIn("here-skill", skills)

    def test_an_agent_box_takes_its_machines_name(self) -> None:
        """A box shares its machine's ~/.omp, so it builds the same files under the machine's name
        (AGENTBOX_HOST, as for ENVOY_MACHINE_ID), not the box's own hostname."""
        fields = self.omp(AGENTBOX_HOST=f"{ELSEWHERE}.tail.example")
        servers = self.servers(None)
        self.assertIn("elsewhere", servers)
        self.assertNotIn("here", servers)
        skills = self.ignored(self.generated(None, fields))
        self.assertIn("here-skill", skills)
        self.assertNotIn("elsewhere-skill", skills)

    def test_a_launch_in_a_box_leaves_the_machines_files_naming_its_checkout(self) -> None:
        """The live box bind can repair shared files even with the image's DOTFILES_DIR in env.

        The same image path selected outside a box is not live and must build privately.
        """
        host = self.scratch.dotfiles.resolve()
        image = links.dotfiles_tree(self.root.resolve() / "opt" / "sami")
        agent = self.agent(None)
        rules = str(host / ".claude" / "CLAUDE.md")

        def launch(**extra: str) -> dict[str, str]:
            env = {**self.scratch.env, "DOTFILES_DIR": str(host), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                   **extra}
            if env.get("AGENTBOX_BOX"):
                result = self.run_bound_omp(host, env)
            else:
                result = subprocess.run([str(host / "shims" / "omp")], capture_output=True, text=True, env=env,
                                        check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            return fields_of(result.stdout)

        def built() -> dict[str, bytes]:
            return {name: (agent / name).read_bytes() for name in ("config.scopes.theorem.yml", "mcp.json")}

        def naming_the_image() -> list[str]:
            """The machine's files that name a path of the image's copy, a link by its target."""
            found: list[str] = []
            for path in agent.rglob("*"):
                if path.is_symlink():
                    text = os.readlink(path)
                elif path.is_file():
                    text = path.read_text(encoding="utf-8", errors="replace")
                else:
                    continue
                if str(image) in text:
                    found.append(str(path.relative_to(agent)))
            return sorted(found)

        on_host = launch(OMP_CONTEXT="theorem")
        self.assertEqual(links.link_target(agent / "SAMI-RULES.md"), rules)
        before = built()
        overlay = yaml_json(agent / "config.scopes.theorem.yml")
        assert isinstance(overlay, dict)
        self.assertIn(str(host / "plugins" / "a" / "skills"), overlay["skills"]["customDirectories"])
        self.assertEqual(naming_the_image(), [])

        box = self.box_session_env()
        # An omp a session in the box starts: the image launcher's DOTFILES_DIR, and the overlays the
        # session's own launch named.
        nested = {**{name: box[name] for name in ("AGENTBOX_BOX", "AGENTBOX_HOST", "OMP_CONTEXT")},
                  "DOTFILES_DIR": str(image), "PI_CONFIG_FILES": on_host["CONFIG"]}
        for name in before:
            (agent / name).unlink()
        (agent / "SAMI-RULES.md").unlink()
        (agent / "SAMI-RULES.md").symlink_to(image / ".claude/CLAUDE.md")
        in_box = launch(**nested)
        self.assertEqual(links.link_target(agent / "SAMI-RULES.md"), rules)
        self.assertEqual(built(), before)
        self.assertEqual(naming_the_image(), [])
        self.assertEqual(in_box["CONFIG"], on_host["CONFIG"])
        self.assertEqual(in_box["CLAUDE"], "unset")

        del nested["AGENTBOX_BOX"]
        outside = launch(**nested)
        self.assertEqual(built(), before)
        self.assertEqual(links.link_target(agent / "SAMI-RULES.md"), rules)
        self.assertEqual(naming_the_image(), [])
        self.assertIn(str(image / "omp/config.yml"), outside["CONFIG"])
        self.assertNotIn(str(agent / "config.scopes.theorem.yml"), outside["CONFIG"])

    def test_the_defaults_link_becomes_a_built_mcp_json_that_writes_do_not_cross(self) -> None:
        """installers/omp.sh linked ~/.omp/agent/mcp.json to omp/mcp.json; a write through that
        link (omp's own /mcp disable) changed the tracked file for every session."""
        shared = self.dot / "mcp.json"
        before = shared.read_bytes()
        (self.agent(None) / "mcp.json").symlink_to(shared)
        self.context_file("personal\n")
        self.assert_scoped(None, self.omp(), "personal")
        own = '{"mcpServers": {}}\n'
        (self.agent(None) / "mcp.json").write_text(own, encoding="utf-8")
        self.assertEqual(shared.read_bytes(), before)
        self.omp()
        self.assertEqual((self.agent(None) / "mcp.json").read_text(encoding="utf-8"), own)
        self.assertEqual(shared.read_bytes(), before)

    def test_the_overlay_adds_the_local_overlays_ignored_skills(self) -> None:
        self.context_file("personal\n")
        for profile, name in ((None, "config.local.yml"), ("other", "config.other.local.yml")):
            with self.subTest(profile=profile):
                local = self.dot / name
                local.write_text("skills:\n  ignoredSkills:\n    - local-a\n    - config-a\n", encoding="utf-8")
                args = ("--profile", profile) if profile else ()
                fields = self.omp(*args, PI_CONFIG_FILES=str(self.caller))
                overlay = self.generated(profile, fields, local, (str(self.caller),))
                self.assertEqual(self.ignored(overlay), CONFIG_IGNORED + ["local-a", "elsewhere-skill", "work-*"])
                # A local overlay that sets no list adds none.
                local.write_text("theme:\n  dark: other\n", encoding="utf-8")
                overlay = self.generated(profile, self.omp(*args), local)
                self.assertEqual(self.ignored(overlay), CONFIG_IGNORED + ["elsewhere-skill", "work-*"])
                local.unlink()

    def test_the_overlay_lists_every_skill_directory(self) -> None:
        """A later overlay's list replaces an earlier one's, so the overlay carries the directories of
        the local overlay, omp/config.yml and the profile's own config.yml (oryx's names
        ~/src/dojo/skills), then the pools. omp reads them at every skill discovery; it dropped the
        pools an extension fed it the first time a session named a skill it lacked (HOME-380)."""
        self.context_file("personal\n")
        (self.dot / "config.yml").unlink()
        (self.dot / "config.yml").write_text(
            "skills:\n  customDirectories:\n    - ~/config-dir\n    - ~/shared-dir\n", encoding="utf-8")
        local = self.dot / "config.local.yml"
        local.write_text("skills:\n  customDirectories:\n    - ~/local-dir\n    - ~/shared-dir\n", encoding="utf-8")
        (self.agent(None) / "config.yml").write_text("skills:\n  customDirectories:\n    - ~/profile-dir\n",
                                                     encoding="utf-8")
        data = yaml_json(self.generated(None, self.omp(), local))
        assert isinstance(data, dict)
        directories = data["skills"]["customDirectories"]
        self.assertEqual(len(directories), len(set(directories)), directories)
        self.assertEqual(set(directories),
                         {"~/local-dir", "~/shared-dir", "~/config-dir", "~/profile-dir", *self.pools})

    def test_a_pool_whose_marketplace_the_machine_skips_is_left_out(self) -> None:
        """The core-ops pool goes with core-ops's plugins: a machine whose omp/skip-marketplaces names
        its marketplace loads neither (HOME-406). A comment, or another marketplace, skips nothing."""
        self.context_file("personal\n")
        skip = self.scratch.home / ".config" / "omp" / "skip-marketplaces"
        for text, kept in (
            ("# none\norg/ops-other\n", True),
            ("# org/ops\nother/x\n", True),
            ("other/x\n  org/ops  # HOME-406\n", False),
        ):
            with self.subTest(text=text):
                skip.write_text(text, encoding="utf-8")
                data = yaml_json(self.generated(None, self.omp()))
                assert isinstance(data, dict)
                self.assertEqual("~/ops/skills" in data["skills"]["customDirectories"], kept)
                self.assertIn("~/elsewhere/skills", data["skills"]["customDirectories"])

    def test_a_nested_launch_names_one_overlay(self) -> None:
        """A session's PI_CONFIG_FILES reaches every omp it starts. The child drops the overlay its
        parent named and names its own; a child on a marked profile names none."""
        self.context_file("personal\n")
        parent = self.omp(PI_CONFIG_FILES=str(self.caller))
        self.generated(None, parent, caller=(str(self.caller),))
        child = self.omp(PI_CONFIG_FILES=parent["CONFIG"])
        self.generated(None, child, caller=(str(self.caller),))
        other = self.omp("--profile", "theorem", PI_CONFIG_FILES=parent["CONFIG"])
        self.assertEqual(self.ignored(self.generated("theorem", other, caller=(str(self.caller),))),
                         CONFIG_IGNORED + LOADS["theorem"][2])
        grandchild = self.omp("--profile", "theorem", PI_CONFIG_FILES=other["CONFIG"])
        self.generated("theorem", grandchild, caller=(str(self.caller),))
        (self.scratch.omp / "profiles" / "m").mkdir(parents=True)
        (self.scratch.omp / "profiles" / "m" / ".no-shared-setup").touch()
        marked = self.omp("--profile", "m", PI_CONFIG_FILES=parent["CONFIG"])
        self.assertEqual(marked["CONFIG"].split(":"), [str(self.dot / "config.yml"), str(self.caller)])

    def test_claude_config_dir_is_dropped_for_every_profile_the_shim_sets_up(self) -> None:
        """With CLAUDE_CONFIG_DIR set, omp reads Claude Code's plugin registry and loads its stale
        plugin copies as duplicate skills. A marked profile's owner manages its setup and keeps it."""
        claude = str(self.root / "claude")
        links.shared_profile(self.scratch, "shared")
        (self.scratch.omp / "profiles" / "m").mkdir(parents=True)
        (self.scratch.omp / "profiles" / "m" / ".no-shared-setup").touch()
        for args, expected in (((), "unset"), (("--profile", "theorem"), "unset"), (("--profile", "shared"), "unset"),
                               (("--profile", "m"), claude)):
            with self.subTest(args=args):
                self.assertEqual(self.omp(*args, CLAUDE_CONFIG_DIR=claude)["CLAUDE"], expected)

    def test_a_shared_state_profile_builds_its_own_mcp_json(self) -> None:
        """A profile with models.overlay.yml links every other entry to the default's; its mcp.json
        and overlay are its own, for its own context, and a second launch still starts."""
        self.context_file("personal\n")
        self.assert_scoped(None, self.omp(), "personal")
        links.shared_profile(self.scratch, "theorem")
        for launch in ("first", "second"):
            with self.subTest(launch=launch):
                self.assert_scoped("theorem", self.omp("--profile", "theorem"), "theorem")
        self.assert_scoped(None, self.omp(), "personal")

    def rules(self) -> Path:
        """The rules file every session reads: .claude/CLAUDE.md of the launch's checkout."""
        return self.scratch.dotfiles / ".claude" / "CLAUDE.md"

    def test_one_launch_links_the_users_rules_into_a_fresh_home(self) -> None:
        """Most machines take a change through scripts/dotfiles-follow, which never runs
        installers/omp.sh, so the shim links ~/.omp/agent/SAMI-RULES.md to .claude/CLAUDE.md itself
        (omp/config.yml names it in contextFiles.extra) before it drops CLAUDE_CONFIG_DIR. A mirrored
        profile then holds a copy of it and a profile with models.overlay.yml a link to it."""
        claude = str(self.root / "claude")
        link = self.agent(None) / "SAMI-RULES.md"
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(self.omp("--profile", "theorem", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual(links.link_target(link), str(self.rules()))
        self.assertFalse((self.agent("theorem") / "SAMI-RULES.md").is_symlink())
        self.assertEqual((self.agent("theorem") / "SAMI-RULES.md").read_bytes(), self.rules().read_bytes())
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        links.shared_profile(self.scratch, "shared")
        self.assertEqual(self.omp("--profile", "shared", CLAUDE_CONFIG_DIR=claude)["CLAUDE"], "unset")
        self.assertEqual(links.link_target(self.agent("shared") / "SAMI-RULES.md"), str(link))

    def test_a_launch_without_readable_rules_keeps_claude_config_dir(self) -> None:
        """With no .claude/CLAUDE.md to link to, CLAUDE_CONFIG_DIR is how the session gets Sami's
        rules: the launch keeps it and says so once."""
        claude = str(self.root / "claude")
        (self.scratch.dotfiles / ".claude").unlink()
        (self.scratch.dotfiles / ".claude").mkdir()
        for args in ((), ("--profile", "theorem")):
            with self.subTest(args=args):
                result = self.scratch.run(*args, CLAUDE_CONFIG_DIR=claude)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(fields_of(result.stdout)["CLAUDE"], claude)
                self.assertEqual(result.stderr.count("CLAUDE_CONFIG_DIR"), 1, result.stderr)

    def test_a_rules_file_someone_put_there_stays_and_a_stale_link_moves(self) -> None:
        link = self.agent(None) / "SAMI-RULES.md"
        link.write_text("# Own rules\n", encoding="utf-8")
        self.assertEqual(self.omp(CLAUDE_CONFIG_DIR=str(self.root / "claude"))["CLAUDE"], "unset")
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(encoding="utf-8"), "# Own rules\n")
        link.unlink()
        link.symlink_to(self.root / "old-checkout" / ".claude" / "CLAUDE.md")
        self.omp()
        self.assertEqual(links.link_target(link), str(self.rules()))

    def test_without_a_working_yq_a_launch_starts_unscoped_and_says_so(self) -> None:
        # A failing stub, not a missing one: a runner image can carry its own yq further down PATH
        # (GitHub's ubuntu-24.04 has /usr/bin/yq), which a removed stub would let the shim find.
        links.write_stub(self.scratch.stubs, "yq", "exit 1")
        self.context_file("personal\n")
        for profile in (None, "theorem"):
            with self.subTest(profile=profile):
                result = self.scratch.run(*(("--profile", profile) if profile else ()))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("yq", result.stderr)
                self.assertEqual(fields_of(result.stdout)["CONFIG"].split(":"), [str(self.dot / "config.yml")])
                self.assertEqual((self.agent(profile) / "mcp.json").read_bytes(), (self.dot / "mcp.json").read_bytes())

    def test_concurrent_launches_never_meet_a_partial_file(self) -> None:
        """Each omp keeps reading its mcp.json and overlay until every launch has started omp, so
        every rebuild after its own happens while it reads. A rebuild that wrote in place (truncate,
        then write) shows them empty for the length of a yq run."""
        tool = next((self.scratch.home / ".mise" / "installs").glob("*/*/bin"))
        links.write_stub(tool, "omp", """agent="$HOME/.omp/agent"
[[ -n "${OMP_PROFILE:-}" ]] && agent="$HOME/.omp/profiles/$OMP_PROFILE/agent"
overlay=""
IFS=: read -ra entries <<<"$PI_CONFIG_FILES"
for entry in "${entries[@]}"; do [[ "$entry" != "$agent"/* ]] || overlay="$entry"; done
[[ -z "${STARTED:-}" ]] || echo started >>"$STARTED"
exec python3 - "$agent/mcp.json" "$overlay" <<'PY'
import json, os, sys, time
mcp, overlay = sys.argv[1:]
started, launches = os.environ.get("STARTED"), int(os.environ.get("LAUNCHES", "0"))
bad = set()
deadline = time.monotonic() + 30
while True:
    try:
        json.load(open(mcp))["mcpServers"]
    except Exception:
        bad.add("mcp.json")
    try:
        if not open(overlay).read().startswith("skills:"):
            bad.add("overlay")
    except Exception:
        bad.add("overlay")
    if not started or len(open(started).read().split()) >= launches or time.monotonic() > deadline:
        break
    time.sleep(0.001)
print("partial: " + " ".join(sorted(bad)) if bad else "whole")
PY""")
        self.context_file("personal\n")
        for env in ({}, {"OMP_PROFILE": "theorem"}):
            self.scratch.run(**env)
        before = {p: sorted(os.listdir(self.agent(p))) for p in (None, "theorem")}
        started = self.root / "started"
        envs = [{}, {"OMP_PROFILE": "theorem"}] * 12
        count = {"STARTED": str(started), "LAUNCHES": str(len(envs))}
        with ThreadPoolExecutor(len(envs)) as pool:
            futures = [pool.submit(self.scratch.run, **env, **count) for env in envs[:2]]
            # The rest start once an omp reads, so their rebuilds happen under its reads.
            deadline = time.monotonic() + 30
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            futures += [pool.submit(self.scratch.run, **env, **count) for env in envs[2:]]
            results = [future.result() for future in futures]
        self.assertEqual(len(started.read_text(encoding="utf-8").split()), len(envs))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "whole\n", result.stderr)
        # No launch left a temporary file behind.
        self.assertEqual({p: sorted(os.listdir(self.agent(p))) for p in (None, "theorem")}, before)


class CommittedScopes(unittest.TestCase):
    def test_the_manifest_names_known_servers_and_scopes(self) -> None:
        """A server entry names a server of omp/mcp.json, or a plugin's as `<plugin>:<server>`."""
        manifest = yaml_json(DOTFILES / "omp" / "scopes.yml")
        assert isinstance(manifest, dict)
        servers = links.read_json(DOTFILES / "omp" / "mcp.json")
        assert isinstance(servers, dict)
        self.assertLessEqual(set(manifest), {"mcp", "skills"})
        for kind, entries in manifest.items():
            for name, entry in entries.items():
                with self.subTest(kind=kind, name=name):
                    if kind == "mcp" and ":" not in name:
                        self.assertIn(name, servers["mcpServers"])
                    self.assertTrue(entry, "an entry with no scope loads everywhere: leave it out")
                    self.assertLessEqual(set(entry), {"context", "host"})
                    self.assertIn(entry.get("context", "personal"), ("personal", "theorem"))
                    self.assertIsInstance(entry.get("host", ""), str)

    def test_chathub_is_a_user_server_and_the_project_file_is_gone(self) -> None:
        servers = links.read_json(DOTFILES / "omp" / "mcp.json")
        assert isinstance(servers, dict)
        self.assertIn("chathub", servers["mcpServers"])
        self.assertFalse(os.path.lexists(DOTFILES / ".omp" / "mcp.json"))

    def test_a_theorem_session_loads_no_personal_server(self) -> None:
        """With the committed omp/mcp.json and omp/scopes.yml, a launch whose OMP_CONTEXT is theorem
        (an omp a session starts, or a box's session) keeps no `context: personal` server and denies
        each one, Retell's among them, also on a machine whose file says `personal`."""
        manifest = yaml_json(DOTFILES / "omp" / "scopes.yml")
        assert isinstance(manifest, dict)
        personal = [name for name, entry in manifest["mcp"].items() if entry.get("context") == "personal"]
        self.assertTrue(personal)
        with tempfile.TemporaryDirectory() as temp:
            scratch = links.default_layout(Path(temp))
            for name in ("mcp.json", "scopes.yml"):
                (scratch.dotfiles / "omp" / name).write_bytes((DOTFILES / "omp" / name).read_bytes())
            (scratch.home / ".config" / "omp").mkdir(parents=True)
            (scratch.home / ".config" / "omp" / "context").write_text("personal\n", encoding="utf-8")
            result = scratch.run(OMP_CONTEXT="theorem")
            self.assertEqual(result.returncode, 0, result.stderr)
            built = links.read_json(scratch.omp / "agent" / "mcp.json")
        assert isinstance(built, dict)
        for name in personal:
            with self.subTest(server=name):
                self.assertNotIn(name, built["mcpServers"])
                self.assertIn(name, built["disabledServers"])


if __name__ == "__main__":
    unittest.main()
