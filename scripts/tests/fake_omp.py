"""One fake omp for the tests of the marketplace step of scripts/dotfiles-follow, of its call from
installers/omp.sh and of its call from scripts/dotfiles-sync, and the data and readers those tests
share. write() puts the fake at a path as an executable Python script.

It models what Oh My Pi 18.18.6 (the pin of mise.toml) does, as measured on that release:

- `plugin marketplace list` prints the text of the pin: "No marketplaces configured", or
  "Configured Marketplaces:" and one `  <name>  <source>` line for each registration, in the order
  the registrations were added (test_dotfiles_follow_marketplace holds it equal, byte for byte, to
  the fixtures in omp-marketplace-list/).
- `plugin marketplace update <name>` exits 1 for an unknown name, for a name the state marks as
  failing, and when the catalog of the name's source is now named otherwise (Oh My Pi refuses an
  update across a change of the catalog's name).
- `plugin marketplace add <source>` registers the catalog under its current name, beside any other
  name, and exits 1 when the add is marked as failing or that name is registered already.
- `plugin marketplace remove <name>` removes the registration and keeps the plugins.
- `plugin install <plugin>@<catalog>` exits 1 for an unregistered catalog, for a plugin of the same
  name installed under another ID, and for a marked failure. It installs nothing when the lock
  holds the plugin's name, and exits 0 there by default (see the comment in the script).
  Otherwise it installs and writes the lock entry. It records the version the package's
  plugin.json states, else the catalog entry's, else 0.0.0, as the pin does. It writes the package
  to a copy of its own, cache/plugins/<catalog>___<plugin>___<version>, with an @<six characters>
  suffix while that name is taken, copies the executable bit of its script, and records the copy's
  absolute path. With --scope=user it adds a user record beside the ID's others; without, the
  record replaces them.
- `plugin uninstall <id>` removes the ID and its lock entry, and exits 1 for an ID that is not
  installed or a marked failure (which leaves it installed).
- `plugin upgrade <id>` records the version as install does and writes the lock entry. Where the
  record has an installPath it writes a new copy as install does and points the record at it,
  removing the old copy only when its version differs: a copy at the same version stays. It keeps
  `"enabled": false` and drops any other enabled value, since the pin counts a record with no
  enabled as enabled. With --scope=user it exits 1, as the pin does, for a record whose
  installPath is not a string. Without a scope it upgrades such a record in place, which the pin
  refuses too; some fixtures (test_dotfiles_follow_jj.py's) write records with no installPath.
- Any other command exits 99, so a command the code should not run fails its test.

The plugins are $DOTFILES_DIR/omp/plugins/installed_plugins.json and the lock is
$DOTFILES_DIR/omp/plugins/omp-plugins.lock.json: dotfiles-follow's run_step sets DOTFILES_DIR to the
checkout for every command.

Its state is the JSON file FAKE_OMP_STATE (none: no registration and no catalog):

    registrations     [[name, source], ...], in the order they were added
    catalogs          {source: {"name": the catalog's current name,
                                "versions": {plugin: version, or null for none},
                                "manifest_versions": {plugin: the version its plugin.json states,
                                                      or null for none},
                                "explicit_null": [plugins whose entry holds "version": null],
                                "executables": [plugins whose package holds an executable script],
                                "links": [plugins whose package holds a committed link,
                                          skills/sample/linked.md to SKILL.md],
                                "linked_sources": [plugins whose package directory is a committed
                                                   link to plugins/<plugin>-tree],
                                "skills": {plugin: the text of its skills/sample/SKILL.md}}};
                      a source with no entry keeps the name it is registered under. A plugin
                      whose version is null has no version in its catalog entry or, unless
                      manifest_versions names it, in its .claude-plugin/plugin.json, as
                      theorem-labs/agent-infra states none.
    version           a plugin's version where its catalog names none (default "0.2.0")
    fail              {"update": [names], "add": true, "remove": [names],
                       "install": [IDs], "install_noop": [IDs] (exit 0 and install nothing),
                       "uninstall": [IDs], "upgrade_extra": [IDs] (exit 0 with an extra file,
                       extra.txt, in the new copy)}
    lock_refusal_exit the status of the install that the lock refuses (default 0; the pin's is 1)
    list_output       the text `list` prints in place of the registrations
    sleep             {"args": [...], "seconds": n, "marker": path}: the call with exactly these
                      arguments writes {"pid": its pid} to the marker, then sleeps

Its call log is FAKE_OMP_LOG: one JSON object a line, with the call's `args`, `has_omp_profile`
and `has_pi_profile` (whether OMP_PROFILE and PI_PROFILE were set), `agent_dir` (the value of
PI_CODING_AGENT_DIR, or null) and `path`, the path it ran as. With RECORD set it also appends
`omp <args>` to that file, so a test of the sync can order its calls after Bun's and mise's.

Under OMP_PROFILE or PI_PROFILE `legion` it logs the call and exits 1. Its environment knobs:

- FAKE_OMP_UPDATE_FAIL=<name>: `plugin marketplace update <name>` prints "catalog refresh failed"
  on stderr and exits 8.
- FAKE_OMP_DELAY=<seconds>: `plugin marketplace update` sleeps that long before anything else.
- FAKE_OMP_FAIL=<plugin>,...: `plugin upgrade` of one of these plugins sets its installed version
  to "partial", prints "upgrade failed midway: <plugin>" on stderr and exits 7.
- FAKE_OMP_HANG=<plugin> with FAKE_OMP_MARKER=<path>: `plugin upgrade` of that plugin sets its
  installed version to "partial" and starts a child that, 2 s later, writes "late child write" to
  the lock and "child survived" to the marker's path with its suffix replaced by .late. It writes
  {"pid": the child's pid, "deadline": the monotonic time of the child's writes} to the marker, then
  sleeps 30 s before it upgrades as below.
- FAKE_OMP_INVALID_BYTES=<plugin>: `plugin upgrade` of that plugin upgrades it, then writes the
  byte 0xff and a newline to stdout and exits 7.
- FAKE_OMP_VERSIONS=<JSON object>: `plugin upgrade` of a plugin the object names sets the version
  it gives, in place of the catalog's, and needs no registration.
- FAKE_OMP_DATA_LOG=<path>: every call appends its MISE_DATA_DIR ("unset" when there is none) to
  that file as a line.
- FAKE_OMP_REWRITE_LOCK=1: every call that a legion profile does not stop writes
  {"plugins": {}, "rewritten": true} to the lock before its command. It is off by default, since a
  lock emptied on every call hides the install that the lock refuses.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TEAM_SOURCE = "theorem-labs/verification-skills"
OLD_NAME = "agent-skills"
NEW_NAME = "theorem-skills"
OTHER_NAME = "other-cat"
OTHER_SOURCE = "example/other"
TEAM_PLUGINS = ("verification", "tasks", "engineering", "dev-infra")
TEAM_LOCK = json.dumps({
    "plugins": {plugin: {"version": "0.1.0", "enabledFeatures": None, "enabled": True} for plugin in TEAM_PLUGINS},
    "settings": {},
}, indent=2) + "\n"

SCRIPT = r'''#!/usr/bin/env python3
# The fake omp of scripts/tests/fake_omp.py, whose docstring says what it models.
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
env = os.environ
with Path(env["FAKE_OMP_LOG"]).open("a") as log:
    log.write(json.dumps({
        "args": args,
        "has_omp_profile": "OMP_PROFILE" in env,
        "has_pi_profile": "PI_PROFILE" in env,
        "agent_dir": env.get("PI_CODING_AGENT_DIR"),
        "path": os.path.abspath(sys.argv[0]),
    }) + "\n")
if env.get("RECORD"):
    with Path(env["RECORD"]).open("a") as log:
        log.write("omp " + " ".join(args) + "\n")
explicit_user = args[-1:] == ["--scope=user"]
if explicit_user:
    args = args[:-1]
if env.get("FAKE_OMP_DATA_LOG"):
    with Path(env["FAKE_OMP_DATA_LOG"]).open("a") as log:
        log.write(env.get("MISE_DATA_DIR", "unset") + "\n")
if env.get("OMP_PROFILE") == "legion" or env.get("PI_PROFILE") == "legion":
    sys.exit(1)

state_path = Path(env["FAKE_OMP_STATE"]) if env.get("FAKE_OMP_STATE") else None
state = json.loads(state_path.read_text()) if state_path and state_path.exists() else {}
registrations = state.get("registrations", [])
fail = state.get("fail", {})


def plugins_dir():
    return Path(env["DOTFILES_DIR"]) / "omp/plugins"


def lock_path():
    return plugins_dir() / "omp-plugins.lock.json"


if env.get("FAKE_OMP_REWRITE_LOCK") == "1":
    lock_path().write_text('{"plugins": {}, "rewritten": true}\n')

sleep = state.get("sleep")
if sleep and sleep.get("args") == args:
    marker = Path(sleep["marker"])
    marker.with_name(marker.name + ".new").write_text(json.dumps({"pid": os.getpid()}))
    os.replace(marker.with_name(marker.name + ".new"), marker)
    time.sleep(float(sleep["seconds"]))


def refuse(message, status=1):
    print("\u2718 " + message, file=sys.stderr)
    sys.exit(status)


def bare(source):
    """SOURCE as owner/repository, without case, a GitHub prefix or a final .git or /."""
    text = source.lower()
    for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.endswith("/"):
        text = text[:-1]
    elif text.endswith(".git"):
        text = text[:-4]
    return text


def catalog(source):
    """The state's catalog of SOURCE, or None for no catalog or no source (an unregistered name)."""
    if source is None:
        return None
    for key, value in state.get("catalogs", {}).items():
        if bare(key) == bare(source):
            return value
    return None


