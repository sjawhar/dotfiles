"""Each path filter in .github/workflows/ names every file its workflow reads.

A workflow whose trigger has a `paths` filter runs only for a change to a file the filter matches.
The repository requires no status check, so a file the filter misses lets a change to it merge with
that workflow never run. The test finds most of a workflow's inputs in the workflow itself
(derived_inputs), so a step that starts to read another file needs no edit here:
- each tracked file that a step's `run`, `with` or `working-directory` names, from the checkout root
  or the step's working directory, and each tracked file under a directory one names (the directory
  the guarded pytest step runs on, bun test's directory, npm's working directory);
- the files of each local action the workflow uses (`uses: ./...`), and the files its steps name;
  its run scripts run here with the inputs the caller gives (action_names), so a branch that an
  input turns off (the pytest action's shards) adds nothing;
- each tracked path that a Python script a step names holds as a whole string: the files
  scripts/plugin-pins-follow opens;
- for a directory a step names that holds a package.json, each workspace above it or at it that
  npm or bun reads: that root's configuration and lock files, and each member's package.json;
- for the pytest-guarded action, each file pytest collects from its directory and each file of the
  checkout that pytest imports while it collects, from that collection, run here as the action runs it;
- for a step that runs check_skill.py, each file of each skill directory the step passes to it (the
  step's script runs here with uv replaced by a shell function that prints its arguments), and each
  path that a SKILL.md there links, which check_skill.py fails on when it is gone;
- the target of each symbolic link among those files, and the .gitattributes of each directory above
  an input, which the checkout applies to it.
INPUTS lists by hand what no step names: the configuration files bun, npm, pytest and uv look for
and did not find, and the files a test reads by itself. They were measured with strace on
2027-01-02 (dispatch://INFRA-10581). EVENTS lists the events each filtered workflow starts for:
a trigger that is deleted stops the workflow as surely as a path the filter misses. scripts-tests
and shims-tests have no filter: test_omp_pin_named_install.py reads every tracked file, and tests
run the scripts and shims from a copy of the whole checkout.
"""

from __future__ import annotations

import ast
import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from typing import cast

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = ".github/workflows"
SKILLS = "plugins/sjawhar/skills"
CHECK_SKILL = f"{SKILLS}/writing-agent-skills/scripts/check_skill.py"
PYTEST_ACTION = "./.github/actions/pytest-guarded"
# pytest and uv look for these in the checkout root and each directory down to the skills.
PYTHON_CONFIG = ("conftest.py", "__init__.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
                 "pyproject.toml", "tox.ini", "setup.cfg", "setup.py", "uv.toml", ".python-version", ".python-versions")
# bun test reads these above the test directories when they exist: its configuration, the TypeScript configuration its
# resolver reads (jsconfig.json where a directory has no tsconfig.json), and the .env files whose variables the tests
# see (NODE_ENV is test, so not .env.local).
BUN_TEST_CONFIG = ("bunfig.toml", "package.json", "omp/package.json", "tsconfig.json", "jsconfig.json",
                   "omp/tsconfig.json", "omp/jsconfig.json", ".env", ".env.test", ".env.test.local")
# bun install in omp/plugins/ reads these when they exist: its configuration and patches there, and a package.json
# above it, which can make a workspace root, with that root's bun.lock. Once such a root exists, workspace_reads adds the
# rest of what the install reads of it.
BUN_INSTALL_CONFIG = ("omp/plugins/.npmrc", "omp/plugins/bunfig.toml", "omp/plugins/patches/a.patch",
                      "package.json", "omp/package.json", "omp/bun.lock", "bun.lock")
# npm ci and bun install read these in a workspace root (a package.json with `workspaces`) above the install directory
# or at it, and each member's package.json, where a broken one fails the install (strace and a broken member, bun 1.4.5
# and npm 11, 2027-01-02). bun does so when the install directory is a member; npm also when it is not.
WORKSPACE_ROOT_FILES = ("package.json", ".npmrc", "bunfig.toml", "bun.lock", "package-lock.json",
                        "npm-shrinkwrap.json", "yarn.lock")

