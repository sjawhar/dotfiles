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
- An absolute path is a local catalog: its .claude-plugin/marketplace.json gives its name and
  versions, `add` registers its resolved path, `update` reads the file again, and an install or
  upgrade copies the plugin's directory there (plugins/<plugin>), as the pin does.
- `plugin marketplace remove <name>` removes the registration and its download
  (cache/marketplaces/<name>), and keeps the plugins.
- `plugin install <plugin>@<catalog>` exits 1 for an unregistered catalog, for a plugin of the same
  name installed under another ID, and for a marked failure. It installs nothing when the lock
  holds the plugin's name, and exits 0 there by default (see the comment in the script).
  Otherwise it installs the catalog's version and writes the lock entry.
- `plugin uninstall <id>` removes the ID and its lock entry, and exits 1 for an ID that is not
  installed or a marked failure (which leaves it installed).
- `plugin upgrade <id>` sets the catalog's version and writes the lock entry.
- Any other command exits 99, so a command the code should not run fails its test.

The plugins are $DOTFILES_DIR/omp/plugins/installed_plugins.json and the lock is
$DOTFILES_DIR/omp/plugins/omp-plugins.lock.json: dotfiles-follow's run_step sets DOTFILES_DIR to the
checkout for every command.

With registry_file set in its state, its registrations live where the pin keeps them, in
marketplaces.json in $OMP_CONFIG_ROOT (else ~/.omp): version 1 and one row a registration ({name,
sourceType, sourceUri, catalogPath, addedAt, updatedAt}), written to marketplaces.json.tmp and
renamed over it. One that is not version 1 with a list reads as no registration, as the pin reads
it. With no such file, the state's registrations are read, and the first change writes the file.
Without registry_file, the state alone holds them and no registry is written.