def registered(name):
    return next((source for known, source in registrations if known == name), None)


def catalog_name(source, name):
    found = catalog(source)
    return found["name"] if found and "name" in found else name


def catalog_version(source, plugin):
    found = catalog(source) or {}
    return found.get("versions", {}).get(plugin, state.get("version", "0.2.0"))


def save_state():
    state["registrations"] = registrations
    state_path.write_text(json.dumps(state))


def read_json(path, empty):
    return json.loads(path.read_text()) if path.exists() else empty


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")

def recorded(version):
    """The version the pin records for a plugin whose package states VERSION (None: none)."""
    return "0.0.0" if version is None else version


def manifest_version(source, plugin):
    """The version the plugin.json of PLUGIN's package states: the catalog's manifest_versions
    entry where it has one, else its catalog entry's (None: none)."""
    declared = (catalog(source) or {}).get("manifest_versions", {})
    return declared[plugin] if plugin in declared else catalog_version(source, plugin)


def installed_version(source, plugin):
    """The version the pin records for PLUGIN: its plugin.json's, else its catalog entry's, else
    0.0.0, the order Oh My Pi 18.18.6 reads them in for a package in the catalog's own checkout.
    Oh My Pi reads a package.json's version before 0.0.0; no fixture package holds one."""
    declared = manifest_version(source, plugin)
    return recorded(declared if declared is not None else catalog_version(source, plugin))