# What each filtered workflow reads that no step names. An entry that ends in / stands for each tracked file under it.
INPUTS: dict[str, list[str]] = {
    "skills-check.yml": [f"{directory}{name}" for directory in ("", "plugins/", "plugins/sjawhar/")
                         for name in PYTHON_CONFIG],
    # The tests import the extensions, and session-env.ts reads or runs the rest.
    "omp-extensions-test.yml": [
        "omp/extensions/",
        "omp/config.yml",
        "mise.toml",
        ".bashrc",
        "scripts/agent-session",
        "scripts/gh-agent-config",
        "scripts/tmux-attention",
        f"{SKILLS}/sdd/SKILL.md",
        "agent-secrets/broker-url.sh",
        "agent-secrets/broker.env",
        *BUN_TEST_CONFIG,
    ],
    "omp-rules-test.yml": [*BUN_TEST_CONFIG],
    "omp-plugins-install.yml": [*BUN_INSTALL_CONFIG],
    # The dry pass runs bun install in omp/plugins/.
    "plugin-pins-follow.yml": [*BUN_INSTALL_CONFIG],
    # npm ci in envoy/ reads a package.json above it, and when that names envoy/ as a workspace, that root's lock files
    # and .npmrc.
    "envoy-typecheck.yml": ["package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", ".npmrc"],
}
UNRELATED = ("README.md", "AGENTS.md", "voxtype/config.toml")
# The events each filtered workflow starts for. push starts for main (see the trigger test).
EVENTS: dict[str, set[str]] = {
    "skills-check.yml": {"push", "pull_request"},
    "omp-extensions-test.yml": {"push", "pull_request", "workflow_dispatch"},
    "omp-rules-test.yml": {"push", "pull_request"},
    "omp-plugins-install.yml": {"push", "pull_request", "workflow_dispatch"},
    # Its follow job runs on the schedule; a pull request runs the dry pass.
    "plugin-pins-follow.yml": {"pull_request", "schedule", "workflow_dispatch"},
    "envoy-typecheck.yml": {"push", "pull_request"},
}
# The workflow that runs this test, on every pull request and push to main, so it has no filter.
GUARD_WORKFLOW = "scripts-tests.yml"
FILTERED_EVENTS = ("push", "pull_request")
# A pull_request trigger with no `types` starts for these.
PULL_REQUEST_TYPES = {"opened", "synchronize", "reopened"}
# A name in a step that holds a / or a . counts as a path, so a word that is also a top-level directory does not. A name
# joined to a shell variable or an expression (omp/$version, $RUNNER_TEMP/x) is part of a longer name, so it does not.
NAME_RE = re.compile(r"(?<![\w@./${}-])[\w@./-]+(?![\w@./${}-])")
# A GitHub expression, `${{ ... }}`.
EXPRESSION_RE = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
# A pytest plugin for pytest_reads: it writes each file of the checkout that a module imported during collection came
# from, one a line from the root, to the file WORKFLOW_PATHS_IMPORTED names.
IMPORTS_PLUGIN = '''
import os
import sys


def pytest_collection_finish(session):
    root = os.environ["WORKFLOW_PATHS_ROOT"]
    found = set()
    for module in list(sys.modules.values()):
        name = getattr(module, "__file__", None)
        if name and os.path.abspath(name).startswith(root + os.sep):
            found.add(os.path.relpath(os.path.abspath(name), root))
    with open(os.environ["WORKFLOW_PATHS_IMPORTED"], "w", encoding="utf-8") as out:
        out.write("".join(f"{name}\\n" for name in sorted(found)))
'''
# Runs before a local action's run script in action_names. A DEBUG trap writes each command the script reaches to
# WORKFLOW_PATHS_TRACE and skips it, with status 0 (extdebug), unless it is a test, an assignment, a function call or a
# builtin that only steers the script; functrace carries the trap into functions and command substitutions. With
# WORKFLOW_PATHS_COMMANDS=fail, a command that is not on an absolute path runs instead, and fails, since PATH and the
# working directory are empty, so the script takes the branch for a failed command.
TRACE_PRELUDE = r'''
shopt -s extdebug
set -T
__workflow_paths_trace() {
  local command="$BASH_COMMAND" first="" word words
  printf '%s\n' "$command" >> "$WORKFLOW_PATHS_TRACE"
  read -ra words <<< "$command"
  for word in "${words[@]}"; do
    [[ $word =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]] || { first="$word"; break; }
  done
  case "$first" in
    "" | "[[" | "[" | test | "(("* | for | case | select | local | declare | export | set | shift | return | exit \
      | true | false | ":") return 0 ;;
  esac
  declare -F -- "$first" > /dev/null && return 0
  [[ $first != /* && $WORKFLOW_PATHS_COMMANDS == fail ]] && return 0
  return 1
}
trap __workflow_paths_trace DEBUG
'''

