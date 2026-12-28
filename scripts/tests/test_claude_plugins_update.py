#!/usr/bin/env python3
"""scripts/claude-plugins-update, alone and as the step of scripts/dotfiles-sync's tools step.

Claude Code 2.1.316 (measured on 2026-12-20) answers `claude plugin marketplace update knives` with
"Marketplace 'knives' not found", and leaves knives out of `claude plugin marketplace list`, once
.claude/settings.json pins knives to another ref than the one it registered, until `claude plugin
marketplace add sjawhar/knives#<ref>` registers it again. So a pin moved by commit reaches a
machine's copy only through that add. Every Claude Code process costs minutes of CPU on a loaded
box, so a run with nothing to do starts none.

Technique: a fake `claude` that keeps Claude Code's two records, plugins/known_marketplaces.json and
plugins/installed_plugins.json, under $CLAUDE_CONFIG_DIR as Claude Code does, reads the declarations
from $CLAUDE_CONFIG_DIR/settings.json, refuses an update or an add as Claude Code does, and logs
each call; a ~/.dotfiles that is a git repository holding this repository's marketplace.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, final, override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "claude-plugins-update"
SYNC = DOTFILES / "scripts" / "dotfiles-sync"


def test_tracked_settings_keep_claude_rewrite_format() -> None:
    text = (DOTFILES / ".claude" / "settings.json").read_bytes()
    settings = cast(dict[str, dict[str, object]], json.loads(text))
    assert text == (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode()
    assert list(settings["permissions"])[-2:] == ["deny", "defaultMode"]
    assert list(settings["enabledPlugins"])[-1:] == ["agent-infra@agent-infra"]
    assert list(settings["extraKnownMarketplaces"])[-1:] == ["agent-infra"]


FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

config = Path(os.environ["CLAUDE_CONFIG_DIR"])
known_path = config / "plugins" / "known_marketplaces.json"
installed_path = config / "plugins" / "installed_plugins.json"
state_path = Path(os.environ["FAKE_CLAUDE_STATE"])
state = json.loads(state_path.read_text())
known = json.loads(known_path.read_text())
installed = json.loads(installed_path.read_text())
args = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
    log.write(json.dumps({"args": args, "config": str(config)}) + "\n")
settings = json.loads((config / "settings.json").read_text())
declared = {name: entry["source"] for name, entry in settings.get("extraKnownMarketplaces", {}).items()}
now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def save():
    known_path.write_text(json.dumps(known))
    installed_path.write_text(json.dumps(installed))
    state_path.write_text(json.dumps(state))


def key(source):
    if source["source"] == "settings":
        return source["name"]
    return source["repo"] + ("#" + source["ref"] if source.get("ref") else "")


def refuse(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def fetch_catalog(name, source):
    catalog = state["catalogs"][key(source)]
    location = config / "plugins" / "marketplaces" / name
    if "revision" in catalog:
        subprocess.run(["git", "-C", str(location), "reset", "--hard", catalog["revision"]],
                       check=True, capture_output=True)
    elif "packages" in catalog:
        entries = []
        for plugin, skills in catalog["packages"].items():
            package = location / "plugins" / plugin
            (package / ".claude-plugin").mkdir(parents=True, exist_ok=True)
            (package / ".claude-plugin/plugin.json").write_text(json.dumps({
                "name": plugin, "version": catalog["plugins"][plugin],
            }))
            for skill in skills:
                folder = package / "skills" / skill
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "SKILL.md").write_text("synthetic skill\n")
            entries.append({"name": plugin, "source": "./plugins/" + plugin, "version": catalog["plugins"][plugin]})
        (location / ".claude-plugin").mkdir(exist_ok=True)
        (location / ".claude-plugin/marketplace.json").write_text(json.dumps({"name": name, "plugins": entries}))
    known[name] = {"source": source, "installLocation": str(location), "lastUpdated": now}
    state.setdefault("fetched", {})[name] = key(source)
    save()


if " ".join(args) in state.get("fail", []):
    refuse("simulated failure: " + " ".join(args))
if args[:1] == ["--setting-sources"]:
    if os.environ.get("CLAUDE_CODE_SYNC_PLUGIN_INSTALL") != "1":
        refuse("inline marketplace sync was not requested")
    if args[1:3] == ["", "--settings"]:
        chosen = json.loads(Path(args[3]).read_text())
        inline = {name: entry["source"] for name, entry in chosen["extraKnownMarketplaces"].items()}
    else:
        inline = declared
    for name, source in inline.items():
        if source["source"] == "settings":
            fetch_catalog(name, source)
elif args[:3] == ["plugin", "marketplace", "add"]:
    repo, _, ref = args[3].partition("#")
    source = {"source": "github", "repo": repo, **({"ref": ref} if ref else {})}
    name = state["catalogs"][key(source)]["name"]
    if name in declared and declared[name] != source:
        refuse(f'Cannot add marketplace "{name}": its source doesn\'t match its extraKnownMarketplaces entry')
    if name in known and known[name]["source"] == source:
        print(f"Marketplace '{name}' already on disk")
        sys.exit(0)
    fetch_catalog(name, source)
    # Claude Code writes the marketplace it adds into the user settings, the whole file in its own
    # key order and indentation; FAKE_CLAUDE_SETTINGS_EDIT stands for a change of what it holds.
    rewritten = json.loads((config / "settings.json").read_text())
    if os.environ.get("FAKE_CLAUDE_SETTINGS_EDIT"):
        rewritten["editedDuringTheRun"] = True
    (config / "settings.json").write_text(json.dumps(rewritten, indent=4, sort_keys=True))
elif args[:3] == ["plugin", "marketplace", "update"]:
    name = args[3]
    if name not in known or (name in declared and declared[name] != known[name]["source"]):
        refuse(f"Marketplace '{name}' not found")
    fetch_catalog(name, known[name]["source"])
elif args[:2] == ["plugin", "list"] and args[2:] == ["--json"]:
    print(json.dumps([{"id": plugin, **record, "enabled": settings.get("enabledPlugins", {}).get(plugin, False)
                       and plugin not in state.get("inactive", [])}
                      for plugin, entries in installed["plugins"].items() for record in entries]))
elif args[:2] in (["plugin", "install"], ["plugin", "update"]):
    plugin, _, market = args[2].rpartition("@")
    fetched = state.get("fetched", {}).get(market)
    if fetched is None:
        refuse(f'Plugin "{plugin}" not found')
    catalog = state["catalogs"][fetched]
    record = {"scope": "user", "version": catalog["plugins"][plugin], "gitCommitSha": catalog["sha"]}
    if "packages" in catalog:
        import shutil
        package = Path(known[market]["installLocation"]) / "plugins" / plugin
        target = config / "plugins" / "cache" / market / plugin / record["version"]
        shutil.copytree(package, target, dirs_exist_ok=True)
        record["installPath"] = str(target)
    other_scopes = [r for r in installed["plugins"].get(args[2], []) if r["scope"] != "user"]
    if args[3:] == ["--scope", "user"] or not other_scopes:
        installed["plugins"][args[2]] = [record, *other_scopes]
    else:
        installed["plugins"][args[2]] = [*other_scopes[1:], {**record, "scope": other_scopes[0]["scope"]}]
    save()
else:
    refuse("fake claude: unexpected call " + " ".join(args))
"""