def skill_text(source, plugin):
    return (catalog(source) or {}).get("skills", {}).get(plugin, "Synthetic skill\n")


def executable(source, plugin):
    return plugin in (catalog(source) or {}).get("executables", [])


def write_payload(package, plugin, version, retired, text="Synthetic skill\n", script=False, link=False):
    manifest = package / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    write_json(manifest, {"name": plugin} if version is None else {"name": plugin, "version": version})
    skill = package / "skills/sample/SKILL.md"
    if retired:
        skill.unlink(missing_ok=True)
        if skill.parent.is_dir():
            skill.parent.rmdir()
            skill.parent.parent.rmdir()
    else:
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(text)
        if script:
            run = skill.parent / "scripts/run.sh"
            run.parent.mkdir(exist_ok=True)
            run.write_text("#!/bin/sh\necho synthetic\n")
            run.chmod(0o755)
        linked = skill.parent / "linked.md"
        if link and not linked.is_symlink():
            linked.symlink_to("SKILL.md")
        elif not link and linked.is_symlink():
            linked.unlink()


def copy_dir(name, plugin, version, previous):
    """The directory of a new copy of PLUGIN of the catalog NAME, recorded at VERSION, as Oh My Pi
    18.18.6 names it: cache/plugins/<name>___<plugin>___<version>, with an @<six characters>
    suffix while that name is taken. It removes PREVIOUS, the installPath of the record the copy
    replaces, when that is a directory directly in cache/plugins at another version; a copy at the
    same version stays, as the pin keeps it."""
    cache = plugins_dir() / "cache/plugins"
    base = cache / f"{name}___{plugin}___{version}"
    package, taken = base, 0
    while package.exists():
        taken += 1
        package = base.with_name(f"{base.name}@{taken:06d}")
    if previous:
        old = Path(previous)
        if old.parent == cache and old.is_dir() and old.name.partition("@")[0] != base.name:
            shutil.rmtree(old)
    return package