Step = dict[str, object]


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """GitHub's filter pattern as a regular expression: `*` matches within one path segment and `**`
    across segments (`**/` also matches no directory). It refuses ?, +, [ and \\, whose GitHub meaning
    this test does not model."""
    if re.search(r"[?+\[\\]", pattern):
        raise ValueError(f"{pattern}: the test models only * and **")
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def starts(patterns: list[str] | None, path: str) -> bool:
    """Whether a change to path alone starts the trigger: with no filter, every change does;
    otherwise the last pattern that matches decides, and a `!` pattern excludes."""
    if patterns is None:
        return True
    started = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        if pattern_regex(pattern[1:] if negated else pattern).fullmatch(path):
            started = not negated
    return started


@functools.cache
def load(path: str) -> dict[str, object]:
    """A workflow or action file of the checkout, as JSON."""
    yq = shutil.which("yq")
    assert yq, "yq is not on PATH: mise.toml pins it"
    out = subprocess.run([yq, "-o=json", ".", str(REPO / path)], capture_output=True, text=True, check=True)
    document = cast(object, json.loads(out.stdout))
    assert isinstance(document, dict), f"{path} is not a mapping"
    return cast(dict[str, object], document)


def workflow_files() -> list[str]:
    """The name of each workflow file: GitHub reads both extensions."""
    return sorted(path.name for path in (REPO / WORKFLOWS).iterdir() if path.suffix in (".yml", ".yaml"))


def events(workflow: str) -> set[str]:
    """Each event the workflow starts for."""
    on = load(f"{WORKFLOWS}/{workflow}").get("on")
    assert isinstance(on, dict), f"{workflow}: `on` is not a mapping"
    return set(cast(dict[str, object], on))


def triggers(workflow: str) -> dict[str, dict[str, object]]:
    """Each push or pull_request trigger of the workflow, as the workflow file writes it."""
    on = load(f"{WORKFLOWS}/{workflow}").get("on")
    assert isinstance(on, dict), f"{workflow}: `on` is not a mapping"
    return {event: cast(dict[str, object], spec or {}) for event, spec in cast(dict[str, object], on).items()
            if event in FILTERED_EVENTS}


def filters(workflow: str) -> dict[str, list[str] | None]:
    """Each push or pull_request trigger of the workflow and its paths (None: no filter)."""
    found: dict[str, list[str] | None] = {}
    for event, spec in triggers(workflow).items():
        assert "paths-ignore" not in spec, f"{workflow}: {event} has paths-ignore, which this test does not read"
        found[event] = cast("list[str] | None", spec.get("paths"))
    return found


def steps_of(path: str) -> list[Step]:
    """The steps of every job of a workflow, or of a composite action."""
    document = load(path)
    if "jobs" in document:
        jobs = cast(dict[str, dict[str, object]], document["jobs"])
        return [step for job in jobs.values() for step in cast("list[Step]", job.get("steps") or [])]
    return cast("list[Step]", cast(dict[str, object], document.get("runs") or {}).get("steps") or [])


@functools.cache
def tracked() -> frozenset[str]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True).stdout
    return frozenset(out.splitlines())


@functools.cache
def symbolic_links() -> frozenset[str]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "--stage"], capture_output=True, text=True,
                         check=True).stdout
    return frozenset(name for mode, _, name in (line.partition("\t") for line in out.splitlines())
                     if mode.startswith("120000 "))


def inside_checkout(rel: str) -> bool:
    """Whether rel, a normalised path from the checkout root, is in the checkout."""
    return rel not in ("", ".", "..") and not rel.startswith("../") and not rel.startswith("/")


def expand(path: str) -> set[str]:
    """path when it is a tracked file, or each tracked file under it when it is a directory, with what each symbolic
    link among them points at, which a tool reads through the link."""
    path = os.path.normpath(path)
    if not inside_checkout(path):
        return set()
    files = {name for name in tracked() if name == path or name.startswith(f"{path}/")}
    for link in sorted(files & symbolic_links()):
        target = os.path.relpath(os.path.realpath(REPO / link), REPO)
        if inside_checkout(target):
            files.update(name for name in tracked() if name == target or name.startswith(f"{target}/"))
    return files


