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
from $CLAUDE_CONFIG_DIR/settings.json, refuses an update or an add as Claude Code does, registers an
added catalog under the name the catalog gives itself and declares it in settings.json, removes a
registration, and logs each call; a ~/.dotfiles that is a git repository holding this repository's
marketplace and its scripts/overlay-env.sh. A test that needs a catalog's files writes them where the
fake registers its checkout (catalog_checkout); one that needs the private overlay writes its env.sh
(with_overlay).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, final, override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "claude-plugins-update"
SYNC = DOTFILES / "scripts" / "dotfiles-sync"
OVERLAY_ENV = DOTFILES / "scripts" / "overlay-env.sh"
# What the updater says of a marketplace the overlay owns, and what dotfiles_overlay_missing says.
OWNED = "left to the overlay's installer, which owns it"
MISSING = "comes from the private overlay at"
# What the updater says when it cannot read the overlay's value.
UNREAD = "could not be read"

FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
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
    location = config / "plugins" / "marketplaces" / name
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
    held = next((other for other, record in known.items() if record["source"] == source), None)
    if held is not None:
        print(f"Marketplace '{held}' already on disk")
        sys.exit(0)
    # A source no registration holds is registered under the name its catalog gives now, beside a
    # registration of its old name from another source.
    name = state["catalogs"][key(source)]["name"]
    if name in declared and declared[name] != source:
        refuse(f'Cannot add marketplace "{name}": its source doesn\'t match its extraKnownMarketplaces entry')
    fetch_catalog(name, source)
    # Claude Code declares the marketplace it adds in the user settings, and writes the whole file
    # in its own key order and indentation. FAKE_CLAUDE_SETTINGS_EDIT stands for a change of what
    # the file holds beside that: "true-to-1" writes each enabledPlugins `true` as `1`,
    # "another-source" also declares a marketplace from another source, anything else adds a key.
    rewritten = json.loads((config / "settings.json").read_text())
    rewritten.setdefault("extraKnownMarketplaces", {})[name] = {"source": source}
    edit = os.environ.get("FAKE_CLAUDE_SETTINGS_EDIT")
    if edit == "true-to-1":
        rewritten["enabledPlugins"] = {k: 1 if v is True else v for k, v in rewritten["enabledPlugins"].items()}
    elif edit == "another-source":
        rewritten["extraKnownMarketplaces"]["stray"] = {"source": {"source": "github", "repo": "someone/stray"}}
    elif edit:
        rewritten["editedDuringTheRun"] = True
    (config / "settings.json").write_text(json.dumps(rewritten, indent=4, sort_keys=True))
elif args[:3] == ["plugin", "marketplace", "update"]:
    name = args[3]
    if name not in known or (name in declared and declared[name] != known[name]["source"]):
        refuse(f"Marketplace '{name}' not found")
    fetch_catalog(name, known[name]["source"])
elif args[:3] == ["plugin", "marketplace", "remove"]:
    name = args[3]
    if name not in known:
        refuse(f"Marketplace '{name}' not found")
    del known[name]
    state.get("fetched", {}).pop(name, None)
    save()
    # Like its add, the fake writes the user settings again in its own key order and indentation.
    rewritten = json.loads((config / "settings.json").read_text())
    (config / "settings.json").write_text(json.dumps(rewritten, indent=4, sort_keys=True))
elif args[:2] in (["plugin", "install"], ["plugin", "update"]):
    plugin, _, market = args[2].rpartition("@")
    fetched = state.get("fetched", {}).get(market)
    if fetched is None:
        refuse(f'Plugin "{plugin}" not found')
    catalog = state["catalogs"][fetched]
    record = {"scope": "user", "version": catalog["plugins"][plugin], "gitCommitSha": catalog["sha"]}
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