def cache_catalog(source, name):
    """Model the cache of a fetched Git-backed catalog, not the installed payloads."""
    root = plugins_dir() / "cache" / "marketplaces" / name
    root.mkdir(parents=True, exist_ok=True)
    found = catalog(source) or {}
    names = found.get("versions", {})
    if bare(source) == "theorem-labs/verification-skills":
        names = {**dict.fromkeys(("verification", "tasks", "engineering", "dev-infra")), **names}
        remote = env.get("FAKE_OMP_TEAM_REMOTE")
        if remote:
            if not (root / ".git").exists():
                subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "fetch", "-q", remote, "HEAD"], check=True)
            subprocess.run(["git", "-C", str(root), "update-ref", "HEAD", "FETCH_HEAD"], check=True)
    entries = []
    for plugin in names:
        version = catalog_version(source, plugin)
        package = root / "plugins" / plugin
        if plugin in found.get("linked_sources", []) and not package.is_symlink():
            # The catalog commits its package directory as a link to a sibling directory.
            target = package.with_name(f"{plugin}-tree")
            if package.is_dir():
                package.rename(target)
            target.mkdir(parents=True, exist_ok=True)
            package.symlink_to(target.name)
        write_payload(
            package, plugin, manifest_version(source, plugin),
            plugin in found.get("manifest_only", []), skill_text(source, plugin), executable(source, plugin),
            plugin in found.get("links", []),
        )
        if version is not None or plugin in found.get("explicit_null", []):
            entry = {"name": plugin, "version": version}
        else:
            entry = {"name": plugin}
        entries.append({**entry, "source": f"./plugins/{plugin}"})
    write_json(root / "marketplace.json", {"name": name, "plugins": entries})



if args == ["plugin", "marketplace", "list"]:
    if "list_output" in state:
        sys.stdout.write(state["list_output"])
    elif not registrations:
        sys.stdout.write("No marketplaces configured\n\nAdd one with: omp plugin marketplace add <source>\n")
    else:
        sys.stdout.write("Configured Marketplaces:\n\n" + "".join(f"  {name}  {source}\n" for name, source in registrations))
    sys.exit(0)

if args[:3] == ["plugin", "marketplace", "update"] and len(args) == 4:
    time.sleep(float(env.get("FAKE_OMP_DELAY") or 0))
    name = args[3]
    if name == env.get("FAKE_OMP_UPDATE_FAIL"):
        print("catalog refresh failed", file=sys.stderr)
        sys.exit(8)
    source = registered(name)
    if source is None:
        refuse(f'Marketplace "{name}" not found')
    if name in fail.get("update", []):
        refuse(f"Failed to update marketplace: Error: git fetch of {source} failed: Could not resolve host: github.com")
    current = catalog_name(source, name)
    if current != name:
        refuse(
            f'Failed to update marketplace: Error: Marketplace catalog name changed from "{name}" to "{current}".'
            " Remove and re-add the marketplace to update."
        )
    cache_catalog(source, name)
    print(f"\u2714 Updated marketplace {name}")
    sys.exit(0)

if args[:3] == ["plugin", "marketplace", "add"] and len(args) == 4:
    source = args[3]
    if fail.get("add"):
        refuse(f"Failed to add marketplace: Error: git clone of {source} failed: Could not resolve host: github.com")
    found = catalog(source)
    if found is None:
        refuse(f"Failed to add marketplace: Error: no catalog at {source}")
    name = found["name"]
    if registered(name) is not None:
        refuse(f'Failed to add marketplace: Marketplace "{name}" already exists')
    registrations.append([name, source])
    save_state()
    cache_catalog(source, name)
    print(f"\u2714 Added marketplace {name}")
    sys.exit(0)

if args[:3] == ["plugin", "marketplace", "remove"] and len(args) == 4:
    name = args[3]
    if registered(name) is None or name in fail.get("remove", []):
        refuse(f'Failed to remove marketplace "{name}"')
    registrations = [entry for entry in registrations if entry[0] != name]
    save_state()
    print(f"\u2714 Removed marketplace {name}")
    sys.exit(0)