def step_names(steps: list[Step]) -> set[str]:
    """Each tracked file or directory that a step's run, with or working-directory names, from the checkout root or
    from the step's working directory."""
    found: set[str] = set()
    for step in steps:
        directory = str(step.get("working-directory") or "")
        texts = [str(step.get("run") or ""), *map(str, cast(dict[str, object], step.get("with") or {}).values())]
        candidates: set[str] = {directory} if directory else set()
        for text in texts:
            for name in cast(list[str], NAME_RE.findall(text)):
                if "/" in name or "." in name:
                    candidates.update(os.path.join(base, name) for base in {"", directory})
        found.update(path for path in map(os.path.normpath, candidates) if expand(path))
    return found


def with_inputs(text: str, values: dict[str, str]) -> str:
    """text with each `${{ inputs.<name> }}` replaced by that input's value, as GitHub does before a step runs, and each
    other expression by a word that is not empty."""
    def value(match: re.Match[str]) -> str:
        name = re.fullmatch(r"inputs\.([\w-]+)", match.group(1))
        return values.get(name.group(1), "") if name else "expression"
    return EXPRESSION_RE.sub(value, text)


def reached_commands(run: str, env: dict[str, str]) -> list[str]:
    """Each command the bash script run reaches with env, under TRACE_PRELUDE: once with each command it reaches
    succeeding and once with each failing, in an empty directory with an empty PATH, so no command runs."""
    bash = shutil.which("bash")
    assert bash, "bash is not on PATH"
    commands: list[str] = []
    for mode in ("succeed", "fail"):
        with tempfile.TemporaryDirectory() as tmp:
            trace, work = Path(tmp, "trace"), Path(tmp, "work")
            work.mkdir()
            variables = {**env, "PATH": "/nonexistent", "HOME": str(work), "RUNNER_TEMP": str(work),
                         "WORKFLOW_PATHS_TRACE": str(trace), "WORKFLOW_PATHS_COMMANDS": mode}
            try:
                _ = subprocess.run([bash, "-c", TRACE_PRELUDE + run], cwd=work, env=variables, capture_output=True,
                                   text=True, check=False, timeout=30)
            except subprocess.TimeoutExpired:
                pass
            if trace.exists():
                commands += trace.read_text(encoding="utf-8", errors="replace").splitlines()
    return commands


def action_names(path: str, steps: list[Step], given: dict[str, str]) -> set[str]:
    """step_names for the steps of the local action at path, with each run script cut down to the commands it reaches
    (reached_commands) with the inputs the caller gives and the defaults of the rest."""
    declared = cast(dict[str, dict[str, object]], load(path).get("inputs") or {})
    values = {name: str(spec.get("default") or "") for name, spec in declared.items()} | given
    found = step_names([{key: value for key, value in step.items() if key != "run"} for step in steps])
    for step in steps:
        run = step.get("run")
        if not isinstance(run, str):
            continue
        env = {name: with_inputs(str(text), values) for name, text in cast(dict[str, object], step.get("env") or {}).items()}
        commands = reached_commands(with_inputs(run, values), env)
        found |= step_names([{"run": "\n".join(commands), "working-directory": step.get("working-directory") or ""}])
    return found


def script_paths(path: str) -> set[str]:
    """Each tracked path that the Python script at path holds as a whole string, the way a script names a file it
    opens from the checkout root."""
    text = (REPO / path).read_text(encoding="utf-8", errors="replace")
    if not (path.endswith(".py") or re.match(r"#!.*python", text)):
        return set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    return {node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in tracked()}


@functools.cache
def manifests() -> dict[str, object]:
    """Each tracked package.json and its contents (an empty mapping where it is not JSON)."""
    found: dict[str, object] = {}
    for name in sorted(tracked()):
        if PurePosixPath(name).name == "package.json" and (REPO / name).is_file():
            try:
                found[name] = cast(object, json.loads((REPO / name).read_text(encoding="utf-8")))
            except ValueError:
                found[name] = {}
    return found


def workspace_patterns(manifest: object) -> list[str]:
    """The member patterns of a package.json's `workspaces`: a list, or a mapping whose `packages` is one."""
    workspaces = cast(dict[str, object], manifest).get("workspaces") if isinstance(manifest, dict) else None
    if isinstance(workspaces, dict):
        workspaces = cast(dict[str, object], workspaces).get("packages")
    return [str(pattern) for pattern in cast(list[object], workspaces)] if isinstance(workspaces, list) else []


