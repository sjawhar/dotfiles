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
from $CLAUDE_CONFIG_DIR/settings.json, refuses an update, an add or an install as Claude Code does,
and logs each call; a ~/.dotfiles that is a git repository holding this repository's marketplace. The
fake's `plugin marketplace add <repo> --sparse <path>...`, `plugin marketplace remove` and `plugin
install` change the records and the user settings as native Claude Code 2.1.353 did on 2026-12-28;
the sparse add makes a real partial, sparse clone of a local repository shaped like
theorem-labs/agent-infra.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, cast, final, override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "claude-plugins-update"
SYNC = DOTFILES / "scripts" / "dotfiles-sync"


FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, shutil, signal, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

config = Path(os.environ["CLAUDE_CONFIG_DIR"])
known_path = config / "plugins" / "known_marketplaces.json"
installed_path = config / "plugins" / "installed_plugins.json"
state_path = Path(os.environ["FAKE_CLAUDE_STATE"])
state = json.loads(state_path.read_text())
# A fresh configuration has no plugins/ records until Claude Code writes them.
known = json.loads(known_path.read_text()) if known_path.exists() else {}
installed = json.loads(installed_path.read_text()) if installed_path.exists() else {"version": 2, "plugins": {}}
args = sys.argv[1:]
command = " ".join(args)
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
    log.write(json.dumps({"args": args, "config": str(config)}) + "\n")
settings = json.loads((config / "settings.json").read_text())
declared = {name: entry["source"] for name, entry in settings.get("extraKnownMarketplaces", {}).items()}
now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def save():
    known_path.parent.mkdir(parents=True, exist_ok=True)
    known_path.write_text(json.dumps(known))
    installed_path.write_text(json.dumps(installed))
    state_path.write_text(json.dumps(state))


def rewrite_settings(edit):
    # Claude Code writes the user settings whole, in its own key order and indentation.
    rewritten = json.loads((config / "settings.json").read_text())
    edit(rewritten)
    (config / "settings.json").write_text(json.dumps(rewritten, indent=4, sort_keys=True))


def key(source):
    if source["source"] == "settings":
        return source["name"]
    if source["source"] == "git":
        return source["url"]
    return source["repo"] + ("#" + source["ref"] if source.get("ref") else "")


def refuse(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def named(prefixes):
    # A prefix of whole words names every command that starts with it.
    return any(command == prefix or command.startswith(prefix + " ") for prefix in prefixes)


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
        (location / ".claude-plugin/marketplace.json").write_text(json.dumps({
            "name": catalog["name"], "plugins": entries,
        }))
    elif "clone" in catalog:
        # A real clone of a local repository; a source with sparsePaths gets a partial clone in cone
        # mode, which checks out those paths and the files at the repository root, as Claude Code
        # clones a catalog added with --sparse.
        shutil.rmtree(location, ignore_errors=True)
        location.parent.mkdir(parents=True, exist_ok=True)
        paths = source.get("sparsePaths", [])
        subprocess.run(["git", "clone", "-q", *(["--filter=blob:none", "--sparse"] if paths else []),
                        catalog["clone"], str(location)], check=True, capture_output=True)
        if paths:
            subprocess.run(["git", "-C", str(location), "sparse-checkout", "set", *paths],
                           check=True, capture_output=True)
    known[name] = {"source": source, "installLocation": str(location), "lastUpdated": now}
    state.setdefault("fetched", {})[name] = key(source)
    save()


if named(state.get("fail", [])):
    refuse("simulated failure: " + command)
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
    sparse = args[5:] if args[4:5] == ["--sparse"] else []
    source = {"source": "github", "repo": repo, **({"ref": ref} if ref else {}),
              **({"sparsePaths": sparse} if sparse else {})}
    name = state["catalogs"][key(source)]["name"]
    if name in declared and declared[name] != source:
        refuse(f'Cannot add marketplace "{name}": its source doesn\'t match its extraKnownMarketplaces entry')
    if name in known and known[name]["source"] == source:
        print(f"Marketplace '{name}' already on disk")
        sys.exit(0)
    # A registration of another source is replaced in place (the same installLocation) and the
    # install records stay as they are, as native Claude Code 2.1.358 did (P1, 2026-12-28).
    fetch_catalog(name, source)

    # Claude Code writes the marketplace it adds into the user settings, the whole file in its own
    # key order and indentation; FAKE_CLAUDE_SETTINGS_EDIT stands for a change of what it holds.
    def declare(rewritten):
        marketplaces = rewritten.setdefault("extraKnownMarketplaces", {})
        marketplaces[name] = {**marketplaces.get(name, {}), "source": source}
        if os.environ.get("FAKE_CLAUDE_SETTINGS_EDIT"):
            rewritten["editedDuringTheRun"] = True
    rewrite_settings(declare)
    hang = state.get("hang")
    if hang and named([hang["command"]]):
        # A slow add, after it wrote the settings: say so, then wait until a signal ends the process.
        Path(hang["ready"]).touch()
        signal.pause()
elif args[:3] == ["plugin", "marketplace", "remove"]:
    # Claude Code drops the registration and its clone, uninstalls the marketplace's plugins, and takes
    # their enabledPlugins entries and the marketplace's declaration out of the user settings.
    name = args[3]
    if name not in known:
        refuse(f"Marketplace '{name}' not found")
    location = Path(known.pop(name).get("installLocation") or config / "plugins" / "marketplaces" / name)
    if location.is_relative_to(config):
        shutil.rmtree(location, ignore_errors=True)
    state.get("fetched", {}).pop(name, None)
    for plugin in [plugin for plugin in installed["plugins"] if plugin.rpartition("@")[2] == name]:
        del installed["plugins"][plugin]
    save()

    def forget(rewritten):
        enabled = rewritten.get("enabledPlugins", {})
        for plugin in [plugin for plugin in enabled if plugin.rpartition("@")[2] == name]:
            del enabled[plugin]
        marketplaces = rewritten.get("extraKnownMarketplaces", {})
        marketplaces.pop(name, None)
        if not marketplaces:
            rewritten.pop("extraKnownMarketplaces", None)
    rewrite_settings(forget)
elif args[:3] == ["plugin", "marketplace", "update"]:
    name = args[3]
    if name not in known or (name in declared and declared[name] != known[name]["source"]):
        refuse(f"Marketplace '{name}' not found")
    fetch_catalog(name, known[name]["source"])
elif args[:2] == ["plugin", "list"] and args[2:] == ["--json"]:
    if state.get("garbled_listing"):
        print("{ invalid JSON")
        sys.exit(0)
    print(json.dumps([{"id": plugin, **record, "enabled": settings.get("enabledPlugins", {}).get(plugin, False)
                       and plugin not in state.get("inactive", [])}
                      for plugin, entries in installed["plugins"].items() for record in entries]))
elif args[:2] == ["plugin", "uninstall"] and args[3:] == ["--scope", "user"]:
    ident = args[2]
    entries = installed["plugins"].get(ident, [])
    remaining = [record for record in entries if record["scope"] != "user"]
    if entries == remaining:
        refuse(f'Plugin "{ident}" is not installed at user scope')
    if not state.get("uninstall_noop"):
        if remaining:
            installed["plugins"][ident] = remaining
        else:
            del installed["plugins"][ident]
    settings["enabledPlugins"].pop(ident, None)
    updated = json.dumps(settings, indent=4)
    if state.get("uninstall_extra_bytes"):
        updated = updated.replace('        "tasks@theorem-skills"', '      "tasks@theorem-skills"')
    (config / "settings.json").write_text(updated)
    save()
elif args[:2] in (["plugin", "install"], ["plugin", "update"]):
    plugin, _, market = args[2].rpartition("@")
    if args[1] == "install" and market in declared and market in known and declared[market] != known[market]["source"]:
        # Native Claude Code 2.1.353 refuses an install while the declaration names another source.
        refuse(f'Plugin "{plugin}" not found in marketplace "{market}"')
    fetched = state.get("fetched", {}).get(market)
    catalog = state["catalogs"].get(fetched)
    if catalog is None or plugin not in catalog["plugins"]:
        refuse(f'Plugin "{plugin}" not found')
    record = {"scope": "user", "version": catalog["plugins"][plugin], "gitCommitSha": catalog["sha"]}
    if "packages" in catalog or "clone" in catalog:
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
    if args[1] == "install":
        # Claude Code enables the plugin it installs in the user settings.
        rewrite_settings(lambda rewritten: rewritten.setdefault("enabledPlugins", {}).update({args[2]: True}))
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

# A repository shaped like theorem-labs/agent-infra: root files, its catalog, the agent-infra plugin
# with one skill, a sibling plugin and a top-level directory of no plugin. The names are the test's own.
AGENT_INFRA = "theorem-labs/agent-infra"
AGENT_INFRA_ID = "agent-infra@agent-infra"
FIXTURE_SKILL = "skills/fixture-skill/SKILL.md"
FIXTURE_SKILL_TEXT = "the fixture skill at the head of the catalog\n"
AGENT_INFRA_FILES = {
    "README.md": "a root file\n",
    "package.json": "{}\n",
    ".claude-plugin/marketplace.json": json.dumps({"name": "agent-infra", "plugins": [
        {"name": "agent-infra", "source": "./plugins/agent-infra"},
        {"name": "other", "source": "./plugins/other"},
    ]}),
    "plugins/agent-infra/.claude-plugin/plugin.json": json.dumps({"name": "agent-infra", "version": "1.0.0"}),
    f"plugins/agent-infra/{FIXTURE_SKILL}": FIXTURE_SKILL_TEXT,
    "plugins/other/.claude-plugin/plugin.json": json.dumps({"name": "other", "version": "1.0.0"}),
    "plugins/other/skills/other-skill/SKILL.md": "a skill of the sibling plugin\n",
    "envoy/README.md": "a top-level directory that is no plugin\n",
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


class ClaudeRunner(Protocol):
    failures: list[str]


class Updater(Protocol):
    """The parts of scripts/claude-plugins-update a test calls directly."""

    Claude: Callable[[Path, Path], ClaudeRunner]

    def migrate_agent_infra(self, claude: ClaudeRunner, config: Path, *, moved: bool, install: bool) -> bool: ...


def load_updater() -> Updater:
    loader = importlib.machinery.SourceFileLoader("claude_plugins_update", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return cast(Updater, cast(object, module))


def end_process_group(process: subprocess.Popen[str]) -> None:
    """Kill what is left of PROCESS's group (a fake `claude` it left waiting), and reap PROCESS."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    _ = process.wait()
    if process.stdout is not None:
        process.stdout.close()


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
            "TMPDIR": tempfile.gettempdir(),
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

    def register(self, registrations: Mapping[str, tuple[Mapping[str, object], str | None]]) -> None:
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
    def prepare(self, *legacy: str, publish_shims: bool = True, producer_enabled: bool | None = None,
                market: str = "theorem-skills", team: Mapping[str, str] | None = None,
                catalog_name: str = "theorem-skills") -> None:
        team = team or {"source": "github", "repo": "theorem-labs/verification-skills"}
        # agent-infra ready to replace the legacy installs: on its sparse catalog, where the updater
        # leaves it; one registered from the whole repository would be moved first.
        producer = {"source": "github", "repo": "theorem-labs/agent-infra",
                    "sparsePaths": [".claude-plugin", "plugins/agent-infra"]}
        self.register({market: (team, LONG_AGO),
                       **({"agent-infra": (producer, FRESH)} if producer_enabled is not None else {})})
        self.declare({market: {"source": team}})
        settings = self.checkout / ".claude/settings.json"
        data = cast(dict[str, object], json.loads(settings.read_bytes()))
        _ = settings.write_text(json.dumps({
            **data, "enabledPlugins": {**{f"{name}@{market}": True for name in legacy},
                                       f"tasks@{market}": True, "agent-infra@agent-infra": producer_enabled is True},
            "permissions": {"deny": ["Read(./private.txt)"]},
        }))
        rows: dict[str, list[dict[str, str]]] = {
            f"tasks@{market}": [{"scope": "user", "version": "1.0.0", "gitCommitSha": "a"*40}],
        }
        for name, skill in (("engineering", "example-one"), ("dev-infra", "example-two")):
            if name in legacy:
                rows[f"{name}@{market}"] = [self.seed_cache(name, skill)]
        if producer_enabled is not None:
            rows["agent-infra@agent-infra"] = [self.seed_cache("agent-infra", "example-one", "example-two")]
        _ = (self.plugins_dir / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": rows}))
        self.set_state(catalogs={
            team.get("repo") or team["url"]: {"name": catalog_name, "sha": "c"*40,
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

    def check_missing_legacy_removal(self, *, stable_format: bool) -> None:
        self.prepare("engineering", "dev-infra", producer_enabled=True)
        state = json.loads(self.state.read_bytes())
        catalog = state["catalogs"]["theorem-labs/verification-skills"]
        for name in ("engineering", "dev-infra"):
            del catalog["packages"][name]
            del catalog["plugins"][name]
        _ = self.state.write_text(json.dumps(state))
        path = self.plugins_dir / "installed_plugins.json"
        registry = json.loads(path.read_bytes())
        override = {"scope": "project", "version": "7.0.0", "projectPath": "/synthetic/project"}
        registry["plugins"]["engineering@theorem-skills"].append(override)
        _ = path.write_text(json.dumps(registry))
        settings = self.checkout / ".claude/settings.json"
        if stable_format:
            _ = settings.write_text(json.dumps(json.loads(settings.read_bytes()), indent=4))
        original_settings = settings.read_bytes()

        run = self.update()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls = self.calls()
        for name in ("engineering", "dev-infra"):
            self.assertLess(calls.index("plugin list --json"),
                            calls.index(f"plugin uninstall {name}@theorem-skills --scope user"))
        rows = json.loads(path.read_bytes())["plugins"]
        self.assertEqual(rows["engineering@theorem-skills"], [override])
        self.assertNotIn("dev-infra@theorem-skills", rows)
        self.assertIn("agent-infra@agent-infra", rows)
        expected = original_settings
        if stable_format:
            expected = expected.replace(b'        "engineering@theorem-skills": true,\n', b"")
            expected = expected.replace(b'        "dev-infra@theorem-skills": true,\n', b"")
            self.assertNotEqual(expected, original_settings)
        self.assertEqual(settings.read_bytes(), expected)

    def test_uninstalls_missing_legacy_ids_and_keeps_only_the_settings_deletions(self) -> None:
        self.check_missing_legacy_removal(stable_format=True)

    def test_uninstalls_missing_legacy_ids_and_restores_reformatted_settings(self) -> None:
        self.check_missing_legacy_removal(stable_format=False)

    def drop_from_catalog(self, source: str, *names: str) -> None:
        state = cast(dict[str, object], json.loads(self.state.read_bytes()))
        catalogs = cast(dict[str, dict[str, object]], state["catalogs"])
        for field in ("plugins", "packages"):
            entries = cast(dict[str, object], catalogs[source][field])
            for name in names:
                del entries[name]
        _ = self.state.write_text(json.dumps(state))

    def test_retires_dropped_plugins_under_the_registered_team_key(self) -> None:
        sources = (
            ("verification-skills", {"source": "github", "repo": "theorem-labs/verification-skills"}),
            ("older-team", {"source": "git", "url": "https://GitHub.com/Theorem-Labs/Verification-Skills.git/"}),
            ("git-team", {"source": "git", "url": "git@github.com:theorem-labs/verification-skills.git"}),
            ("ssh-team", {"source": "git", "url": "ssh://git@github.com/theorem-labs/verification-skills"}),
        )
        for market, source in sources:
            with self.subTest(market=market):
                self.prepare("engineering", "dev-infra", producer_enabled=True, market=market, team=source)
                self.log.unlink(missing_ok=True)
                self.drop_from_catalog(source.get("repo") or source["url"], "engineering", "dev-infra")
                settings = self.checkout / ".claude/settings.json"
                _ = settings.write_text(json.dumps(json.loads(settings.read_bytes()), indent=4))
                original = settings.read_bytes()
                expected = original

                run = self.update()

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn(market, self.known())
                calls = self.calls()
                self.assertEqual(calls[0], f"plugin marketplace update {market}")
                for name in ("engineering", "dev-infra"):
                    ident = f"{name}@{market}"
                    self.assertLess(calls.index("plugin list --json"),
                                    calls.index(f"plugin uninstall {ident} --scope user"))
                    self.assertNotIn(ident, self.installed())
                    expected = expected.replace(f'        "{ident}": true,\n'.encode(), b"")
                self.assertNotEqual(expected, original)
                self.assertEqual(settings.read_bytes(), expected)
                self.assertIn(f"plugin update tasks@{market}", calls)

    def test_old_key_updates_a_full_package_after_the_first_rename(self) -> None:
        market = "verification-skills"
        ident = f"dev-infra@{market}"
        self.prepare("dev-infra", publish_shims=False, market=market, catalog_name="agent-skills")
        settings = self.checkout / ".claude/settings.json"
        original = settings.read_bytes()

        run = self.update()

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("warning:", run.stdout)
        self.assertNotIn("plugin list --json", self.calls())
        record = self.installed()[ident]
        self.assertEqual(record["version"], "2.0.0")
        self.assertTrue((Path(record["installPath"]) / "skills/example-two/SKILL.md").is_file())
        self.assertEqual(settings.read_bytes(), original)

    def test_keeps_old_key_without_replacement_skill_coverage(self) -> None:
        market = "verification-skills"
        ident = f"dev-infra@{market}"
        for case in ("dropped", "stub", "missing skill"):
            with self.subTest(case=case):
                self.prepare("dev-infra", producer_enabled=True if case == "missing skill" else None, market=market)
                self.log.unlink(missing_ok=True)
                if case == "dropped":
                    self.drop_from_catalog("theorem-labs/verification-skills", "dev-infra")
                if case == "missing skill":
                    (self.plugins_dir / "synthetic-cache/agent-infra/skills/example-two/SKILL.md").unlink()
                before = self.installed()[ident]
                skill = Path(before["installPath"]) / "skills/example-two/SKILL.md"
                payload = skill.read_bytes()
                settings = self.checkout / ".claude/settings.json"
                original = settings.read_bytes()

                run = self.update()

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assert_legacy_warning(run, "agent-infra@agent-infra")
                self.assertEqual(self.installed()[ident], before)
                self.assertEqual(skill.read_bytes(), payload)
                self.assertEqual(settings.read_bytes(), original)
                self.assertFalse([call for call in self.calls() if ident in call], self.calls())
                self.assertIn(f"plugin update tasks@{market}", self.calls())

    def test_leaves_a_legacy_name_in_a_foreign_registration_alone(self) -> None:
        for market, url in (
            ("theorem-skills", "https://github.com/another-owner/verification-skills.git"),
            ("verification-skills", "https://github.com.example/theorem-labs/verification-skills.git"),
        ):
            with self.subTest(market=market):
                self.prepare("dev-infra", producer_enabled=True, market=market, team={"source": "git", "url": url})
                catalog = self.plugins_dir / "marketplaces" / market
                (catalog / ".claude-plugin").mkdir(parents=True)
                _ = (catalog / ".claude-plugin/marketplace.json").write_text(json.dumps({
                    "name": market, "plugins": [],
                }))
                known = self.known()
                known[market].update(installLocation=str(catalog), lastUpdated=now_text())
                _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known))
                before = self.installed()
                settings = self.checkout / ".claude/settings.json"
                original = settings.read_bytes()

                run = self.update()

                self.assertEqual((run.returncode, self.calls()), (0, []), run.stdout + run.stderr)
                self.assertNotIn("warning:", run.stdout)
                self.assertEqual(self.installed(), before)
                self.assertEqual(settings.read_bytes(), original)

    def test_four_plugin_home_preserves_legacy_installs_without_agent_infra(self) -> None:
        for stubs in (False, True):
            with self.subTest(stubs=stubs):
                self.prepare("engineering", "dev-infra")
                state = json.loads(self.state.read_bytes())
                catalog = state["catalogs"]["theorem-labs/verification-skills"]
                catalog["plugins"]["verification"] = "2.0.0"
                catalog["packages"]["verification"] = ["keep"]
                if not stubs:
                    for name in ("engineering", "dev-infra"):
                        del catalog["plugins"][name]
                        del catalog["packages"][name]
                _ = self.state.write_text(json.dumps(state))
                path = self.plugins_dir / "installed_plugins.json"
                registry = json.loads(path.read_bytes())
                registry["plugins"]["verification@theorem-skills"] = [self.seed_cache("verification", "keep")]
                _ = path.write_text(json.dumps(registry))
                settings = self.checkout / ".claude/settings.json"
                declared = json.loads(settings.read_bytes())
                del declared["enabledPlugins"]["agent-infra@agent-infra"]
                declared["enabledPlugins"]["verification@theorem-skills"] = True
                _ = settings.write_text(json.dumps(declared))
                original = settings.read_bytes()

                run = self.update()

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                warnings = [line for line in run.stdout.splitlines() if "agent-infra@agent-infra" in line]
                self.assertEqual(len(warnings), 1, run.stdout)
                self.assertIn("warning", warnings[0])
                self.assertEqual(settings.read_bytes(), original)
                current = self.installed()
                self.assertEqual(set(current), set(registry["plugins"]))
                for name in ("engineering", "dev-infra"):
                    ident = f"{name}@theorem-skills"
                    self.assertEqual(current[ident], registry["plugins"][ident][0])
                    self.assertFalse([call for call in self.calls() if ident in call], self.calls())
                self.assertEqual(current["verification@theorem-skills"]["version"], "2.0.0")
                self.log.unlink()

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
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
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
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.log.unlink()
        retry = self.update()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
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

    def test_missing_claude_keeps_legacy_and_reports_an_independent_stale_pin(self) -> None:
        for stale_pin in (False, True):
            with self.subTest(stale_pin=stale_pin):
                self.prepare("engineering")
                (self.root / "bin" / "claude").unlink(missing_ok=True)
                self.env["PATH"] = str(self.root / "bin")
                python = self.root / "bin" / "python3"
                if not python.exists():
                    python.symlink_to(sys.executable)
                if stale_pin:
                    before = self.installed()
                    self.install({**{name: (row["version"], row["gitCommitSha"]) for name, row in before.items()},
                                  "fixture@legion-plugins": ("1.0.0", "a" * 40)})
                    self.declare({"legion-plugins": {"source": {
                        "source": "settings", "name": "legion-plugins", "plugins": [{
                            "name": "fixture", "source": {"source": "npm", "version": "2.0.0"},
                        }],
                    }}})
                before = self.installed()

                run = self.update()

                self.assertEqual(run.returncode, int(stale_pin), run.stdout + run.stderr)
                self.assert_legacy_warning(run, "agent-infra@agent-infra")
                if stale_pin:
                    self.assertIn("fixture@legion-plugins", run.stdout)
                self.assertEqual(self.installed(), before)
                self.assertEqual(self.calls(), [])

    def assert_legacy_warning(self, run: subprocess.CompletedProcess[str], ident: str) -> None:
        warnings = [line for line in run.stdout.splitlines() if "warning:" in line]
        self.assertEqual(len(warnings), 1, run.stdout)
        self.assertIn(ident, warnings[0])

    def test_current_stub_does_not_start_claude_even_with_a_broken_listing(self) -> None:
        self.prepare("engineering", producer_enabled=True)
        first = self.update()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self.installed()["engineering@theorem-skills"]["version"], "2.0.0")
        before = self.installed()
        self.log.unlink()
        state = json.loads(self.state.read_bytes())
        state["fail"] = ["plugin list --json"]
        _ = self.state.write_text(json.dumps(state))

        run = self.update()

        self.assertEqual((run.returncode, self.calls()), (0, []), run.stdout + run.stderr)
        self.assertNotIn("warning:", run.stdout)
        self.assertEqual(self.installed(), before)

    def test_unreadable_legacy_catalog_only_warns(self) -> None:
        self.prepare("engineering", producer_enabled=False)
        known = self.known()
        known["theorem-skills"]["lastUpdated"] = now_text()
        _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known))
        before = self.installed()

        run = self.update()

        self.assertEqual((run.returncode, self.calls()), (0, []), run.stdout + run.stderr)
        self.assert_legacy_warning(run, "agent-infra@agent-infra")
        self.assertEqual(self.installed(), before)

    def test_broken_replacement_listing_does_not_mask_an_independent_failure(self) -> None:
        for garbled in (False, True):
            for independent in (False, True):
                with self.subTest(garbled=garbled, independent=independent):
                    self.prepare("engineering", producer_enabled=True)
                    self.log.unlink(missing_ok=True)
                    state = json.loads(self.state.read_bytes())
                    state["garbled_listing"] = garbled
                    if not garbled:
                        state["fail"].append("plugin list --json")
                    if independent:
                        state["fail"].append("plugin update tasks@theorem-skills --scope user")
                    _ = self.state.write_text(json.dumps(state))
                    before = self.installed()["engineering@theorem-skills"]

                    run = self.update()

                    self.assertEqual(run.returncode, int(independent), run.stdout + run.stderr)
                    self.assert_legacy_warning(run, "agent-infra@agent-infra")
                    self.assertEqual(self.installed()["engineering@theorem-skills"], before)
                    self.assertEqual(self.calls(), ["plugin marketplace update theorem-skills",
                                                    "plugin list --json",
                                                    "plugin update tasks@theorem-skills --scope user"])

    def test_failed_legacy_commands_warn_and_allow_the_next_legacy_command(self) -> None:
        for action in ("uninstall", "update"):
            with self.subTest(action=action):
                self.prepare("engineering", "dev-infra", producer_enabled=True)
                self.log.unlink(missing_ok=True)
                state = json.loads(self.state.read_bytes())
                ident = "engineering@theorem-skills"
                other = "dev-infra@theorem-skills"
                command = f"plugin {action} {ident} --scope user"
                state["fail"] = [command]
                if action == "uninstall":
                    catalog = state["catalogs"]["theorem-labs/verification-skills"]
                    for plugin in ("engineering", "dev-infra"):
                        del catalog["packages"][plugin], catalog["plugins"][plugin]
                _ = self.state.write_text(json.dumps(state))
                before = self.installed()[ident]

                run = self.update()

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assert_legacy_warning(run, ident)
                self.assertEqual(self.installed()[ident], before)
                self.assertIn(command, self.calls())
                self.assertIn(f"plugin {action} {other} --scope user", self.calls())
                if action == "uninstall":
                    self.assertNotIn(other, self.installed())
                else:
                    self.assertEqual(self.installed()[other]["version"], "2.0.0")

    def test_uninstall_restores_settings_on_noop_or_an_unrelated_byte_change(self) -> None:
        for fault in ("uninstall_noop", "uninstall_extra_bytes"):
            with self.subTest(fault=fault):
                self.prepare("engineering", producer_enabled=True)
                self.log.unlink(missing_ok=True)
                state = json.loads(self.state.read_bytes())
                catalog = state["catalogs"]["theorem-labs/verification-skills"]
                del catalog["packages"]["engineering"], catalog["plugins"]["engineering"]
                state[fault] = True
                _ = self.state.write_text(json.dumps(state))
                settings = self.checkout / ".claude/settings.json"
                original = json.dumps(json.loads(settings.read_bytes()), indent=4).encode()
                _ = settings.write_bytes(original)
                before = self.installed()["engineering@theorem-skills"]

                run = self.update()
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

                if fault == "uninstall_noop":
                    self.assert_legacy_warning(run, "engineering@theorem-skills")
                    self.assertEqual(self.installed()["engineering@theorem-skills"], before)
                else:
                    self.assertNotIn("engineering@theorem-skills", self.installed())
                self.assertIn("plugin uninstall engineering@theorem-skills --scope user", self.calls())
                self.assertEqual(settings.read_bytes(), original)

    def test_does_not_migrate_without_a_legacy_install_or_before_release(self) -> None:
        for legacy, publish in (((), True), (("engineering",), False)):
            with self.subTest(legacy=legacy, publish=publish):
                self.prepare(*legacy, publish_shims=publish)
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse([call for call in self.calls() if "agent-infra" in call], self.calls())
                self.log.unlink()


@final
class AgentInfraIsNoDefault(FakeClaudeMachine):
    """Agent Infra is installed in some Claude configurations and is no default of these dotfiles. The
    tracked .claude/settings.json is the user settings of the configuration .bashrc makes the default,
    so a configuration without Agent Infra stays without it, and one with it moves to the sparse
    catalog with its own settings entries as they were."""

    tracked: bytes = b""

    @override
    def setUp(self) -> None:
        super().setUp()
        # The repository's real tracked settings, read when the test runs.
        self.tracked = (DOTFILES / ".claude" / "settings.json").read_bytes()

    def settings(self) -> Path:
        return self.checkout / ".claude" / "settings.json"

    def agent_infra_catalog(self) -> dict[str, object]:
        """Commit AGENT_INFRA_FILES in a local repository; return the fake's catalog of it."""
        remote = self.root / "producer-remote"
        for path, text in AGENT_INFRA_FILES.items():
            (remote / path).parent.mkdir(parents=True, exist_ok=True)
            _ = (remote / path).write_text(text, encoding="utf-8")
        _ = self.git("-C", str(remote), "init", "-q", "-b", "main")
        _ = self.git("-C", str(remote), "config", "uploadpack.allowFilter", "true")
        _ = self.git("-C", str(remote), "add", "-A")
        _ = self.git("-C", str(remote), "commit", "-qm", "the fixture of Agent Infra")
        head = self.git("-C", str(remote), "rev-parse", "HEAD")
        return {"name": "agent-infra", "clone": remote.as_uri(), "sha": head, "plugins": {"agent-infra": "1.0.0"}}

    def inline_catalogs(self) -> dict[str, object]:
        """A catalog for each inline marketplace the tracked settings declare, at the npm versions they pin."""
        settings = cast(dict[str, object], json.loads(self.tracked))
        marketplaces = cast(dict[str, dict[str, dict[str, object]]], settings.get("extraKnownMarketplaces", {}))
        catalogs: dict[str, object] = {}
        for name, entry in marketplaces.items():
            if entry["source"].get("source") == "settings":
                pins = {cast(str, plugin["name"]): cast(dict[str, str], plugin["source"])["version"]
                        for plugin in cast(list[dict[str, object]], entry["source"]["plugins"])}
                catalogs[name] = {"name": name, "sha": "7" * 40, "plugins": pins}
        return catalogs

    def with_agent_infra_from_the_whole_repository(self, catalog: Mapping[str, object], *, registered: bool = True,
                                                   installed: bool) -> dict[str, str] | None:
        """Agent Infra added from its whole repository, as Claude Code leaves it: when REGISTERED,
        registered from {"source": "github", "repo": AGENT_INFRA} with a full clone, and, when
        INSTALLED, agent-infra@agent-infra at user scope from a copy of its plugin there. Return the
        install record, if any; with neither, the configuration has no plugins/ state."""
        shutil.rmtree(self.plugins_dir, ignore_errors=True)
        self.set_state(catalogs={**self.inline_catalogs(), AGENT_INFRA: catalog})
        self.log.unlink(missing_ok=True)
        if not registered:
            return None
        clone = self.plugins_dir / "marketplaces" / "agent-infra"
        clone.parent.mkdir(parents=True)
        _ = self.git("clone", "-q", str(catalog["clone"]), str(clone))
        known = {"agent-infra": {"source": {"source": "github", "repo": AGENT_INFRA},
                                 "installLocation": str(clone), "lastUpdated": now_text()}}
        _ = (self.plugins_dir / "known_marketplaces.json").write_text(json.dumps(known), encoding="utf-8")
        records: dict[str, list[dict[str, str]]] = {}
        if installed:
            copy = self.plugins_dir / "cache" / "agent-infra" / "agent-infra" / "0.9.0"
            _ = shutil.copytree(clone / "plugins" / "agent-infra", copy)
            records[AGENT_INFRA_ID] = [{"scope": "user", "version": "0.9.0", "gitCommitSha": "9" * 40,
                                        "installPath": str(copy)}]
        _ = (self.plugins_dir / "installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": records}), encoding="utf-8")
        return records[AGENT_INFRA_ID][0] if installed else None

    def assert_sparse_clone(self) -> dict[str, object]:
        """The registered clone holds the catalog and the agent-infra plugin, and no other part.
        Return the registration."""
        registration = self.known()["agent-infra"]
        clone = Path(cast(str, registration["installLocation"]))
        self.assertTrue((clone / ".claude-plugin/marketplace.json").is_file())
        skill = clone / "plugins/agent-infra" / FIXTURE_SKILL
        self.assertEqual(skill.read_text(encoding="utf-8"), FIXTURE_SKILL_TEXT)
        self.assertFalse((clone / "plugins/other").exists(), f"{clone} holds the sibling plugin")
        self.assertFalse((clone / "envoy").exists(), f"{clone} holds envoy/")
        return registration

    def declared_and_enabled(self) -> bytes:
        """(a)'s settings: the tracked file with Claude Code's declaration of the whole repository and
        the enable it writes on install."""
        declared = cast(dict[str, dict[str, object]], json.loads(self.tracked))
        declared["extraKnownMarketplaces"]["agent-infra"] = {"source": {"source": "github", "repo": AGENT_INFRA}}
        declared["enabledPlugins"][AGENT_INFRA_ID] = True
        return json.dumps(declared, indent=2).encode()

    def assert_settings_after_the_move(self, start: bytes, registration: Mapping[str, object]) -> None:
        """The enable value is the one START held; a declaration START held follows REGISTRATION."""
        before = cast(dict[str, dict[str, object]], json.loads(start))
        after = cast(dict[str, dict[str, object]], json.loads(self.settings().read_bytes()))
        self.assertEqual(after.get("enabledPlugins", {}).get(AGENT_INFRA_ID),
                         before.get("enabledPlugins", {}).get(AGENT_INFRA_ID))
        if "agent-infra" in before.get("extraKnownMarketplaces", {}):
            before["extraKnownMarketplaces"]["agent-infra"] = {"source": registration["source"]}
            self.assertEqual(after, before)
        else:
            self.assertEqual(self.settings().read_bytes(), start)

    def change_state(self, **entries: object) -> None:
        """Set ENTRIES in the fake's state, keeping the rest."""
        state = cast(dict[str, object], json.loads(self.state.read_bytes()))
        _ = self.state.write_text(json.dumps({**state, **entries}), encoding="utf-8")

    def enabled_inline_pins(self) -> dict[str, str]:
        """Each plugin of an inline marketplace that the tracked settings enable, by id, at the version they pin."""
        enabled = cast(dict[str, object], cast(dict[str, object], json.loads(self.tracked)).get("enabledPlugins", {}))
        return {f"{plugin}@{name}": version
                for name, catalog in self.inline_catalogs().items()
                for plugin, version in cast(dict[str, dict[str, str]], catalog)["plugins"].items()
                if enabled.get(f"{plugin}@{name}") is True}

    def test_a_fresh_configuration_with_the_tracked_settings_gets_no_agent_infra(self) -> None:
        # A fresh configuration: the tracked settings and no plugins/ records. Agent Infra's catalog
        # is there for the fake to clone, so only the updater decides whether it is added.
        _ = self.settings().write_bytes(self.tracked)
        shutil.rmtree(self.plugins_dir)
        self.set_state(catalogs={**self.inline_catalogs(), AGENT_INFRA: self.agent_infra_catalog()})
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # The run reached the steps after Agent Infra's: each plugin of an inline marketplace that the
        # tracked settings enable is installed at the version they pin.
        pins = self.enabled_inline_pins()
        self.assertTrue(pins, "the tracked settings enable no plugin of an inline marketplace")
        records = self.plugins_dir / "installed_plugins.json"
        found = self.installed() if records.exists() else {}
        self.assertEqual({plugin: found.get(plugin, {}).get("version") for plugin in pins}, pins, r.stdout)
        self.assertEqual([call for call in self.calls() if "agent-infra" in call], [], r.stdout)
        known = self.plugins_dir / "known_marketplaces.json"
        self.assertNotIn("agent-infra", self.known() if known.exists() else {})
        self.assertNotIn(AGENT_INFRA_ID, self.installed() if records.exists() else {})
        self.assertFalse((self.plugins_dir / "marketplaces" / "agent-infra").exists())
        self.assertEqual(self.settings().read_bytes(), self.tracked)

    def test_an_installed_agent_infra_moves_to_the_sparse_catalog_with_its_settings_as_they_were(self) -> None:
        catalog = self.agent_infra_catalog()
        # (a) A person installed Agent Infra in this configuration: Claude Code declared the whole
        # repository and enabled the plugin, and wrote the file in its own form. (d) The same
        # settings in a configuration with no plugins/ state.
        declared = self.declared_and_enabled()
        # (c) Enabled in the settings, not installed.
        enabled = cast(dict[str, dict[str, object]], json.loads(self.tracked))
        enabled["enabledPlugins"][AGENT_INFRA_ID] = True
        cases = (
            ("a: installed, declared and enabled", declared, True, True),
            ("b: installed, the tracked settings", self.tracked, True, True),
            ("c: enabled, not installed", json.dumps(enabled, indent=2).encode(), True, False),
            ("d: declared and enabled, no plugins/ state", declared, False, False),
        )
        for case, start, registered, installed in cases:
            with self.subTest(case=case):
                seeded = self.with_agent_infra_from_the_whole_repository(catalog, registered=registered,
                                                                         installed=installed)
                _ = self.settings().write_bytes(start)
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                registration = self.assert_sparse_clone()
                record = self.installed()[AGENT_INFRA_ID]
                self.assertEqual((Path(record["installPath"]) / FIXTURE_SKILL).read_text(encoding="utf-8"),
                                 FIXTURE_SKILL_TEXT)
                if seeded is not None:
                    # The sparse catalog replaced the registration in place and kept the install.
                    self.assertEqual(record, seeded)
                # The enable value is the one the case started with; a declaration follows the registration.
                self.assert_settings_after_the_move(start, registration)
                # A second run finds agent-infra installed from the sparse catalog and moves nothing.
                self.log.unlink()
                again = self.update()
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                moves = ("plugin marketplace add", "plugin marketplace remove", "plugin install")
                self.assertEqual([call for call in self.calls() if call.startswith(moves)], [])

    def test_a_registered_agent_infra_that_is_neither_installed_nor_enabled_stays_as_it_is(self) -> None:
        # (f) Registered from the whole repository, not installed, not enabled, the tracked settings.
        _ = self.with_agent_infra_from_the_whole_repository(self.agent_infra_catalog(), installed=False)
        _ = self.settings().write_bytes(self.tracked)
        registration = self.known()["agent-infra"]
        clone = Path(cast(str, registration["installLocation"]))

        def files() -> dict[str, bytes]:
            return {str(path.relative_to(clone)): path.read_bytes() for path in clone.rglob("*")
                    if path.is_file() and ".git" not in path.relative_to(clone).parts}

        whole = files()
        self.assertIn(str(Path("plugins/other/.claude-plugin/plugin.json")), whole)
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([call for call in self.calls() if "agent-infra" in call], [], r.stdout)
        self.assertEqual(self.known()["agent-infra"], registration)
        self.assertEqual(files(), whole)
        self.assertNotIn(AGENT_INFRA_ID, self.installed())
        self.assertEqual(self.settings().read_bytes(), self.tracked)

    def test_a_failed_sparse_add_keeps_agent_infra_as_it_was_and_the_next_run_moves_it(self) -> None:
        # The sparse add fails once: (e) case (b), installed with the tracked settings, and (g) case
        # (a), installed, declared and enabled. The fault names the operation and the repository.
        catalog = self.agent_infra_catalog()
        add = f"plugin marketplace add {AGENT_INFRA}"
        for case, start in (("e: case b", self.tracked), ("g: case a", self.declared_and_enabled())):
            seeded = self.with_agent_infra_from_the_whole_repository(catalog, installed=True)
            whole = self.known()["agent-infra"]
            _ = self.settings().write_bytes(start)
            self.change_state(fail=[add])
            with self.subTest(case=case, run="the failed run"):
                r = self.update()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(len([call for call in self.calls() if call.startswith(add + " ")]), 1, r.stdout)
                self.assertIn(f"simulated failure: {add} ", r.stdout)
                self.assertEqual(self.known()["agent-infra"], whole)
                self.assertTrue((Path(cast(str, whole["installLocation"])) / "plugins/other").is_dir())
                self.assertEqual(self.installed().get(AGENT_INFRA_ID), seeded)
                self.assertEqual(self.settings().read_bytes(), start)
            self.change_state(fail=[])
            with self.subTest(case=case, run="the next run, without the fault"):
                r = self.update()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.installed().get(AGENT_INFRA_ID), seeded)
                self.assert_settings_after_the_move(start, self.assert_sparse_clone())

    def test_a_settings_change_after_the_run_read_them_stops_the_move_before_any_write(self) -> None:
        # (h) The updater's own functions, loaded from the script. Another key of settings.json
        # changes after Claude() read the file and before the move: the change stays, and no
        # Claude Code command runs.
        updater = load_updater()
        start = self.declared_and_enabled()
        _ = self.settings().write_bytes(start)
        reached = self.root / "claude-reached"
        stub = self.root / "claude-stub"
        write_executable(stub, f"#!/bin/sh\necho \"$*\" >> '{reached}'\nexit 1\n")
        claude = updater.Claude(self.settings().parent, stub)
        changed = cast(dict[str, object], json.loads(start))
        changed["changedAfterTheRunReadTheFile"] = True
        changed_bytes = json.dumps(changed, indent=2).encode()
        _ = self.settings().write_bytes(changed_bytes)
        self.assertFalse(updater.migrate_agent_infra(claude, self.settings().parent, moved=True, install=True))
        self.assertFalse(reached.exists(), "a Claude Code command ran")
        self.assertEqual(self.settings().read_bytes(), changed_bytes)
        self.assertEqual(len(claude.failures), 1, claude.failures)
        self.assertIn(str(self.settings()), claude.failures[0])

    def terminate_during_the_add(self) -> tuple[int, str]:
        """Start the updater, send it SIGTERM while the fake's add waits after it wrote the registration
        and the settings, and return its exit status and output."""
        waiting = self.root / "claude-waiting"
        self.change_state(hang={"command": f"plugin marketplace add {AGENT_INFRA}", "ready": str(waiting)})
        run = subprocess.Popen([str(self.checkout / "scripts" / SCRIPT.name)], env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, start_new_session=True)
        self.addCleanup(end_process_group, run)
        deadline = time.monotonic() + 60
        while not waiting.exists():
            self.assertLess(time.monotonic(), deadline, "the fake's add did not wait")
            try:
                _ = run.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
            self.fail(f"the run ended before the add waited: {run.communicate()[0]}")
        run.send_signal(signal.SIGTERM)
        output = run.communicate(timeout=60)[0]
        self.change_state(hang=None)
        return run.returncode, output

    def test_a_sigterm_during_the_add_puts_the_settings_back(self) -> None:
        # (i) Case (b). scripts/dotfiles-sync runs the updater under `timeout -k`, whose SIGTERM can
        # come while Claude Code's add runs, after the add wrote its declaration into the settings.
        _ = self.with_agent_infra_from_the_whole_repository(self.agent_infra_catalog(), installed=True)
        _ = self.settings().write_bytes(self.tracked)
        returncode, output = self.terminate_during_the_add()
        self.assertEqual(self.settings().read_bytes(), self.tracked, output)
        self.assertEqual(returncode, 128 + signal.SIGTERM, output)

    def test_a_sigterm_after_claude_code_registered_the_sparse_catalog_and_the_next_run_finishes_the_move(
            self) -> None:
        # (j) Case (a): installed, declared and enabled. The SIGTERM comes after Claude Code's add
        # registered the sparse catalog; the next run, with no fault, ends as an uninterrupted move.
        seeded = self.with_agent_infra_from_the_whole_repository(self.agent_infra_catalog(), installed=True)
        start = self.declared_and_enabled()
        _ = self.settings().write_bytes(start)
        returncode, output = self.terminate_during_the_add()
        self.assertEqual(returncode, 128 + signal.SIGTERM, output)
        # The SIGTERM came after Claude Code registered the sparse catalog.
        _ = self.assert_sparse_clone()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.installed().get(AGENT_INFRA_ID), seeded)
        self.assert_settings_after_the_move(start, self.assert_sparse_clone())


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

    def test_successful_claude_step_prints_only_warning_lines(self) -> None:
        updater = self.checkout / "scripts" / SCRIPT.name
        write_executable(updater, "#!/bin/sh\n"
                         "printf '%s\\n' 'claude-plugins-update: warning: agent-infra@agent-infra inactive' "
                         "'claude-plugins-update: idle' 'diagnostic contains the word warning:'\n")

        run = self.sync_tools(self.checkout)

        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("claude-plugins-update: warning: agent-infra@agent-infra", run.stdout)
        self.assertNotIn("claude-plugins-update: idle", run.stdout)
        self.assertNotIn("diagnostic contains", run.stdout)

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