REGISTERED = {
    "claude-plugins-official": {"source": "github", "repo": "anthropics/claude-plugins-official"},
    "sjawhar": {"source": "github", "repo": "sjawhar/dotfiles"},
    "knives": {"source": "github", "repo": "sjawhar/knives", "ref": "v7.4.0"},
    "gws-accounts": {"source": "github", "repo": "sjawhar/gws-accounts", "ref": "v0.1.12"},
    "ctx-memory": {"source": "github", "repo": "sjawhar/ctx-memory", "ref": "v0.4.14"},
}

# A catalog the overlay's installer registers, and two the user registered; settings.json declares
# none of them.
TEAM = {"source": "github", "repo": "example-org/team-skills"}
FOREIGN = {"source": "github", "repo": "someone/other-skills"}
GARDEN = {"source": "github", "repo": "gardener/catalog"}
# pinned-market's registration, and the tag settings.json pins it to; absent-market's registration.
PINNED_BEFORE = {"source": "github", "repo": "example-org/pinned"}
PINNED = {**PINNED_BEFORE, "ref": "v2"}
ABSENT = {"source": "github", "repo": "example-org/absent"}

# .claude/settings.json's enabledPlugins names claude-plugins-official, which Claude Code registers
# by itself and extraKnownMarketplaces does not declare.
ENABLED = {"superpowers@claude-plugins-official": True}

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