Its state is the JSON file FAKE_OMP_STATE (none: no registration and no catalog):

    registrations     [[name, source], ...], in the order they were added
    catalogs          {source: {"name": the catalog's current name,
                                "versions": {plugin: version}}}; a source with no entry keeps the
                      name it is registered under
    version           a plugin's version where its catalog names none (default "0.2.0")
    fail              {"update": [names], "add": true, "remove": [names],
                       "install": [IDs], "install_noop": [IDs] (exit 0 and install nothing),
                       "uninstall": [IDs]}
    lock_refusal_exit the status of the install that the lock refuses (default 0; the pin's is 1)
    list_output       the text `list` prints in place of the registrations
    sleep             {"args": [...], "seconds": n, "marker": path}: the call with exactly these
                      arguments writes {"pid": its pid} to the marker, then sleeps
    registry_file     true: read and write the registrations in Oh My Pi's registry (above)
    kill              {"args": [...], "when": "before" or "after", "signal": "KILL" or "TERM"}: the
                      call with exactly these arguments (without a final --scope=user) sends the
                      signal to its caller, before its command (and then exits 1) or after it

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
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# The names the tests use: the team catalog's source and its name before and after the rename of
# dispatch://INFRA-4807, and a catalog of another repository.
TEAM_SOURCE = "theorem-labs/verification-skills"
OLD_NAME = "agent-skills"
NEW_NAME = "theorem-skills"
OTHER_NAME = "other-cat"
OTHER_SOURCE = "example/other"
TEAM_PLUGINS = ("verification", "tasks")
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
fail = state.get("fail", {})


def registry_path():
    """Oh My Pi's marketplace registry: marketplaces.json in OMP_CONFIG_ROOT, else in ~/.omp."""
    root = env.get("OMP_CONFIG_ROOT")
    return (Path(root) if root else Path(env.get("HOME", "/nonexistent")) / env.get("PI_CONFIG_DIR", ".omp")) / "marketplaces.json"


def read_registry():
    """The registrations as [[name, source], ...] from the registry, as the pin reads it: one that
    is not version 1 with a list of marketplaces reads as none. With no registry, or without
    registry_file in the state, the state's."""
    if not state.get("registry_file"):
        return state.get("registrations", [])
    try:
        data = json.loads(registry_path().read_text())
    except FileNotFoundError:
        return state.get("registrations", [])
    except ValueError:
        return []
    rows = data.get("marketplaces") if isinstance(data, dict) and data.get("version") == 1 else None
    if not isinstance(rows, list):
        return []
    return [[row["name"], row["sourceUri"]] for row in rows if isinstance(row, dict) and "name" in row and "sourceUri" in row]


registrations = read_registry()
kill = state.get("kill")
if kill and kill.get("args") == args:
    import atexit
    import signal

    def kill_caller():
        os.kill(os.getppid(), getattr(signal, "SIG" + kill.get("signal", "KILL")))

    if kill.get("when") == "after":
        atexit.register(kill_caller)
    else:
        kill_caller()
        sys.exit(1)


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


def local_catalog(source):
    """The catalog of SOURCE when it is a local one: an absolute path whose
    .claude-plugin/marketplace.json names it, read on each call as the pin reads it; else None."""
    if not isinstance(source, str) or not os.path.isabs(source):
        return None
    try:
        data = json.loads((Path(source) / ".claude-plugin/marketplace.json").read_text())
    except (OSError, ValueError):
        return None
    return {"name": data["name"], "versions": {entry["name"]: entry.get("version") for entry in data["plugins"]},
            "local": str(Path(source).resolve())}


def catalog(source):
    found = local_catalog(source)
    if found is not None:
        return found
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
    """Record the registrations in the state and in the registry, as the pin writes it: version 1,
    one row a registration in order, written to marketplaces.json.tmp and renamed over it. A row
    keeps its other fields while its source is the same."""
    state["registrations"] = registrations
    state_path.write_text(json.dumps(state))
    if not state.get("registry_file"):
        return
    path = registry_path()
    try:
        old = {row["name"]: row for row in json.loads(path.read_text())["marketplaces"]}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    rows = []
    for name, source in registrations:
        row = dict(old.get(name, {}))
        if row.get("sourceUri") != source:
            kind = "local" if os.path.isabs(source) else "github" if "/" in source and ":" not in source else "git"
            row = {"name": name, "sourceType": kind, "sourceUri": source,
                   "catalogPath": str(plugins_dir() / "cache" / "marketplaces" / name / "marketplace.json"),
                   "addedAt": now, "updatedAt": now}
        rows.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name(path.name + ".tmp").write_text(json.dumps({"version": 1, "marketplaces": rows}, indent=2) + "\n")
    os.replace(path.with_name(path.name + ".tmp"), path)


def read_json(path, empty):
    return json.loads(path.read_text()) if path.exists() else empty


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")

def write_payload(package, plugin, version, retired):
    manifest = package / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    write_json(manifest, {"name": plugin, "version": version})
    skill = package / "skills/sample/SKILL.md"
    if retired:
        skill.unlink(missing_ok=True)
        if skill.parent.is_dir():
            skill.parent.rmdir()
            skill.parent.parent.rmdir()
    else:
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("Synthetic skill\n")


def install_payload(source, package, plugin, version, retired):
    """Write the installed copy of PLUGIN from SOURCE: a copy of a local catalog's plugin directory,
    else the synthetic payload."""
    found = catalog(source) or {}
    if "local" in found:
        shutil.rmtree(package, ignore_errors=True)
        shutil.copytree(Path(found["local"]) / "plugins" / plugin, package)
    else:
        write_payload(package, plugin, version, retired)


def cache_catalog(source, name):
    """Model the cache of a fetched Git-backed catalog, not the installed payloads. Of a local
    catalog the pin keeps the catalog file alone."""
    root = plugins_dir() / "cache" / "marketplaces" / name
    root.mkdir(parents=True, exist_ok=True)
    found = catalog(source) or {}
    names = found.get("versions", {})
    if "local" in found:
        entries = [{"name": plugin, "version": version, "source": f"./plugins/{plugin}"} for plugin, version in names.items()]
        write_json(root / "marketplace.json", {"name": name, "plugins": entries})
        return
    if bare(source) == "theorem-labs/verification-skills":
        names = {**dict.fromkeys(("verification", "tasks", "engineering", "dev-infra")), **names}
        for plugin in found.get("removed", []):
            names.pop(plugin, None)
        remote = env.get("FAKE_OMP_TEAM_REMOTE")
        if remote:
            if not (root / ".git").exists():
                subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "fetch", "-q", remote, "HEAD"], check=True)
            subprocess.run(["git", "-C", str(root), "update-ref", "HEAD", "FETCH_HEAD"], check=True)
    entries = []
    for plugin in names:
        version = catalog_version(source, plugin)
        write_payload(root / "plugins" / plugin, plugin, version, plugin in found.get("manifest_only", []))
        entries.append({"name": plugin, "version": version, "source": f"./plugins/{plugin}"})
    if duplicate := found.get("duplicate_entry"):
        entries.extend(entry.copy() for entry in entries[:] if entry["name"] == duplicate)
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
    registrations.append([name, found.get("local", source)])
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
    shutil.rmtree(plugins_dir() / "cache" / "marketplaces" / name, ignore_errors=True)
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
        records = plugins.get(ident, [])
        if not records or (explicit_user and not any(row["scope"] == "user" for row in records)):
            refuse(f'Plugin "{ident}" is not installed')
        if ident in fail.get("uninstall", []):
            refuse(f"Failed to uninstall {ident}: EBUSY: resource busy or locked")
        if ident in fail.get("uninstall_noop", []):
            sys.exit(0)
        remaining = [row for row in records if explicit_user and row["scope"] != "user"]
        if remaining:
            plugins[ident] = remaining
        else:
            del plugins[ident]
        write_json(installed_path, installed)
        lock.setdefault("plugins", {}).pop(plugin, None)
        write_json(lock_path(), lock)
        print(f"\u2714 Uninstalled {ident}")
        sys.exit(0)
    source = registered(name)
    if source is None:
        refuse(f'Marketplace "{name}" not found')
    if plugin in (catalog(source) or {}).get("removed", []):
        refuse(f'Plugin "{plugin}" not found in marketplace "{name}"')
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
    version = catalog_version(source, plugin)
    record = {"scope": "user", "version": version}
    if explicit_user:
        package = plugins_dir() / "cache/plugins" / ident
        install_payload(source, package, plugin, version, plugin in (catalog(source) or {}).get("manifest_only", []))
        record["installPath"] = str(package)
        plugins.setdefault(ident, []).append(record)
    else:
        plugins[ident] = [record]
    write_json(installed_path, installed)
    lock.setdefault("plugins", {})[plugin] = {"version": version, "enabledFeatures": None, "enabled": True}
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
    if plugin in versions:
        version = versions[plugin]
    else:
        source = registered(name)
        if source is None:
            refuse(f'Marketplace "{name}" not found')
        version = catalog_version(source, plugin)
    record["version"] = version
    if explicit_user:
        package = plugins_dir() / "cache/plugins" / ident
        retired = plugin in (catalog(registered(name)) or {}).get("manifest_only", [])
        install_payload(registered(name), package, plugin, version, retired)
        record["installPath"] = str(package)
    installed_path.write_text(json.dumps(installed))
    lock = read_json(lock_path(), {"plugins": {}})
    lock.setdefault("plugins", {}).setdefault(plugin, {})["version"] = version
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