def workspace_reads(directory: str, packages: dict[str, object]) -> set[str]:
    """What npm or bun run in directory reads of each workspace root at it or above it: the root's WORKSPACE_ROOT_FILES
    and the package.json of each member its patterns match. A * matches across a / here (fnmatch), which can only add
    members. packages maps each package.json to its contents."""
    found: set[str] = set()
    for root in [directory, *map(str, PurePosixPath(directory).parents)]:
        prefix = "" if root == "." else f"{root}/"
        patterns = [pattern.removeprefix("./").rstrip("/")
                    for pattern in workspace_patterns(packages.get(f"{prefix}package.json")) if not pattern.startswith("!")]
        if not patterns:
            continue
        found.update(f"{prefix}{name}" for name in WORKSPACE_ROOT_FILES)
        found.update(path for path in packages if path.startswith(prefix) and path.endswith("/package.json")
                     and any(fnmatch.fnmatchcase(path.removeprefix(prefix).removesuffix("/package.json"), pattern)
                             for pattern in patterns))
    return found


def pytest_dirs(steps: list[Step]) -> list[str]:
    """The test directory of each step that runs the pytest-guarded action."""
    return [str(cast(dict[str, object], step.get("with") or {}).get("tests")) for step in steps
            if step.get("uses") == PYTEST_ACTION]


@functools.cache
def pytest_reads(directory: str) -> frozenset[str]:
    """Each file pytest collects from directory, run as the pytest-guarded action runs it (its `--collected-files`
    list), and each file of the checkout that pytest imports while it collects: conftest.py and __init__.py files, and
    the modules the test files import."""
    with tempfile.TemporaryDirectory() as tmp:
        _ = Path(tmp, "workflow_paths_imports.py").write_text(IMPORTS_PLUGIN, encoding="utf-8")
        collected, imported = Path(tmp, "collected.txt"), Path(tmp, "imported.txt")
        action = REPO / PYTEST_ACTION
        env = {**os.environ, "PYTHONPATH": f"{action}{os.pathsep}{tmp}", "PYTHONDONTWRITEBYTECODE": "1",
               "WORKFLOW_PATHS_ROOT": str(REPO), "WORKFLOW_PATHS_IMPORTED": str(imported)}
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "pytest_collected_ids",
                   "-p", "workflow_paths_imports", "--collect-only", "-q", f"--collected-files={collected}", directory]
        proc = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"pytest could not collect {directory}: exit {proc.returncode}\n{proc.stdout[-3000:]}"
        files = {*collected.read_text(encoding="utf-8").splitlines(), *imported.read_text(encoding="utf-8").splitlines()}
    outside = sorted(name for name in files if not (REPO / name).is_file())
    assert not outside, f"pytest named files that are not in the checkout: {outside}"
    return frozenset(files)


def check_skill_dirs(steps: list[Step]) -> list[str]:
    """Each directory that a step passes to check_skill.py: the step's script runs here, with uv replaced by a shell
    function that prints its arguments."""
    found: list[str] = []
    for step in steps:
        run = step.get("run")
        if not isinstance(run, str) or CHECK_SKILL not in run:
            continue
        script = 'uv() { printf "%s\\n" "$@"; }\n' + run
        out = subprocess.run(["bash", "-c", script], cwd=REPO, capture_output=True, text=True, check=True).stdout
        found.extend(os.path.normpath(arg) for arg in out.splitlines() if (REPO / arg).is_dir())
    return found


def skill_body(text: str) -> str:
    """SKILL.md without its frontmatter, as check_skill.py splits it: the check reads links in the body."""
    end = text.find("\n---", 4) if text.startswith("---\n") else -1
    return text[end + 4:] if end != -1 else text