FRESH = "fresh"
LONG_AGO = "2026-11-17T11:24:18.193Z"

# What .claude/settings.json declares after the pins of 2026-12-20: knives, gws-accounts and
# ctx-memory at a tag, legion-plugins declared but never registered on the machine, sjawhar unpinned.
DECLARED = {
    "sjawhar": {"source": {"source": "github", "repo": "sjawhar/dotfiles"}},
    "knives": {"source": {"source": "github", "repo": "sjawhar/knives", "ref": "v7.4.0"}},
    "gws-accounts": {"source": {"source": "github", "repo": "sjawhar/gws-accounts", "ref": "v0.1.12"}},
    "ctx-memory": {"source": {"source": "github", "repo": "sjawhar/ctx-memory", "ref": "v0.4.14"}},
    "legion-plugins": {"source": {"source": "github", "repo": "sjawhar/legion"}},
}

CATALOGS = {
    "sjawhar/dotfiles": {"name": "sjawhar", "sha": "0" * 40, "plugins": {"sjawhar": "main"}},
    "sjawhar/knives": {"name": "knives", "sha": "1" * 40, "plugins": {"knives": "7.4.1-main"}},
    "sjawhar/knives#v7.4.0": {"name": "knives", "sha": "2" * 40, "plugins": {"knives": "7.4.0"}},
    "sjawhar/gws-accounts#v0.1.12": {"name": "gws-accounts", "sha": "3" * 40, "plugins": {"gws-accounts": "b4f0ddc0f9af"}},
    "sjawhar/ctx-memory#v0.4.14": {"name": "ctx-memory", "sha": "4" * 40, "plugins": {"ctx-memory": "cc3f83ce4a13"}},
    "anthropics/claude-plugins-official": {"name": "claude-plugins-official", "sha": "5" * 40, "plugins": {"superpowers": "7.0.2"}},
    "sjawhar/legion": {"name": "legion-plugins", "sha": "6" * 40, "plugins": {"claude-envoy": "1.0.0"}},
}