def read_registrations(state_path: Path, registry: Path | None = None) -> list[list[str]]:
    """The registrations, [name, source] each, as the fake reads them: from REGISTRY, Oh My Pi's
    marketplaces.json, when it exists (none when it is not version 1 with a list), else from the
    fake's state at STATE_PATH."""
    if registry is not None and registry.exists():
        try:
            data = json.loads(registry.read_text())
        except ValueError:
            return []
        rows = data.get("marketplaces") if isinstance(data, dict) and data.get("version") == 1 else None
        return [[row["name"], row["sourceUri"]] for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return read_state(state_path)["registrations"]


def write_registry(path: Path, registrations: list[tuple[str, str]], plugins: Path) -> None:
    """Write Oh My Pi's marketplace registry at PATH holding REGISTRATIONS ([(name, source)]) as the
    pin writes it, each catalog file in PLUGINS/cache/marketplaces/<name>/marketplace.json."""
    rows = [{
        "name": name,
        "sourceType": "local" if os.path.isabs(source) else "github" if "/" in source and ":" not in source else "git",
        "sourceUri": source, "catalogPath": str(plugins / "cache/marketplaces" / name / "marketplace.json"),
        "addedAt": "2026-12-01T00:00:00.000Z", "updatedAt": "2026-12-01T00:00:00.000Z",
    } for name, source in registrations]
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps({"version": 1, "marketplaces": rows}, indent=2) + "\n")


def write_installed(path: Path, installed: dict[str, str]) -> None:
    """Write an installed_plugins.json at PATH that holds each ID of INSTALLED ({ID: version}) with
    one record at its version."""
    path.write_text(json.dumps({
        "version": 2,
        "plugins": {ident: [{"scope": "user", "version": version}] for ident, version in installed.items()},
    }))