def skill_inputs(skill_dirs: list[str]) -> set[str]:
    """What check_skill.py reads for each skill directory: each file in it (it walks the directory and reads each
    markdown file), and each path its SKILL.md links, which it resolves from the skill and the checkout root and fails
    on when it is gone."""
    tree = ast.parse((REPO / CHECK_SKILL).read_text(encoding="utf-8"))
    link_re = next(re.compile(cast(str, ast.literal_eval(node.value.args[0]))) for node in tree.body
                   if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                   and any(isinstance(target, ast.Name) and target.id == "LINK_RE" for target in node.targets))
    found: set[str] = set()
    for skill in skill_dirs:
        found |= expand(skill)
        for match in link_re.finditer(skill_body((REPO / skill / "SKILL.md").read_text(encoding="utf-8"))):
            target = match.group(1) or match.group(2)
            if re.match(r"^[a-z]+://|^mailto:|^~|^/", target) or re.search(r"[<>*{}]", target):
                continue
            for base in (REPO / skill, REPO):
                for path in {os.path.normpath(base / target), os.path.realpath(base / target)}:
                    found |= expand(os.path.relpath(path, REPO))
    return found


@functools.cache
def derived_inputs(workflow: str) -> frozenset[str]:
    """The files the workflow's steps read, as the module docstring lists them."""
    found: set[str] = set()
    # Each workflow or local action file, with the inputs its caller gives (None for the workflow).
    pending: list[tuple[str, dict[str, str] | None]] = [(f"{WORKFLOWS}/{workflow}", None)]
    seen: set[str] = set()
    while pending:
        path, given = pending.pop()
        key = f"{path} {json.dumps(given, sort_keys=True)}"
        if key in seen:
            continue
        seen.add(key)
        found.add(path)
        steps = steps_of(path)
        names = step_names(steps) if given is None else action_names(path, steps, given)
        for name in names:
            found |= expand(name)
            if name in tracked():
                found |= script_paths(name)
            if f"{name}/package.json" in manifests():
                found |= workspace_reads(name, manifests())
        for step in steps:
            uses = str(step.get("uses") or "")
            if uses.startswith("./"):
                action = os.path.normpath(uses)
                found |= expand(action)
                inputs = {name: with_inputs(str(value), {})
                          for name, value in cast(dict[str, object], step.get("with") or {}).items()}
                pending.extend((name, inputs) for name in (f"{action}/action.yml", f"{action}/action.yaml")
                               if name in tracked())
        for directory in pytest_dirs(steps):
            found |= pytest_reads(directory)
        found |= skill_inputs(check_skill_dirs(steps))
    return frozenset(found)


def expected_inputs(workflow: str) -> set[str]:
    """derived_inputs and INPUTS' entries for the workflow."""
    listed = {name for entry in INPUTS[workflow] for name in (expand(entry) if entry.endswith("/") else {entry})}
    return listed | derived_inputs(workflow)


def attributes(inputs: set[str] | list[str]) -> list[str]:
    """The .gitattributes of each directory above each input: the checkout applies it to the input
    (line endings, encoding). GitHub reads a workflow file from the commit, not the checkout."""
    found: set[str] = set()
    for path in inputs:
        if path.startswith(f"{WORKFLOWS}/"):
            continue
        found.update(str(directory / ".gitattributes") for directory in PurePosixPath(path).parents)
    return sorted(name.removeprefix("./") for name in found)


def missed(workflow: str, patterns: dict[str, list[str] | None]) -> list[tuple[str, str]]:
    """Each (event, input) whose change does not start that filtered trigger of the workflow."""
    inputs = expected_inputs(workflow)
    return sorted((event, path) for event, paths in patterns.items() if paths is not None
                  for path in sorted(inputs | set(attributes(inputs))) if not starts(paths, path))