# Each registration as plugins/known_marketplaces.json holds it once its pin is current.
REGISTERED = {
    "claude-plugins-official": {"source": "github", "repo": "anthropics/claude-plugins-official"},
    "sjawhar": {"source": "github", "repo": "sjawhar/dotfiles"},
    "knives": {"source": "github", "repo": "sjawhar/knives", "ref": "v7.4.0"},
    "gws-accounts": {"source": "github", "repo": "sjawhar/gws-accounts", "ref": "v0.1.12"},
    "ctx-memory": {"source": "github", "repo": "sjawhar/ctx-memory", "ref": "v0.4.14"},
}

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def write_executable(path: Path, text: str) -> None:
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class FakeClaudeMachine(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    checkout: Path = Path()
    plugins_dir: Path = Path()
    state: Path = Path()
    log: Path = Path()
    base: str = ""
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.checkout = self.home / ".dotfiles"
        stubs = self.root / "bin"
        stubs.mkdir()
        write_executable(stubs / "claude", FAKE_CLAUDE)
        write_executable(stubs / "mise", "#!/bin/sh\nexit 0\n")
        self.state = self.root / "claude-state.json"
        self.log = self.root / "claude.log"
        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(self.home),
            "FAKE_CLAUDE_STATE": str(self.state),
            "FAKE_CLAUDE_LOG": str(self.log),
            "MISE_DATA_DIR": str(self.root / "mise"),
            "DOTFILES_TOOLS_TIMEOUT": "60",
            **GIT_ENV,
        }
        # ~/.dotfiles: this repository's marketplace and its one plugin, committed.
        (self.checkout / "scripts").mkdir(parents=True)
        _ = shutil.copy2(SCRIPT, self.checkout / "scripts" / SCRIPT.name)
        (self.checkout / ".claude-plugin").mkdir()
        _ = (self.checkout / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
            {"name": "sjawhar", "plugins": [{"name": "sjawhar", "source": "./plugins/sjawhar"}]}), encoding="utf-8")
        (self.checkout / "plugins" / "sjawhar" / "skills").mkdir(parents=True)
        _ = (self.checkout / "plugins" / "sjawhar" / "skills" / "SKILL.md").write_text("base\n", encoding="utf-8")
        _ = (self.checkout / "README.md").write_text("base\n", encoding="utf-8")
        _ = self.git("init", "-q", "-b", "main")
        self.base = self.commit("base")
        self.plugins_dir = self.checkout / ".claude" / "plugins"
        self.plugins_dir.mkdir(parents=True)
        self.declare(DECLARED)
        # Every catalog fetched just now, every plugin at its catalog: nothing to do.
        self.register({name: (source, FRESH) for name, source in REGISTERED.items()})
        self.install({
            "superpowers@claude-plugins-official": ("7.0.2", "5" * 40),
            "sjawhar@sjawhar": (self.base[:12], self.base),
            "knives@knives": ("7.4.0", "2" * 40),
            "gws-accounts@gws-accounts": ("b4f0ddc0f9af", "3" * 40),
            "ctx-memory@ctx-memory": ("cc3f83ce4a13", "4" * 40),
        })
        self.set_state()

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(self.checkout), *args], env=self.env, capture_output=True,
                                text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message: str) -> str:
        _ = self.git("add", "-A", "plugins", ".claude-plugin", "README.md")
        _ = self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def declare(self, marketplaces: Mapping[str, object]) -> None:
        text = json.dumps({"extraKnownMarketplaces": marketplaces}, indent=2)
        _ = (self.checkout / ".claude" / "settings.json").write_text(text, encoding="utf-8")

    def register(self, registrations: Mapping[str, tuple[Mapping[str, str], str | None]]) -> None:
        known: dict[str, object] = {}
        for name, (source, when) in registrations.items():
            record: dict[str, object] = {"source": dict(source), "installLocation": f"/x/{name}"}
            if when is not None:
                record["lastUpdated"] = now_text() if when == FRESH else when
            known[name] = record
        _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known), encoding="utf-8")

    def install(self, plugins: Mapping[str, tuple[str, str]]) -> None:
        records = {plugin: [{"scope": "user", "version": version, "gitCommitSha": sha}]
                   for plugin, (version, sha) in plugins.items()}
        text = json.dumps({"version": 2, "plugins": records})
        _ = (self.plugins_dir / "installed_plugins.json").write_text(text, encoding="utf-8")

    def set_state(self, fail: list[str] | None = None, catalogs: Mapping[str, object] | None = None) -> None:
        state = {"catalogs": dict(catalogs or CATALOGS), "fail": fail or []}
        _ = self.state.write_text(json.dumps(state), encoding="utf-8")

    def with_stale(self, *names: str) -> None:
        """Make NAMES last fetched on 2026-11-17, the others just now."""
        self.register({name: (source, LONG_AGO if name in names else FRESH) for name, source in REGISTERED.items()})

    def installed(self) -> dict[str, dict[str, str]]:
        text = (self.plugins_dir / "installed_plugins.json").read_text(encoding="utf-8")
        records = cast(dict[str, dict[str, list[dict[str, str]]]], json.loads(text))["plugins"]
        return {plugin: entries[0] for plugin, entries in records.items()}

    def known(self) -> dict[str, dict[str, object]]:
        text = (self.plugins_dir / "known_marketplaces.json").read_text(encoding="utf-8")
        return cast(dict[str, dict[str, object]], json.loads(text))

    def calls(self) -> list[str]:
        if not self.log.exists():
            return []
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [" ".join(cast(dict[str, list[str]], json.loads(line))["args"]) for line in lines]

    def update(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.checkout / "scripts" / SCRIPT.name)], env=self.env,
                              capture_output=True, text=True, timeout=120, check=False)