def read_installed(path: Path) -> dict[str, object]:
    """{ID: the version of its first record} of the installed_plugins.json at PATH."""
    return {ident: records[0]["version"] for ident, records in json.loads(path.read_text())["plugins"].items()}


def ids(name: str, plugins: tuple[str, ...] = TEAM_PLUGINS) -> list[str]:
    """The ID of each of PLUGINS under the catalog NAME."""
    return [f"{plugin}@{name}" for plugin in plugins]


def move_calls(old: str, new: str) -> list[list[str]]:
    """Native command sequence for moving the retained team plugins to a renamed catalog."""
    return [
        ["plugin", "marketplace", "list"],
        ["plugin", "marketplace", "update", old],
        ["plugin", "marketplace", "add", TEAM_SOURCE],
        ["plugin", "marketplace", "list"],
        *(["plugin", "uninstall", ident] for ident in ids(old)),
        *(["plugin", "install", ident] for ident in ids(new)),
        ["plugin", "marketplace", "remove", old],
    ]


def replacement_install_calls(clone: Path) -> list[list[str]]:
    return [
        ["plugin", "marketplace", "add", str(clone)],
        ["plugin", "marketplace", "list"],
        ["plugin", "install", "agent-infra@agent-infra", "--scope=user"],
        ["plugin", "enable", "agent-infra@agent-infra", "--scope=user"],
    ]


# The remote dotfiles-follow clones the replacement's local catalog from (REPLACEMENT_REMOTE).
REPLACEMENT_REMOTE = "https://github.com/theorem-labs/agent-infra.git"
# Paths the catalog clone should leave out, including a sibling in the plugins directory.
OUTSIDE_PATHS = "envoy/outside.txt"
SIBLING_PLUGIN = "plugins/other/SKILL.md"


def publish_agent_infra(remote: Path, version: str | None = "2.0.0", skill: str = "Synthetic skill\n", branch: str = "main") -> str:
    """Publish a catalog, a root README and a sample skill, plus files outside the catalog's
    sparse checkout. Return the commit. A new remote starts on main and serves partial clones.
    For an existing remote, check out BRANCH before publishing."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(remote.parent), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(remote), *args], env=env, check=True, capture_output=True, text=True).stdout

    if not remote.exists():
        remote.mkdir(parents=True)
        _ = git("init", "-q", "-b", "main")
        _ = git("config", "uploadpack.allowFilter", "true")
        _ = git("config", "uploadpack.allowAnySHA1InWant", "true")
    elif git("symbolic-ref", "--short", "HEAD").strip() != branch:
        exists = subprocess.run(["git", "-C", str(remote), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                                env=env, capture_output=True).returncode == 0
        _ = git("checkout", "-q", *([branch] if exists else ["-b", branch]))
    stamp = {} if version is None else {"version": version}
    files = {
        "README.md": "Synthetic agent-infra repository\n",
        ".claude-plugin/marketplace.json": json.dumps({"name": "agent-infra", "plugins": [
            {"name": "agent-infra", **stamp, "source": "./plugins/agent-infra"}]}),
        "plugins/agent-infra/.claude-plugin/plugin.json": json.dumps({"name": "agent-infra", **stamp}),
        "plugins/agent-infra/skills/sample/SKILL.md": skill,
        OUTSIDE_PATHS: f"outside the catalog at {version} with {skill}",
        SIBLING_PLUGIN: "A different plugin\n",
    }
    for path, text in files.items():
        (remote / path).parent.mkdir(parents=True, exist_ok=True)
        _ = (remote / path).write_text(text)
    _ = git("add", "-A")
    _ = git("commit", "-q", "--allow-empty", "-m", f"agent-infra {version}")
    return git("rev-parse", "HEAD").strip()


def agent_infra_env(remote: Path, data: Path, env: Mapping[str, str]) -> dict[str, str]:
    """The entries to add to ENV so that Git fetches REPLACEMENT_REMOTE from REMOTE and
    dotfiles-follow keeps the replacement's clone in DATA ($XDG_DATA_HOME)."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    return {
        "GIT_CONFIG_COUNT": str(count + 1),
        f"GIT_CONFIG_KEY_{count}": f"url.file://{remote}.insteadOf",
        f"GIT_CONFIG_VALUE_{count}": REPLACEMENT_REMOTE,
        "XDG_DATA_HOME": str(data),
    }