if args[:2] in (["plugin", "install"], ["plugin", "uninstall"]) and len(args) == 3:
    ident = args[2]
    plugin, _, name = ident.rpartition("@")
    installed_path = plugins_dir() / "installed_plugins.json"
    installed = read_json(installed_path, {"version": 2, "plugins": {}})
    plugins = installed.setdefault("plugins", {})
    lock = read_json(lock_path(), {"plugins": {}})
    if args[1] == "uninstall":
        if ident not in plugins:
            refuse(f'Plugin "{ident}" is not installed')
        if ident in fail.get("uninstall", []):
            refuse(f"Failed to uninstall {ident}: EBUSY: resource busy or locked")
        del plugins[ident]
        write_json(installed_path, installed)
        lock.setdefault("plugins", {}).pop(plugin, None)
        write_json(lock_path(), lock)
        print(f"\u2714 Uninstalled {ident}")
        sys.exit(0)
    source = registered(name)
    if source is None:
        refuse(f'Marketplace "{name}" not found')
    holder = next((other for other in plugins if other.rpartition("@")[0] == plugin and other != ident), None)
    if holder is not None:
        refuse(f'Runtime package name "{plugin}" conflicts with installed plugin "{holder}"')
    if ident in fail.get("install", []):
        refuse(f"Failed to install {ident}: Error: Could not resolve host: github.com")
    if plugin in lock.get("plugins", {}):
        # The pin refuses this install with exit 1. The fake exits 0 by default on purpose: that is
        # the harder case, since the code must judge each install by installed_plugins.json
        # whatever the status. lock_refusal_exit 1 gives the pin's status.
        refuse(f'Runtime package name "{plugin}" conflicts with installed package "{plugin}"', state.get("lock_refusal_exit", 0))
    if ident in fail.get("install_noop", []):
        sys.exit(0)
    have = installed_version(source, plugin)
    package = copy_dir(name, plugin, have, None)
    write_payload(
        package, plugin, manifest_version(source, plugin), plugin in (catalog(source) or {}).get("manifest_only", []),
        skill_text(source, plugin), executable(source, plugin),
    )
    record = {"scope": "user", "version": have, "installPath": str(package)}
    if explicit_user:
        plugins.setdefault(ident, []).append(record)
    else:
        plugins[ident] = [record]
    write_json(installed_path, installed)
    lock.setdefault("plugins", {})[plugin] = {"version": have, "enabledFeatures": None, "enabled": True}
    write_json(lock_path(), lock)
    print(f"\u2714 Installed {ident}")
    sys.exit(0)

if args[:2] == ["plugin", "enable"] and len(args) == 3 and args[2] in fail.get("enable_noop", []):
    sys.exit(0)

if args[:2] in (["plugin", "enable"], ["plugin", "disable"]) and len(args) == 3:
    ident = args[2]
    if ident in fail.get("enable", []):
        refuse(f"Failed to enable {ident}")
    path = plugins_dir() / "installed_plugins.json"
    installed = read_json(path, {})
    records = installed.get("plugins", {}).get(ident)
    if not records:
        refuse(f'Plugin "{ident}" is not installed')
    enabled = args[1] == "enable"
    record = next(row for row in records if not explicit_user or row["scope"] == "user")
    record["enabled"] = enabled
    write_json(path, installed)
    lock = read_json(lock_path(), {"plugins": {}})
    lock.setdefault("plugins", {}).setdefault(ident.rpartition("@")[0], {})["enabled"] = enabled
    write_json(lock_path(), lock)
    sys.exit(0)