class WorkflowPaths(unittest.TestCase):
    def test_the_matcher_reads_patterns_as_github_does(self) -> None:
        self.assertTrue(starts(["docs/**"], "docs/a/b.md"))
        self.assertFalse(starts(["docs/*"], "docs/a/b.md"))
        self.assertTrue(starts(["plugins/*"], "plugins/AGENTS.md"))
        self.assertFalse(starts(["plugins/*"], "plugins/sjawhar/x"))
        self.assertTrue(starts(["**/README.md"], "README.md") and starts(["**/README.md"], "a/b/README.md"))
        self.assertFalse(starts(["mise.toml"], "x/mise.toml"))
        self.assertFalse(starts(["docs/**", "!docs/*.md"], "docs/a.md"))
        self.assertTrue(starts(["docs/**", "!docs/*.md"], "docs/a.txt"))
        self.assertTrue(starts(None, "anything"))
        with self.assertRaises(ValueError):
            _ = starts([".?pytest.ini"], "pytest.ini")

    def test_the_input_helpers_find_what_the_steps_name(self) -> None:
        self.assertEqual(attributes(["a/b/c.txt", ".github/workflows/x.yml"]),
                         [".gitattributes", "a/.gitattributes", "a/b/.gitattributes"])
        self.assertEqual(skill_body("---\ndescription: see [x](a.md)\n---\nbody [y](b.md)\n"), "\nbody [y](b.md)\n")
        self.assertTrue(all(map(inside_checkout, ["..x", "scripts/x", f"{SKILLS}/a"])))
        self.assertFalse(any(map(inside_checkout, ["..", "../x", ".", "", "/etc/passwd"])))
        self.assertEqual(expand("omp/plugins"), {name for name in tracked() if name.startswith("omp/plugins/")})
        self.assertEqual(expand("../etc") | expand(".") | expand("omp/plugin"), set())
        steps: list[Step] = [
            {"run": 'python3 -c \'open("mise.toml")\'\ncd ./omp/plugins/ && jq . no-such.json scripts x omp/$v "$D/omp"'},
            {"working-directory": "envoy", "run": "npm ci", "with": {"cache": "envoy/package-lock.json"}},
        ]
        self.assertEqual(step_names(steps), {"mise.toml", "omp/plugins", "envoy", "envoy/package-lock.json"})
        self.assertLessEqual({".github/CODEOWNERS", ".claude/settings.json"}, script_paths("scripts/plugin-pins-follow"))
        self.assertEqual(with_inputs("a ${{ inputs.shard }} ${{ github.job }} b${{inputs.none}}", {"shard": "2"}),
                         "a 2 expression b")

    def test_a_workspace_root_adds_its_files_and_its_members(self) -> None:
        members = {"omp/plugins/package.json", "tools/package.json"}
        packages: dict[str, object] = {"package.json": {"workspaces": ["omp/plugins", "./tools/"]},
                                       "envoy/package.json": {}, **{name: {} for name in members}}
        self.assertEqual(workspace_reads("omp/plugins", packages), {*WORKSPACE_ROOT_FILES, *members})
        # npm reads them in a directory that is not a member, too.
        self.assertEqual(workspace_reads("envoy", packages), {*WORKSPACE_ROOT_FILES, *members})
        nested: dict[str, object] = {"omp/package.json": {"workspaces": {"packages": ["*"]}}, "omp/plugins/package.json": {},
                                     "omp/x/package.json": {}, "y/package.json": {}}
        self.assertEqual(workspace_reads("omp/plugins", nested),
                         {*(f"omp/{name}" for name in WORKSPACE_ROOT_FILES), "omp/plugins/package.json", "omp/x/package.json"})
        self.assertEqual(workspace_reads("omp/plugins", {"package.json": {"name": "x"}, "omp/plugins/package.json": {}}),
                         set())

    def test_an_action_input_the_caller_leaves_out_turns_off_what_it_guards(self) -> None:
        run = "\n".join(['if ! probe; then scripts/after-a-failure; fi', "probe || exit 1", "scripts/after-a-success",
                         '[[ -n "$SHARD" ]] && scripts/only-with-a-shard', '[[ -n "$SHARD" ]] || scripts/only-without'])
        reached = "\n".join(reached_commands(run, {"SHARD": ""}))
        for name in ("scripts/after-a-failure", "scripts/after-a-success", "scripts/only-without"):
            self.assertIn(name, reached)
        self.assertNotIn("scripts/only-with-a-shard", reached)
        action = f"{PYTEST_ACTION.removeprefix('./')}/action.yml"
        plain = action_names(action, steps_of(action), {"tests": "scripts/tests"})
        sharded = action_names(action, steps_of(action), {"tests": "scripts/tests", "shard": "expression",
                                                          "shards": "expression"})
        self.assertEqual(({"scripts/pytest-expected-skips", "scripts/pytest-shard"} & plain,
                          {"scripts/pytest-expected-skips", "scripts/pytest-shard"} & sharded),
                         ({"scripts/pytest-expected-skips"}, {"scripts/pytest-shard"}))

    def test_each_derivation_finds_what_its_step_runs(self) -> None:
        """A derivation that finds nothing lets any filter pass, so each one must find files here."""
        steps = steps_of(f"{WORKFLOWS}/skills-check.yml")
        directories = pytest_dirs(steps)
        self.assertTrue(directories, "skills-check runs no guarded pytest step: UNKNOWN")
        for directory in directories:
            self.assertTrue(any(name.startswith(f"{directory}/") for name in pytest_reads(directory)),
                            f"pytest collects no test file in {directory}: UNKNOWN")
        skills = check_skill_dirs(steps)
        self.assertTrue(skills, "the check_skill.py step passes no skill directory: UNKNOWN")
        self.assertTrue(all(os.path.isfile(REPO / skill / "SKILL.md") for skill in skills), skills)

    def test_a_filter_that_leaves_out_a_file_pytest_reads_misses_an_input(self) -> None:
        paths = filters("skills-check.yml")["pull_request"]
        assert paths is not None
        for directory in pytest_dirs(steps_of(f"{WORKFLOWS}/skills-check.yml")):
            for name in sorted(pytest_reads(directory)):
                with self.subTest(name=name):
                    self.assertIn(("pull_request", name), missed("skills-check.yml", {"pull_request": [*paths, f"!{name}"]}))

    def test_every_filtered_workflow_lists_its_inputs_and_events_here(self) -> None:
        filtered = sorted(name for name in workflow_files() if any(paths is not None for paths in filters(name).values()))
        self.assertEqual(filtered, sorted(INPUTS), "a workflow with a paths filter needs an entry in INPUTS")
        self.assertEqual(sorted(EVENTS), sorted(INPUTS), "a workflow with a paths filter needs an entry in EVENTS")

    def test_a_filtered_workflow_keeps_its_triggers_and_starts_for_every_pull_request_and_push_to_main(self) -> None:
        """Only `paths` narrows a trigger: `types` keeps the default ones, and push keeps main."""
        for workflow in sorted(INPUTS):
            with self.subTest(workflow=workflow):
                self.assertEqual(events(workflow), EVENTS[workflow], f"{workflow} lost or gained a trigger")
                for event, spec in triggers(workflow).items():
                    allowed = {"paths", "types"} if event == "pull_request" else {"paths", "branches"}
                    self.assertLessEqual(set(spec), allowed, f"{workflow}: {event} has a key this test does not read")
                    types = cast("list[str] | None", spec.get("types"))
                    if types is not None:
                        self.assertLessEqual(PULL_REQUEST_TYPES, set(types), f"{workflow}: {event} skips a kind of change")
                    branches = cast("list[str] | None", spec.get("branches"))
                    if branches is not None:
                        self.assertIn("main", branches, f"{workflow}: {event} does not start for main")

    def test_the_workflow_that_runs_this_test_starts_for_every_change(self) -> None:
        self.assertEqual(filters(GUARD_WORKFLOW), {"push": None, "pull_request": None})
        self.assertLessEqual({"push", "pull_request"}, events(GUARD_WORKFLOW))
        self.assertIn("scripts/tests", pytest_dirs(steps_of(f"{WORKFLOWS}/{GUARD_WORKFLOW}")))
        spec = triggers(GUARD_WORKFLOW)
        self.assertEqual(spec["pull_request"], {}, f"{GUARD_WORKFLOW} skips some pull requests")
        self.assertLessEqual(set(spec["push"]), {"branches"}, f"{GUARD_WORKFLOW} skips some pushes")
        self.assertIn("main", cast("list[str]", spec["push"].get("branches") or ["main"]))

    def test_a_change_to_an_unrelated_file_starts_no_filtered_workflow(self) -> None:
        """A push to main may run the whole workflow; a pull request runs it only for its inputs."""
        for workflow in sorted(INPUTS):
            with self.subTest(workflow=workflow):
                found = filters(workflow)
                self.assertIsNotNone(found.get("pull_request"), f"{workflow} runs for every pull request")
                triggered = sorted((event, path) for event, paths in found.items() if paths is not None
                                   for path in UNRELATED if starts(paths, path))
                self.assertEqual(triggered, [], f"{workflow} starts for a change to a file it does not read")

    def test_a_change_to_each_input_starts_its_workflow(self) -> None:
        for workflow in sorted(INPUTS):
            with self.subTest(workflow=workflow):
                found = filters(workflow)
                self.assertIn("pull_request", found, f"{workflow} has no pull_request trigger")
                self.assertEqual(missed(workflow, found), [], f"{workflow} does not start for a change to a file it reads")