def write_package(path: Path, name: str, skills: list[str]) -> Path:
    """A plugin's files at PATH: .claude-plugin/plugin.json naming NAME, and skills/<skill>/SKILL.md
    for each of SKILLS."""
    (path / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    _ = (path / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for skill in skills:
        (path / "skills" / skill).mkdir(parents=True, exist_ok=True)
        _ = (path / "skills" / skill / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
    return path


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
        (self.checkout / "scripts").mkdir(parents=True)
        _ = shutil.copy2(SCRIPT, self.checkout / "scripts" / SCRIPT.name)
        _ = shutil.copy2(OVERLAY_ENV, self.checkout / "scripts" / OVERLAY_ENV.name)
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

    def declare(self, marketplaces: Mapping[str, object], enabled: Mapping[str, bool] | None = None) -> None:
        settings = {"extraKnownMarketplaces": marketplaces, "enabledPlugins": dict(ENABLED if enabled is None else enabled)}
        _ = (self.checkout / ".claude" / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")

    def register(self, registrations: Mapping[str, tuple[Mapping[str, str], str | None]]) -> None:
        known: dict[str, object] = {}
        for name, (source, when) in registrations.items():
            record: dict[str, object] = {"source": dict(source), "installLocation": str(self.catalog_checkout(name))}
            if when is not None:
                record["lastUpdated"] = now_text() if when == FRESH else when
            known[name] = record
        _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known), encoding="utf-8")

    def catalog_checkout(self, name: str) -> Path:
        """Where the fake, as Claude Code, keeps the checkout of the catalog it registers as NAME."""
        return self.plugins_dir / "marketplaces" / name

    def install(self, plugins: Mapping[str, tuple[str, str]], paths: Mapping[str, Path] | None = None) -> None:
        """Install PLUGINS, each at its (version, sha), with its copy at PATHS[plugin] when given."""
        records = {plugin: [{"scope": "user", "version": version, "gitCommitSha": sha,
                             **({"installPath": str(paths[plugin])} if paths and plugin in paths else {})}]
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

    def current(self) -> dict[str, tuple[str, str]]:
        """The installed plugins as install() takes them."""
        return {plugin: (record["version"], record["gitCommitSha"]) for plugin, record in self.installed().items()}

    def known(self) -> dict[str, dict[str, object]]:
        text = (self.plugins_dir / "known_marketplaces.json").read_text(encoding="utf-8")
        return cast(dict[str, dict[str, object]], json.loads(text))

    def with_overlay(self, *lines: str) -> None:
        """Give the checkout a private overlay whose env.sh holds LINES."""
        overlay = self.checkout / ".secrets" / "dotfiles"
        overlay.mkdir(parents=True, exist_ok=True)
        _ = (overlay / "env.sh").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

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
        self.log.unlink()
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_a_change_outside_the_plugin_needs_nothing(self) -> None:
        _ = (self.checkout / "README.md").write_text("changed\n", encoding="utf-8")
        _ = self.commit("a change elsewhere")
        r = self.update()
        self.assertEqual((r.returncode, self.calls()), (0, []), r.stdout + r.stderr)

    def test_a_checkout_behind_the_installed_plugin_needs_nothing(self) -> None:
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

    def test_a_catalog_revision_in_the_environment_changes_nothing(self) -> None:
        self.register({**{name: (source, FRESH) for name, source in REGISTERED.items()},
                       "team-skills": ({"source": "github", "repo": "example-org/team-skills"}, FRESH)})
        self.install({**{p: (r["version"], r["gitCommitSha"]) for p, r in self.installed().items()},
                      "engineering@team-skills": ("1.0.0", "a" * 40),
                      "dev-infra@team-skills": ("1.0.0", "a" * 40)})
        self.env["DOTFILES_TEAM_CATALOG_REVISION"] = "e" * 40
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertIn("0 of 6 marketplaces fetched; the others needed nothing", r.stdout)

    def test_a_stale_registration_settings_do_not_name_is_fetched(self) -> None:
        """A catalog the user or another installer registered is kept current as a declared one is."""
        self.register({**{name: (source, FRESH) for name, source in REGISTERED.items()},
                       "other-skills": (FOREIGN, LONG_AGO)})
        self.install({**self.current(), "helper@other-skills": ("0.1.0", "c" * 40)})
        self.set_state(catalogs={**CATALOGS, "someone/other-skills": {
            "name": "other-skills", "sha": "d" * 40, "plugins": {"helper": "0.2.0"}}})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update other-skills", "plugin update helper@other-skills"])
        self.assertEqual(self.installed()["helper@other-skills"]["version"], "0.2.0")
        self.assertIn("1 of 6 marketplaces fetched; the others needed nothing", r.stdout)

    def test_a_settings_rewrite_of_the_same_json_is_put_back_and_another_source_fails(self) -> None:
        """An add that writes settings.json again as the same JSON (`true` written as `1` compares
        equal) gets its bytes put back, and the run passes; one that also declares another source is
        left as it is, and the run fails."""
        for edit, code in (("true-to-1", 0), ("another-source", 1)):
            with self.subTest(edit):
                self.declare(DECLARED)
                settings = (self.checkout / ".claude" / "settings.json").read_bytes()
                self.register({name: ({"source": "github", "repo": "sjawhar/knives"} if name == "knives" else source, FRESH)
                               for name, source in REGISTERED.items()})
                self.env["FAKE_CLAUDE_SETTINGS_EDIT"] = edit
                r = self.update()
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                held = cast(dict[str, dict[str, object]],
                            json.loads((self.checkout / ".claude" / "settings.json").read_text(encoding="utf-8")))
                if edit == "true-to-1":
                    self.assertIn("Claude Code wrote the same settings in its own form", r.stdout)
                    self.assertEqual((self.checkout / ".claude" / "settings.json").read_bytes(), settings)
                else:
                    self.assertIn("settings.json changed during the run; left as it is", r.stdout)
                    self.assertIn("stray", held["extraKnownMarketplaces"])

    def prepare_manifest_only_release(self, market: str, source: Mapping[str, str], plugin: str,
                                      versions: tuple[str, str]) -> None:
        """Beside the usual registrations, register MARKET from SOURCE, fetched long ago and declared
        nowhere; install PLUGIN@MARKET at VERSIONS[0] with a copy that holds a skill; and make the
        catalog's checkout give PLUGIN at VERSIONS[1] as only .claude-plugin/plugin.json. No overlay."""
        checkout = self.catalog_checkout(market)
        shutil.rmtree(checkout, ignore_errors=True)
        shutil.rmtree(self.root / "copies", ignore_errors=True)
        shutil.rmtree(self.checkout / ".secrets", ignore_errors=True)
        _ = write_package(checkout / "plugins" / plugin, plugin, [])
        (checkout / ".claude-plugin").mkdir()
        _ = (checkout / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
            {"name": market, "plugins": [{"name": plugin, "source": f"./plugins/{plugin}"}]}), encoding="utf-8")
        copy = write_package(self.root / "copies" / plugin, plugin, ["review"])
        plugins = {p: v for p, v in self.current().items() if p.rpartition("@")[2] in REGISTERED}
        self.declare(DECLARED)
        self.register({**{name: (s, FRESH) for name, s in REGISTERED.items()}, market: (source, LONG_AGO)})
        self.install({**plugins, f"{plugin}@{market}": (versions[0], "a" * 40)}, {f"{plugin}@{market}": copy})
        self.set_state(catalogs={**CATALOGS, source["repo"]: {
            "name": market, "sha": "b" * 40, "plugins": {plugin: versions[1]}}})
        self.log.unlink(missing_ok=True)

    def test_an_undeclared_catalogs_manifest_only_release_updates_as_on_main(self) -> None:
        """The review's case: garden-tools, registered from gardener/catalog and declared nowhere, now
        gives planting 0.5.0 as only .claude-plugin/plugin.json, and planting 0.4.0 is installed with a
        skill. With no overlay, and with an overlay that owns another marketplace, the run fetches the
        catalog and updates planting with no scope, as main does."""
        for case, lines in {"no overlay": (), "an overlay that owns another": ("CLAUDE_OVERLAY_MARKETPLACES=team-skills",)}.items():
            with self.subTest(case):
                self.prepare_manifest_only_release("garden-tools", GARDEN, "planting", ("0.4.0", "0.5.0"))
                if lines:
                    self.with_overlay(*lines)
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.calls(), ["plugin marketplace update garden-tools", "plugin update planting@garden-tools"])
                self.assertEqual(self.installed()["planting@garden-tools"]["version"], "0.5.0")
                self.assertIn("planting@garden-tools: 0.4.0 -> 0.5.0", r.stdout)

    def test_a_marketplace_the_overlay_owns_is_left_to_its_installer(self) -> None:
        """The overlay's env.sh names team-skills and team-mirror. team-skills is stale with a plugin
        installed, and team-mirror's pin moved, so main would fetch, add and update both; the run makes
        no call for either, and says so in one line each. claude-plugins-official, stale too, is
        fetched and its plugin updated as before."""
        mirror = {"source": "github", "repo": "example-org/team-mirror"}
        self.declare({**DECLARED, "team-mirror": {"source": {**mirror, "ref": "v2"}}})
        self.register({**{name: (source, LONG_AGO if name == "claude-plugins-official" else FRESH)
                          for name, source in REGISTERED.items()},
                       "team-skills": (TEAM, LONG_AGO), "team-mirror": (mirror, FRESH)})
        self.install({**self.current(), "engineering@team-skills": ("0.1.0", "a" * 40),
                      "verification@team-mirror": ("0.0.8", "f" * 40)})
        self.set_state(catalogs={
            **CATALOGS,
            TEAM["repo"]: {"name": "team-skills", "sha": "b" * 40, "plugins": {"engineering": "9.9.9"}},
            "example-org/team-mirror#v2": {"name": "team-mirror", "sha": "e" * 40, "plugins": {"verification": "0.2.0"}},
        })
        self.with_overlay('CLAUDE_OVERLAY_MARKETPLACES="team-skills team-mirror"')
        settings = (self.checkout / ".claude" / "settings.json").read_bytes()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update claude-plugins-official",
                                        "plugin update superpowers@claude-plugins-official"])
        self.assertEqual((self.installed()["engineering@team-skills"]["version"],
                          self.installed()["verification@team-mirror"]["version"]), ("0.1.0", "0.0.8"))
        self.assertEqual((self.known()["team-skills"]["source"], self.known()["team-mirror"]["source"]), (TEAM, mirror))
        for name in ("team-skills", "team-mirror"):
            said = [line for line in r.stdout.splitlines() if name in line]
            self.assertEqual(len(said), 1, r.stdout)
            self.assertIn(OWNED, said[0])
        self.assertNotIn(MISSING, r.stderr)
        self.assertIn("1 of 5 marketplaces fetched; the others needed nothing", r.stdout)
        self.assertEqual((self.checkout / ".claude" / "settings.json").read_bytes(), settings)

    def test_without_the_overlays_value_the_run_owns_every_marketplace(self) -> None:
        """With no overlay, or an env.sh without CLAUDE_OVERLAY_MARKETPLACES, team-skills is the run's,
        as on main: its catalog is fetched and engineering is updated to its manifest-only release with
        no scope. dotfiles_overlay_missing says in one line that the value is missing."""
        for case, lines in {"no overlay": (), "an env.sh without the name": ("OTHER_VALUE=example.com",)}.items():
            with self.subTest(case):
                self.prepare_manifest_only_release("team-skills", TEAM, "engineering", ("0.1.0", "9.9.9"))
                if lines:
                    self.with_overlay(*lines)
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.calls(), ["plugin marketplace update team-skills", "plugin update engineering@team-skills"])
                self.assertEqual(self.installed()["engineering@team-skills"]["version"], "9.9.9")
                said = [line for line in r.stderr.splitlines() if MISSING in line]
                self.assertEqual(len(said), 1, r.stderr)
                self.assertIn("CLAUDE_OVERLAY_MARKETPLACES", said[0])
                self.assertNotIn(OWNED, r.stdout)

    def test_the_callers_value_wins_over_the_overlays(self) -> None:
        """env.sh names team-skills and the caller names garden-tools: garden-tools is left to the
        overlay's installer, and team-skills, stale, is fetched and its plugin updated."""
        self.register({**{name: (source, FRESH) for name, source in REGISTERED.items()},
                       "team-skills": (TEAM, LONG_AGO), "garden-tools": (GARDEN, LONG_AGO)})
        self.install({**self.current(), "helper@team-skills": ("0.1.0", "c" * 40),
                      "planting@garden-tools": ("0.4.0", "d" * 40)})
        self.set_state(catalogs={
            **CATALOGS,
            TEAM["repo"]: {"name": "team-skills", "sha": "b" * 40, "plugins": {"helper": "0.2.0"}},
            GARDEN["repo"]: {"name": "garden-tools", "sha": "e" * 40, "plugins": {"planting": "0.5.0"}},
        })
        self.with_overlay("CLAUDE_OVERLAY_MARKETPLACES=team-skills")
        self.env["CLAUDE_OVERLAY_MARKETPLACES"] = "garden-tools"
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update team-skills", "plugin update helper@team-skills"])
        self.assertEqual((self.installed()["helper@team-skills"]["version"],
                          self.installed()["planting@garden-tools"]["version"]), ("0.2.0", "0.4.0"))
        said = [line for line in r.stdout.splitlines() if OWNED in line]
        self.assertEqual(len(said), 1, r.stdout)
        self.assertIn("garden-tools", said[0])
        self.assertNotIn(MISSING, r.stderr)

    def prepare_moved_pin(self, catalog: str, owned_from: Mapping[str, str] | None = None) -> bytes:
        """pinned-market, registered from example-org/pinned, is declared at the tag v2, whose catalog
        calls itself CATALOG; formatter@pinned-market 1.0.0 is installed. The overlay's env.sh owns
        absent-market, registered from OWNED_FROM, or by nobody. Returns settings.json's bytes."""
        self.declare({**DECLARED, "pinned-market": {"source": PINNED}})
        self.register({**{name: (source, FRESH) for name, source in REGISTERED.items()},
                       "pinned-market": (PINNED_BEFORE, FRESH),
                       **({"absent-market": (owned_from, FRESH)} if owned_from is not None else {})})
        self.install({**{p: v for p, v in self.current().items() if p.rpartition("@")[2] in REGISTERED},
                      "formatter@pinned-market": ("1.0.0", "a" * 40)})
        self.set_state(catalogs={**CATALOGS, "example-org/pinned#v2": {
            "name": catalog, "sha": "b" * 40, "plugins": {"formatter": "2.0.0"}}})
        self.with_overlay("CLAUDE_OVERLAY_MARKETPLACES=absent-market")
        self.log.unlink(missing_ok=True)
        return (self.checkout / ".claude" / "settings.json").read_bytes()

    def test_an_add_whose_catalog_names_an_unregistered_owned_marketplace_is_taken_back(self) -> None:
        """pinned-market's pin moved to example-org/pinned#v2, whose catalog calls itself
        absent-market: a name the overlay owns and nobody registered. The add registers absent-market
        and declares it in settings.json, so the run removes that registration, puts settings.json
        back, updates no plugin of pinned-market, and fails in one line that names both and the
        source. When the catalog calls itself pinned-market, the same overlay changes nothing."""
        for catalog in ("absent-market", "pinned-market"):
            with self.subTest(catalog=catalog):
                settings = self.prepare_moved_pin(catalog)
                r = self.update()
                said = [line for line in r.stdout.splitlines() if "pinned-market" in line and "absent-market" in line]
                self.assertEqual((self.checkout / ".claude" / "settings.json").read_bytes(), settings)
                self.assertNotIn("absent-market", self.known())
                if catalog == "pinned-market":
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(self.calls(), ["plugin marketplace add example-org/pinned#v2",
                                                    "plugin update formatter@pinned-market"])
                    self.assertEqual(self.installed()["formatter@pinned-market"]["version"], "2.0.0")
                    self.assertEqual(said, [])
                    continue
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(self.calls(), ["plugin marketplace add example-org/pinned#v2",
                                                "plugin marketplace remove absent-market"])
                self.assertEqual(self.known()["pinned-market"]["source"], PINNED_BEFORE)
                self.assertEqual(self.installed()["formatter@pinned-market"]["version"], "1.0.0")
                self.assertEqual(len(said), 1, r.stdout)
                self.assertIn("example-org/pinned#v2", said[0])
                self.assertIn("1 failed", r.stdout)

    def test_an_add_whose_catalog_names_a_registered_owned_marketplace_leaves_it_and_fails(self) -> None:
        """As above, but the overlay's installer had registered absent-market before the run: the run
        removes nothing, puts settings.json back, updates no plugin of pinned-market, and fails in one
        line."""
        settings = self.prepare_moved_pin("absent-market", ABSENT)
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace add example-org/pinned#v2"])
        self.assertIn("absent-market", self.known())
        self.assertEqual((self.checkout / ".claude" / "settings.json").read_bytes(), settings)
        self.assertEqual(self.installed()["formatter@pinned-market"]["version"], "1.0.0")
        said = [line for line in r.stdout.splitlines() if "pinned-market" in line and "absent-market" in line]
        self.assertEqual(len(said), 1, r.stdout)
        self.assertIn("example-org/pinned#v2", said[0])
        self.assertIn("1 failed", r.stdout)

    def prepare_owned_by_a_broken_overlay(self) -> Path:
        """team-skills is stale with helper 0.1.0 installed, and the overlay's env.sh names it.
        Returns the checkout's copy of scripts/overlay-env.sh."""
        self.register({**{name: (source, FRESH) for name, source in REGISTERED.items()}, "team-skills": (TEAM, LONG_AGO)})
        self.install({**self.current(), "helper@team-skills": ("0.1.0", "c" * 40)})
        self.set_state(catalogs={**CATALOGS, TEAM["repo"]: {
            "name": "team-skills", "sha": "b" * 40, "plugins": {"helper": "0.2.0"}}})
        self.with_overlay("CLAUDE_OVERLAY_MARKETPLACES=team-skills")
        self.log.unlink(missing_ok=True)
        helper = self.checkout / "scripts" / OVERLAY_ENV.name
        _ = shutil.copy2(OVERLAY_ENV, helper)
        return helper

    def assert_the_run_owns_every_marketplace(self, r: subprocess.CompletedProcess[str], reason: str) -> None:
        """As without the value, the run fetched team-skills and updated helper, and its only stderr is
        one line of its own, not dotfiles_overlay_missing's, that says the value could not be read and
        REASON."""
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), ["plugin marketplace update team-skills", "plugin update helper@team-skills"])
        self.assertEqual(self.installed()["helper@team-skills"]["version"], "0.2.0")
        self.assertNotIn(OWNED, r.stdout)
        said = r.stderr.splitlines()
        self.assertEqual(len(said), 1, r.stderr)
        self.assertNotIn(MISSING, said[0])
        self.assertIn(f"CLAUDE_OVERLAY_MARKETPLACES {UNREAD}", said[0])
        self.assertIn(reason, said[0])

    def test_without_sh_the_run_owns_every_marketplace_and_says_why(self) -> None:
        _ = self.prepare_owned_by_a_broken_overlay()
        tools = self.root / "tools"
        tools.mkdir()
        for tool in ("python3", "git"):
            (tools / tool).symlink_to(cast(str, shutil.which(tool, path="/usr/bin:/bin")))
        self.env["PATH"] = f"{self.root / 'bin'}:{tools}"
        self.assertIsNone(shutil.which("sh", path=self.env["PATH"]))
        r = self.update()
        self.assert_the_run_owns_every_marketplace(r, "sh could not start")

    def test_a_helper_that_exits_with_another_status_leaves_the_run_every_marketplace(self) -> None:
        """overlay-env.sh exits 7 while it is sourced, or dotfiles_overlay_value prints team-skills and
        returns 7: neither is a value nor a missing one."""
        for case, tail in {"exit while sourced": "exit 7\n",
                           "print and return 7": "dotfiles_overlay_value() { printf '%s\\n' team-skills; return 7; }\n"}.items():
            with self.subTest(case):
                helper = self.prepare_owned_by_a_broken_overlay()
                _ = helper.write_text(OVERLAY_ENV.read_text(encoding="utf-8") + tail, encoding="utf-8")
                r = self.update()
                self.assert_the_run_owns_every_marketplace(r, "dotfiles_overlay_value exited 7")

    def test_a_helper_that_hangs_gets_one_deadline_for_the_whole_read(self) -> None:
        """overlay-env.sh hangs while it is sourced, so dotfiles_overlay_value and then
        dotfiles_overlay_missing would each hang: the whole read stops at one 30 s deadline, not two,
        and the run owns every marketplace."""
        helper = self.prepare_owned_by_a_broken_overlay()
        _ = helper.write_text(OVERLAY_ENV.read_text(encoding="utf-8") + "exec sleep 120\n", encoding="utf-8")
        started = time.monotonic()
        r = self.update()
        took = time.monotonic() - started
        self.assertLess(took, 55, f"the run took {took:.1f} s; two 30 s deadlines take 60 s or more")
        self.assert_the_run_owns_every_marketplace(r, "still ran when the read's 30 s were up")

    def test_a_value_that_is_not_utf8_leaves_the_run_every_marketplace(self) -> None:
        _ = self.prepare_owned_by_a_broken_overlay()
        _ = (self.checkout / ".secrets" / "dotfiles" / "env.sh").write_bytes(
            b"CLAUDE_OVERLAY_MARKETPLACES=team-skills\xff\n")
        r = self.update()
        self.assert_the_run_owns_every_marketplace(r, "dotfiles_overlay_value printed bytes that are not UTF-8")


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