if args[:2] == ["plugin", "upgrade"] and len(args) == 3:
    ident = args[2]
    plugin, _, name = ident.rpartition("@")
    installed_path = plugins_dir() / "installed_plugins.json"
    installed = json.loads(installed_path.read_text())
    record = next(row for row in installed["plugins"][ident] if not explicit_user or row["scope"] == "user")
    if plugin in env.get("FAKE_OMP_FAIL", "").split(","):
        record["version"] = "partial"
        installed_path.write_text(json.dumps(installed))
        print("upgrade failed midway: " + plugin, file=sys.stderr)
        sys.exit(7)
    if plugin == env.get("FAKE_OMP_HANG"):
        record["version"] = "partial"
        installed_path.write_text(json.dumps(installed))
        marker = Path(env["FAKE_OMP_MARKER"])
        late = marker.with_suffix(".late")
        child = subprocess.Popen([
            sys.executable, "-c",
            "import pathlib, time; time.sleep(2); "
            + "pathlib.Path(" + repr(str(lock_path())) + ").write_text('late child write'); "
            + "pathlib.Path(" + repr(str(late)) + ").write_text('child survived')",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        marker.write_text(json.dumps({"pid": child.pid, "deadline": time.monotonic() + 2}))
        time.sleep(30)
    versions = json.loads(env["FAKE_OMP_VERSIONS"]) if env.get("FAKE_OMP_VERSIONS") else {}
    source = registered(name)
    if plugin in versions:
        manifest = versions[plugin]
        have = recorded(manifest)
    else:
        if source is None:
            refuse(f'Marketplace "{name}" not found')
        manifest = manifest_version(source, plugin)
        have = installed_version(source, plugin)
    previous = record.get("installPath")
    if explicit_user and not isinstance(previous, str):
        refuse('The "paths[0]" property must be of type string, got undefined')
    record["version"] = have
    if record.get("enabled") is not False:
        # The pin writes enabled into the new record only when it was false.
        record.pop("enabled", None)
    if isinstance(previous, str):
        package = copy_dir(name, plugin, have, previous)
        retired = plugin in (catalog(source) or {}).get("manifest_only", [])
        write_payload(package, plugin, manifest, retired, skill_text(source, plugin), executable(source, plugin))
        if ident in fail.get("upgrade_extra", []):
            (package / "extra.txt").write_text("written by the upgrade\n")
        record["installPath"] = str(package)
    installed_path.write_text(json.dumps(installed))
    lock = read_json(lock_path(), {"plugins": {}})
    lock.setdefault("plugins", {}).setdefault(plugin, {})["version"] = have
    write_json(lock_path(), lock)
    if plugin == env.get("FAKE_OMP_INVALID_BYTES"):
        os.write(1, b"\xff\n")
        sys.exit(7)
    sys.exit(0)

print("unexpected omp arguments: " + repr(args), file=sys.stderr)
sys.exit(99)
'''


def write(path: Path) -> Path:
    """Write the fake to PATH, executable, and return PATH."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SCRIPT)
    path.chmod(0o755)
    return path


def write_state(path: Path, state: dict[str, Any]) -> None:
    path.write_text(json.dumps(state))


def read_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def read_calls(log: Path) -> list[dict[str, Any]]:
    """The fake's call log: one dict a call, oldest first ([] before the first call)."""
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def read_args(log: Path) -> list[list[str]]:
    """The arguments of each call in the fake's call log LOG, oldest first."""
    return [record["args"] for record in read_calls(log)]


def read_registrations(state_path: Path) -> list[list[str]]:
    """The registrations, [name, source] each, of the fake's state at STATE_PATH."""
    return read_state(state_path)["registrations"]


def write_installed(path: Path, installed: dict[str, str]) -> None:
    """Write an installed_plugins.json at PATH that holds each ID of INSTALLED ({ID: version}) with
    one record at its version. Its installPath names the copy Oh My Pi would have made,
    cache/plugins/<catalog>___<plugin>___<version> beside PATH, which is not there: Oh My Pi
    18.18.6 refuses a record whose installPath is not an absolute path, and upgrades one whose copy
    is gone."""
    copies = path.parent / "cache/plugins"
    path.write_text(json.dumps({
        "version": 2,
        "plugins": {
            ident: [{
                "scope": "user", "version": version,
                "installPath": str(copies / "___".join((ident.rpartition("@")[2], ident.rpartition("@")[0], version))),
            }]
            for ident, version in installed.items()
        },
    }))


def read_installed(path: Path) -> dict[str, object]:
    """{ID: the version of its first record} of the installed_plugins.json at PATH."""
    return {ident: records[0]["version"] for ident, records in json.loads(path.read_text())["plugins"].items()}


def ids(name: str, plugins: tuple[str, ...] = TEAM_PLUGINS) -> list[str]:
    """The ID of each of PLUGINS under the catalog NAME."""
    return [f"{plugin}@{name}" for plugin in plugins]


def move_calls(old: str, new: str) -> list[list[str]]:
    """The calls of a move of the four from the team catalog's name OLD to NEW (row ST1): the fetch
    (the update, which Oh My Pi refuses across the change of name, then the add and a second list),
    every uninstall, every install, then the removal of the old registration."""
    return [
        ["plugin", "marketplace", "list"],
        ["plugin", "marketplace", "update", old],
        ["plugin", "marketplace", "add", TEAM_SOURCE],
        ["plugin", "marketplace", "list"],
        *(["plugin", "uninstall", ident] for ident in ids(old)),
        *(["plugin", "install", ident] for ident in ids(new)),
        ["plugin", "marketplace", "remove", old],
    ]