@final
class UpdatesToTheDeclaration(FakeClaudeMachine):
    def test_a_machine_with_nothing_to_do_starts_no_claude_process(self) -> None:
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertIn("0 of 5 marketplaces fetched; the others needed nothing", r.stdout)

    def test_a_moved_pin_is_registered_again_and_its_plugin_moves_to_the_tag(self) -> None:
        # The machine of 2026-12-20 07:50Z: knives registered from its default branch at 4.0.1.
        self.register({name: ({"source": "github", "repo": "sjawhar/knives"} if name == "knives" else source, FRESH)
                       for name, source in REGISTERED.items()})
        self.install({**{p: (r["version"], r["gitCommitSha"]) for p, r in self.installed().items()},
                      "knives@knives": ("4.0.1", "1" * 40)})
        settings = (self.checkout / ".claude" / "settings.json").read_bytes()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace add sjawhar/knives#v7.4.0", "plugin update knives@knives"])
        self.assertEqual(self.installed()["knives@knives"]["version"], "7.4.0")
        self.assertEqual(self.known()["knives"]["source"], DECLARED["knives"]["source"])
        self.assertIn("claude-plugins-update: knives@knives: 4.0.1 -> 7.4.0", r.stdout)
        # The add rewrote the tracked settings.json in another form; the run put its bytes back.
        self.assertIn("Claude Code wrote the same settings in its own form", r.stdout)
        self.assertEqual((self.checkout / ".claude" / "settings.json").read_bytes(), settings)

    def test_an_inline_npm_pin_replaces_a_github_registration(self) -> None:
        name = "legion-plugins"
        plugin = "claude-envoy@legion-plugins"
        source = {"source": "settings", "name": name, "plugins": [{
            "name": "claude-envoy", "source": {
                "source": "npm", "package": "@sjawhar/claude-envoy", "version": "14.0.0",
            },
        }]}
        unrelated = {"source": "settings", "name": "other", "plugins": [{
            "name": "unrelated", "source": {"source": "npm", "package": "unrelated", "version": "1.0.0"},
        }]}
        self.declare({name: {"source": source}, "other": {"source": unrelated}})
        self.register({name: ({"source": "github", "repo": "sjawhar/legion"}, FRESH)})
        self.install({plugin: ("13.0.0", "6" * 40)})
        self.set_state(catalogs={
            name: {"name": name, "sha": "7" * 40, "plugins": {"claude-envoy": "14.0.0"}},
            "other": {"name": "other", "sha": "8" * 40, "plugins": {"unrelated": "1.0.0"}},
        })
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.calls()[1], f"plugin update {plugin} --scope user")
        self.assertNotIn("other", self.known())
        self.assertNotIn("unrelated@other", self.installed())
        self.assertEqual(self.known()[name]["source"], source)
        self.assertEqual(self.installed()[plugin]["version"], "14.0.0")
        self.log.unlink()
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_a_stale_inline_npm_pin_needs_claude(self) -> None:
        name = "legion-plugins"
        self.declare({name: {"source": {"source": "settings", "name": name, "plugins": [{
            "name": "claude-envoy", "source": {
                "source": "npm", "package": "@sjawhar/claude-envoy", "version": "14.0.0",
            },
        }]}}})
        self.install({"claude-envoy@legion-plugins": ("13.0.0", "6" * 40)})
        self.env["PATH"] = os.defpath
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("claude-envoy@legion-plugins: 13.0.0 -> 14.0.0", r.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_change_of_what_settings_hold_during_the_run_is_left_and_reported(self) -> None:
        self.register({name: ({"source": "github", "repo": "sjawhar/knives"} if name == "knives" else source, FRESH)
                       for name, source in REGISTERED.items()})
        self.env["FAKE_CLAUDE_SETTINGS_EDIT"] = "1"
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("settings.json changed during the run; left as it is", r.stdout)
        held = cast(dict[str, object], json.loads((self.checkout / ".claude" / "settings.json").read_text(encoding="utf-8")))
        self.assertIs(held.get("editedDuringTheRun"), True)
        self.assertEqual(self.installed()["knives@knives"]["version"], "7.4.0")

    def test_a_stale_catalog_is_fetched_and_its_plugins_updated(self) -> None:
        self.with_stale("claude-plugins-official")
        self.install({**{p: (r["version"], r["gitCommitSha"]) for p, r in self.installed().items()},
                      "superpowers@claude-plugins-official": ("22f0b463e7a5", "7" * 40)})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update claude-plugins-official",
                                        "plugin update superpowers@claude-plugins-official"])
        self.assertEqual(self.installed()["superpowers@claude-plugins-official"]["version"], "7.0.2")
        self.assertIn(f"claude-plugins-official: it was last fetched at {LONG_AGO}", r.stdout)

    def test_a_record_with_no_fetch_time_is_stale(self) -> None:
        self.register({name: (source, None if name == "ctx-memory" else FRESH) for name, source in REGISTERED.items()})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update ctx-memory", "plugin update ctx-memory@ctx-memory"])

    def test_a_skill_change_at_head_updates_this_repositorys_marketplace(self) -> None:
        _ = (self.checkout / "plugins" / "sjawhar" / "skills" / "SKILL.md").write_text("changed\n", encoding="utf-8")
        head = self.commit("a skill change")
        self.set_state(catalogs={**CATALOGS, "sjawhar/dotfiles": {"name": "sjawhar", "sha": head,
                                                                   "plugins": {"sjawhar": head[:12]}}})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update sjawhar", "plugin update sjawhar@sjawhar"])
        self.assertEqual(self.installed()["sjawhar@sjawhar"]["gitCommitSha"], head)
        # The next run finds the plugin at HEAD and starts no process.
        self.log.unlink()
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_a_change_outside_the_plugin_needs_nothing(self) -> None:
        _ = (self.checkout / "README.md").write_text("changed\n", encoding="utf-8")
        _ = self.commit("a change elsewhere")
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_a_checkout_behind_the_installed_plugin_needs_nothing(self) -> None:
        # The plugin came from a main this checkout has not moved onto yet.
        _ = (self.checkout / "plugins" / "sjawhar" / "skills" / "SKILL.md").write_text("ahead\n", encoding="utf-8")
        ahead = self.commit("on main, not yet here")
        _ = self.git("reset", "-q", "--hard", self.base)
        self.install({**{p: (r["version"], r["gitCommitSha"]) for p, r in self.installed().items()},
                      "sjawhar@sjawhar": (ahead[:12], ahead)})
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_an_installed_commit_the_checkout_lacks_is_updated(self) -> None:
        self.install({**{p: (r["version"], r["gitCommitSha"]) for p, r in self.installed().items()},
                      "sjawhar@sjawhar": ("de0ec67a1d82", "9" * 40)})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update sjawhar", "plugin update sjawhar@sjawhar"])

    def test_every_call_reads_the_checkouts_claude_configuration(self) -> None:
        self.with_stale(*REGISTERED)
        self.env["CLAUDE_CONFIG_DIR"] = str(self.root / "another-profile")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self.log.read_text(encoding="utf-8").splitlines()
        configs = {cast(dict[str, str], json.loads(line))["config"] for line in lines}
        self.assertEqual(configs, {str(self.checkout / ".claude")})

    def test_a_marketplace_declared_but_not_registered_is_left_to_claude_code(self) -> None:
        self.with_stale(*REGISTERED)
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.calls()), 10, self.calls())
        self.assertFalse([c for c in self.calls() if "legion" in c], self.calls())

    def test_a_failed_fetch_skips_that_marketplaces_plugins_and_the_rest_still_update(self) -> None:
        self.with_stale("claude-plugins-official", "ctx-memory")
        self.set_state(fail=["plugin marketplace update claude-plugins-official"])
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("`claude plugin marketplace update claude-plugins-official` exited 1", r.stdout)
        self.assertIn("simulated failure", r.stdout)
        self.assertEqual(self.calls(), ["plugin marketplace update claude-plugins-official",
                                        "plugin marketplace update ctx-memory", "plugin update ctx-memory@ctx-memory"])
        # The failed catalog stays stale, so the next run fetches it again.
        self.assertEqual(self.known()["claude-plugins-official"]["lastUpdated"], LONG_AGO)

    def test_a_failed_plugin_update_fails_the_run_after_the_others(self) -> None:
        self.with_stale(*REGISTERED)
        self.set_state(fail=["plugin update knives@knives"])
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("`claude plugin update knives@knives` exited 1", r.stdout)
        self.assertIn("plugin update gws-accounts@gws-accounts", self.calls())

    def test_a_declared_source_that_is_not_github_is_reported_and_not_fetched(self) -> None:
        self.declare({**DECLARED, "knives": {"source": {"source": "git", "url": "https://example.com/knives.git"}}})
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("knives: only a github source of a repo and a ref is registered again", r.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_machine_without_claude_changes_nothing(self) -> None:
        self.with_stale(*REGISTERED)
        (self.root / "bin" / "claude").unlink()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no claude on PATH; Claude Code plugins not updated", r.stdout)
        self.assertEqual(self.calls(), [])


@final
class ClaudeLegacyMigration(FakeClaudeMachine):
    def prepare(self, *legacy: str, publish_shims: bool = True, producer_enabled: bool | None = None) -> None:
        team = {"source": "github", "repo": "theorem-labs/verification-skills"}
        producer = {"source": "github", "repo": "theorem-labs/agent-infra"}
        self.register({"theorem-skills": (team, LONG_AGO),
                       **({"agent-infra": (producer, FRESH)} if producer_enabled is not None else {})})
        self.declare({"theorem-skills": {"source": team}})
        settings = self.checkout / ".claude/settings.json"
        data = cast(dict[str, object], json.loads(settings.read_bytes()))
        _ = settings.write_text(json.dumps({
            **data, "enabledPlugins": {**{name+"@theorem-skills": True for name in legacy},
                                       "tasks@theorem-skills": True, "agent-infra@agent-infra": producer_enabled is True},
            "permissions": {"deny": ["Read(./private.txt)"]},
        }))
        rows: dict[str, list[dict[str, str]]] = {
            "tasks@theorem-skills": [{"scope": "user", "version": "1.0.0", "gitCommitSha": "a"*40}],
        }
        for name, skill in (("engineering", "example-one"), ("dev-infra", "example-two")):
            if name in legacy:
                rows[name+"@theorem-skills"] = [self.seed_cache(name, skill)]
        if producer_enabled is not None:
            rows["agent-infra@agent-infra"] = [self.seed_cache("agent-infra", "example-one", "example-two")]
        _ = (self.plugins_dir / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": rows}))
        self.set_state(catalogs={
            team["repo"]: {"name": "theorem-skills", "sha": "c"*40,
                           "plugins": {"engineering": "2.0.0", "dev-infra": "2.0.0", "tasks": "1.0.0"},
                           "packages": {"engineering": [] if publish_shims else ["example-one"],
                                        "dev-infra": [] if publish_shims else ["example-two"], "tasks": ["keep"]}},
        })

    def seed_cache(self, plugin: str, *skills: str) -> dict[str, str]:
        root = self.plugins_dir / "synthetic-cache" / plugin
        (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        _ = (root / ".claude-plugin/plugin.json").write_text(json.dumps({"name": plugin, "version": "1.0.0"}))
        for skill in skills:
            folder = root / "skills" / skill
            folder.mkdir(parents=True, exist_ok=True)
            _ = (folder / "SKILL.md").write_text("synthetic archived skill\n")
        return {"scope": "user", "version": "1.0.0", "gitCommitSha": "a"*40, "installPath": str(root)}

    def test_updates_legacy_in_user_scope_when_replacement_is_already_active(self) -> None:
        self.prepare("engineering", "dev-infra", producer_enabled=True)
        registry = self.plugins_dir / "installed_plugins.json"
        records = cast(dict[str, dict[str, list[dict[str, str]]]], json.loads(registry.read_bytes()))
        override = {"scope": "project", "version": "7.0.0", "projectPath": "/synthetic/project"}
        records["plugins"]["engineering@theorem-skills"].append(override)
        _ = registry.write_text(json.dumps(records))
        settings = self.checkout / ".claude/settings.json"
        before = settings.read_bytes()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.calls()
        self.assertFalse([call for call in calls if "agent-infra" in call], calls)
        verified = calls.index("plugin list --json")
        for name in ("engineering", "dev-infra"):
            self.assertLess(verified, calls.index(f"plugin update {name}@theorem-skills --scope user"))
            self.assertEqual(self.installed()[name+"@theorem-skills"]["version"], "2.0.0")
        self.assertEqual(self.installed()["agent-infra@agent-infra"], records["plugins"]["agent-infra@agent-infra"][0])
        updated = cast(dict[str, dict[str, list[dict[str, str]]]], json.loads(registry.read_bytes()))
        self.assertEqual(updated["plugins"]["engineering@theorem-skills"][1], override)
        self.assertEqual(settings.read_bytes(), before)

    def test_refuses_manifest_only_update_without_an_active_replacement(self) -> None:
        for case, producer in (("missing", None), ("disabled", False), ("inactive", True), ("missing skill", True)):
            with self.subTest(case=case):
                self.prepare("dev-infra", producer_enabled=producer)
                if case == "inactive":
                    state = cast(dict[str, object], json.loads(self.state.read_bytes()))
                    state["inactive"] = ["agent-infra@agent-infra"]
                    _ = self.state.write_text(json.dumps(state))
                if case == "missing skill":
                    (self.plugins_dir / "synthetic-cache/agent-infra/skills/example-two/SKILL.md").unlink()
                before = self.installed()["dev-infra@theorem-skills"]
                skill = Path(before["installPath"]) / "skills/example-two/SKILL.md"
                payload = skill.read_bytes()
                settings = self.checkout / ".claude/settings.json"
                prior_settings = settings.read_bytes()
                r = self.update()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("agent-infra@agent-infra", r.stdout)
                self.assertIn("legacy theorem-skills installs were not changed", r.stdout)
                self.assertEqual(self.installed()["dev-infra@theorem-skills"], before)
                self.assertEqual(skill.read_bytes(), payload)
                self.assertEqual(settings.read_bytes(), prior_settings)
                self.assertFalse([call for call in self.calls() if "agent-infra" in call or "dev-infra@" in call],
                                 self.calls())
                self.log.unlink()

    def test_refusal_survives_a_fresh_catalog_and_recovers_after_manual_enable(self) -> None:
        self.prepare("dev-infra", producer_enabled=False)
        first = self.update()
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        self.log.unlink()
        retry = self.update()
        self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
        self.assertEqual(self.calls(), [])
        settings = self.checkout / ".claude/settings.json"
        data = cast(dict[str, dict[str, object]], json.loads(settings.read_bytes()))
        data["enabledPlugins"]["agent-infra@agent-infra"] = True
        _ = settings.write_text(json.dumps(data))
        recovered = self.update()
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual(self.calls(), ["plugin list --json", "plugin update dev-infra@theorem-skills --scope user"])
        self.assertEqual(self.installed()["dev-infra@theorem-skills"]["version"], "2.0.0")

    def seed_revision_checkout(self) -> tuple[str, str]:
        self.prepare("dev-infra", producer_enabled=True)
        checkout = self.plugins_dir / "marketplaces/theorem-skills"
        catalog = checkout / ".claude-plugin"
        catalog.mkdir(parents=True)
        _ = (catalog / "marketplace.json").write_text(json.dumps({
            "name": "theorem-skills", "plugins": [{"name": "dev-infra", "source": "./plugins/dev-infra"}],
        }))
        plugin = checkout / "plugins/dev-infra"
        (plugin / ".claude-plugin").mkdir(parents=True)
        _ = (plugin / ".claude-plugin/plugin.json").write_text('{"name":"dev-infra"}')
        skill = plugin / "skills/example-two/SKILL.md"
        skill.parent.mkdir(parents=True)
        _ = skill.write_text("synthetic older skill\n")
        (checkout / "plugins/tasks").mkdir()
        _ = (checkout / "plugins/tasks/keep.txt").write_text("synthetic retained payload\n")
        _ = self.git("-C", str(checkout), "init", "-q")
        _ = self.git("-C", str(checkout), "add", ".")
        _ = self.git("-C", str(checkout), "commit", "-qm", "old catalog")
        old = self.git("-C", str(checkout), "rev-parse", "HEAD")
        _ = self.git("-C", str(checkout), "rm", str(skill))
        _ = self.git("-C", str(checkout), "commit", "-qm", "manifest-only catalog")
        new = self.git("-C", str(checkout), "rev-parse", "HEAD")
        _ = self.git("-C", str(checkout), "reset", "--hard", old)
        known = self.known()
        known["theorem-skills"].update(installLocation=str(checkout), lastUpdated=now_text())
        _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known))
        state = cast(dict[str, dict[str, dict[str, object]]], json.loads(self.state.read_bytes()))
        state["catalogs"]["theorem-labs/verification-skills"]["revision"] = new
        _ = self.state.write_text(json.dumps(state))
        return old, new

    def test_expected_revision_refreshes_recent_native_checkout_before_updating(self) -> None:
        _, new = self.seed_revision_checkout()
        self.env["DOTFILES_TEAM_CATALOG_REVISION"] = new
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.calls()
        self.assertLess(calls.index("plugin marketplace update theorem-skills"),
                        calls.index("plugin update dev-infra@theorem-skills --scope user"))
        self.assertEqual(self.installed()["dev-infra@theorem-skills"]["version"], "2.0.0")

    def test_wrong_fetched_revision_leaves_user_installs_unchanged(self) -> None:
        _, new = self.seed_revision_checkout()
        expected = "e"*40
        self.env["DOTFILES_TEAM_CATALOG_REVISION"] = expected
        before = self.installed()
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(expected, r.stdout)
        self.assertIn(new, r.stdout)
        self.assertEqual(self.calls(), ["plugin marketplace update theorem-skills"])
        self.assertEqual(self.installed(), before)

    def test_already_matching_revision_does_not_refresh_recent_catalog(self) -> None:
        old, _ = self.seed_revision_checkout()
        self.env["DOTFILES_TEAM_CATALOG_REVISION"] = old
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])

    def test_invalid_expected_revision_is_refused_before_any_native_call(self) -> None:
        self.prepare("dev-infra", producer_enabled=True)
        self.env["DOTFILES_TEAM_CATALOG_REVISION"] = "main"
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("DOTFILES_TEAM_CATALOG_REVISION", r.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_machine_with_a_legacy_install_reports_missing_claude(self) -> None:
        self.prepare("engineering")
        (self.root / "bin" / "claude").unlink()
        before = self.installed()
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no claude on PATH", r.stdout)
        self.assertEqual(self.installed(), before)

    def test_does_not_migrate_without_a_legacy_install_or_before_release(self) -> None:
        for legacy, publish in (((), True), (("engineering",), False)):
            with self.subTest(legacy=legacy, publish=publish):
                self.prepare(*legacy, publish_shims=publish)
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse([call for call in self.calls() if "agent-infra" in call], self.calls())
                self.log.unlink()


@final
class SyncToolsStepUpdatesClaudePlugins(FakeClaudeMachine):
    """`dotfiles-sync --tools <checkout>`, as dotfiles-publish runs it."""

    def sync_tools(self, checkout: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SYNC), "--tools", str(checkout)], env=self.env,
                              capture_output=True, text=True, timeout=300, check=False)

    def test_the_step_updates_the_plugins_of_dotfiles(self) -> None:
        self.with_stale("claude-plugins-official")
        r = self.sync_tools(self.checkout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools: `claude-plugins-update` passed", r.stdout)
        self.assertIn("plugin update superpowers@claude-plugins-official", self.calls())

    def test_a_failed_update_fails_the_step_and_the_installs_still_run(self) -> None:
        self.with_stale("claude-plugins-official")
        self.set_state(fail=["plugin marketplace update claude-plugins-official"])
        r = self.sync_tools(self.checkout)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("`claude-plugins-update` in", r.stderr)
        self.assertIn("tools: `mise install` passed", r.stdout)

    def test_another_checkout_updates_nothing(self) -> None:
        self.with_stale(*REGISTERED)
        other = self.root / "other"
        _ = shutil.copytree(self.checkout, other, symlinks=True)
        r = self.sync_tools(other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"tools: {other} is not ~/.dotfiles; Claude Code plugins not updated", r.stdout)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    _ = unittest.main()
