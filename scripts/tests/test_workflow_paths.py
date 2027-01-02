"""Each path filter in .github/workflows/ names every file its workflow reads.

A workflow whose trigger has a `paths` filter runs only for a change to a file the filter matches.
The repository requires no status check, so a file the filter misses lets a change to it merge with
that workflow never run. INPUTS lists, for each filtered workflow, the files its steps and tests
read, including the configuration files bun, pytest and uv look for and did not find; for
skills-check, omp-extensions-test and omp-plugins-install they were measured with strace on
2027-01-02 (dispatch://INFRA-10581). A file that a SKILL.md links outside the skills is read from the
skills themselves, so a new link needs no edit here. scripts-tests and shims-tests have no filter:
test_omp_pin_named_install.py reads every tracked file, and tests run the scripts and shims from a
copy of the whole checkout.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import cast

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
SKILLS = "plugins/sjawhar/skills"
CHECK_SKILL = REPO / SKILLS / "writing-agent-skills" / "scripts" / "check_skill.py"
# pytest and uv look for these in the checkout root and each directory down to the skills.
PYTHON_CONFIG = ("conftest.py", "__init__.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
                 "pyproject.toml", "tox.ini", "setup.cfg", "setup.py", "uv.toml", ".python-version", ".python-versions")
# bun looks for these above the directory it runs in.
BUN_PARENTS = ("package.json", "omp/package.json")

INPUTS: dict[str, list[str]] = {
    "skills-check.yml": [
        f"{SKILLS}/sdd/SKILL.md",
        f"{SKILLS}/writing-agent-skills/scripts/check_skill.py",
        f"{SKILLS}/writing-agent-skills/scripts/check_skill.py.lock",
        f"{SKILLS}/reflect/scripts/test_reflect_scripts.py",
        "mise.toml",
        ".github/actions/pytest-guarded/action.yml",
        ".github/actions/pytest-guarded/pytest_collected_ids.py",
        "scripts/pytest-expected-skips",
        ".github/workflows/skills-check.yml",
        *(f"{directory}{name}" for directory in ("", "plugins/", "plugins/sjawhar/") for name in PYTHON_CONFIG),
    ],
    "omp-extensions-test.yml": [
        "omp/extensions/session-env.ts",
        "omp/extensions/__tests__/session-env.test.ts",
        "omp/extensions/__tests__/bunfig.toml",
        "omp/config.yml",
        "omp/plugins/package.json",
        "mise.toml",
        ".bashrc",
        "scripts/agent-session",
        "scripts/gh-agent-config",
        "scripts/tmux-attention",
        f"{SKILLS}/sdd/SKILL.md",
        "agent-secrets/broker-url.sh",
        "agent-secrets/broker.env",
        "bunfig.toml",
        *BUN_PARENTS,
        ".github/workflows/omp-extensions-test.yml",
    ],
    "omp-plugins-install.yml": [
        "omp/plugins/package.json",
        "omp/plugins/bun.lock",
        "omp/plugins/omp-plugins.lock.json",
        "omp/plugins/.npmrc",
        "omp/plugins/bunfig.toml",
        "omp/plugins/patches/a.patch",
        *BUN_PARENTS,
        ".github/workflows/omp-plugins-install.yml",
    ],
    # The dry pass also reads the pin files and .github/CODEOWNERS, and its filter leaves them out:
    # test_plugin_pins_follow.py runs the same pass on copies of them in scripts-tests, which runs for
    # every pull request, and omp-plugins-install installs the pins.
    "plugin-pins-follow.yml": [
        "scripts/plugin-pins-follow",
        ".github/workflows/plugin-pins-follow.yml",
    ],
    "envoy-typecheck.yml": [
        "envoy/index.ts",
        "envoy/package.json",
        "envoy/package-lock.json",
        "envoy/tsconfig.json",
        ".github/workflows/envoy-typecheck.yml",
    ],
}
UNRELATED = ("README.md", "AGENTS.md", "voxtype/config.toml")
FILTERED_EVENTS = ("push", "pull_request")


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


def filters(workflow: str) -> dict[str, list[str] | None]:
    """Each push or pull_request trigger of the workflow and its paths (None: no filter)."""
    yq = shutil.which("yq")
    assert yq, "yq is not on PATH: mise.toml pins it"
    out = subprocess.run([yq, "-o=json", ".on", str(WORKFLOWS / workflow)], capture_output=True, text=True, check=True)
    on = cast(object, json.loads(out.stdout))
    assert isinstance(on, dict), f"{workflow}: `on` is not a mapping"
    found: dict[str, list[str] | None] = {}
    for event, spec in cast(dict[str, object], on).items():
        if event not in FILTERED_EVENTS:
            continue
        spec = cast(dict[str, object], spec or {})
        assert "paths-ignore" not in spec, f"{workflow}: {event} has paths-ignore, which this test does not read"
        found[event] = cast("list[str] | None", spec.get("paths"))
    return found


def skill_links() -> list[str]:
    """Each file outside the skills that check_skill.py resolves for a link in a SKILL.md, from the
    checkout root: the check fails when one is gone. The skills-check workflow checks every skill but
    skill-creator."""
    tree = ast.parse(CHECK_SKILL.read_text(encoding="utf-8"))
    link_re = next(re.compile(cast(str, ast.literal_eval(node.value.args[0]))) for node in tree.body
                   if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                   and any(isinstance(target, ast.Name) and target.id == "LINK_RE" for target in node.targets))
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True).stdout.splitlines()
    found: set[str] = set()
    for skill_md in sorted((REPO / SKILLS).glob("*/SKILL.md")):
        if skill_md.parent.name == "skill-creator":
            continue
        for match in link_re.finditer(skill_md.read_text(encoding="utf-8")):
            target = match.group(1) or match.group(2)
            if re.match(r"^[a-z]+://|^mailto:|^~|^/", target) or re.search(r"[<>*{}]", target):
                continue
            for base in (skill_md.parent, REPO):
                for path in {os.path.normpath(base / target), os.path.realpath(base / target)}:
                    rel = os.path.relpath(path, REPO)
                    if not os.path.exists(path) or rel.startswith(("..", f"{SKILLS}/")):
                        continue
                    if os.path.isdir(path):
                        found.update(name for name in tracked if name.startswith(f"{rel}/"))
                    else:
                        found.add(rel)
    return sorted(found)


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

    def test_every_filtered_workflow_lists_its_inputs_here(self) -> None:
        filtered = sorted(path.name for path in WORKFLOWS.glob("*.yml")
                          if any(paths is not None for paths in filters(path.name).values()))
        self.assertEqual(filtered, sorted(INPUTS), "a workflow with a paths filter needs its inputs in INPUTS")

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
        for workflow, inputs in sorted(INPUTS.items()):
            with self.subTest(workflow=workflow):
                found = filters(workflow)
                self.assertIn("pull_request", found, f"{workflow} has no pull_request trigger")
                missed = sorted((event, path) for event, paths in found.items() if paths is not None
                                for path in inputs if not starts(paths, path))
                self.assertEqual(missed, [], f"{workflow} does not start for a change to a file it reads")

    def test_a_change_to_each_file_a_skill_links_starts_skills_check(self) -> None:
        links = skill_links()
        self.assertTrue(links, "no SKILL.md links a file outside the skills, so this test saw nothing: UNKNOWN")
        paths = filters("skills-check.yml")["pull_request"]
        missed = [path for path in links if not starts(paths, path)]
        self.assertEqual(missed, [], "skills-check does not start for a change to a file a skill links")
