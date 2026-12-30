"""Checks of the brief that brief-parts.sh builds from Legion's role parts and the skill's mechanics."""

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("brief-parts.sh")
APPROVE = " <!-- review_on_github: approve -->"
COMMENT = " <!-- review_on_github: comment -->"
TYPED_TASK = " <!-- task_by_command: no -->"
TASK_BY_COMMAND = " <!-- task_by_command: yes -->"
LEGION_COMMIT = "a" * 40
LEGION_REPO = "cybermonklabs/legion"
ROLES_PATH = "packages/daemon/internal/prompts/roles"
MECHANICS = SCRIPT.parent.parent / "assets" / "interactive.md"
ServeLegion = Callable[..., subprocess.CompletedProcess[str]]


def run(tmp_path: Path, mode: str, text: str) -> subprocess.CompletedProcess[str]:
    part = tmp_path / "part.md"
    _ = part.write_text(text, encoding="utf-8")
    return subprocess.run(["bash", str(SCRIPT), mode, str(part)], capture_output=True, encoding="utf-8")


def cut(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    return run(tmp_path, "--cut", text)


def whole(above: str) -> str:
    return f"# Reviewer\n\n## Principles\n\n{above}\n## Working with Legion\n\n- daemon step\n"


TYPED_TASK_LINE = "- Follow the task’s completion instructions. Call `handoff_complete` with your handoff."
TASK_BY_COMMAND_LINE = "- Follow the task’s completion instructions. Give the pushed revision."
ROLE = f"# Implementer\n\n{TYPED_TASK_LINE}{TYPED_TASK}\n{TASK_BY_COMMAND_LINE}{TASK_BY_COMMAND}\n"
ROLE_PART = f"# Common\n\n# Implementer\n\n{TASK_BY_COMMAND_LINE}\n\n"
COMMENTS = "- **Comments and guides.** Read the final diff.\n  Keep reasons.\n"
BUDGET = (
    "- **GitHub App budget.** Share the budget.\n  Wait on a refusal.\n"
    + f"  Resend as the typed task says.{TYPED_TASK}\n  Resend as the task's command says.{TASK_BY_COMMAND}\n"
)
CI_READS = "- **CI reads.** Read the store first.\n  Read each log once.\n"
BUDGET_OUT = "- **GitHub App budget.** Share the budget.\n  Wait on a refusal.\n  Resend as the task's command says.\n"
CI_OUT = "- **CI reads.** Read the store first.\n  Read each log once.\n"
POD_ONLY_LINES = (
    "## In an issue's pod",
    "### Principles",
    "- **Finish the request.** Deliver it here.",
    "### Working with Legion",
    "- **Wakes.** Wait for the wake.",
    "  Do not poll.",
    "- **Human partner.** Use Dispatch.",
)


def pod(sections: str, principles: str = COMMENTS) -> str:
    return (
        f"## In an issue's pod\n\n### Principles\n\n- **Finish the request.** Deliver it here.\n\n{principles}\n"
        + f"### Working with Legion\n\n- **Wakes.** Wait for the wake.\n  Do not poll.\n{sections}- **Human partner.** Use Dispatch.\n"
    )


POD = pod(BUDGET + CI_READS)


def assert_brief(done: subprocess.CompletedProcess[str], bullets: str) -> None:
    """The brief is the role part, a heading with its text, exactly the bullets, then the mechanics."""
    assert done.returncode == 0, done.stderr
    tail = bullets + "\n" + MECHANICS.read_text(encoding="utf-8")
    assert done.stdout.startswith(ROLE_PART), done.stdout
    assert done.stdout.endswith(tail), done.stdout
    between = done.stdout[len(ROLE_PART) : len(done.stdout) - len(tail)]
    assert between.startswith("## ") and between.endswith("\n\n"), between
    assert "\n- " not in between, between
    for line in POD_ONLY_LINES:
        assert line not in done.stdout


@pytest.mark.parametrize(("kept", "dropped"), [(APPROVE, COMMENT), (TASK_BY_COMMAND, TYPED_TASK)])
def test_keeps_one_variant_without_its_marker_and_drops_the_other(tmp_path: Path, kept: str, dropped: str) -> None:
    done = cut(tmp_path, whole(f"- plain\n- kept line{kept}\n- dropped line{dropped}\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n- kept line\n\n"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Reviewer\n\n- plain\n", '0 "## Working with Legion" headings'),
        (whole("- plain\n") + "## Working with Legion\n", '2 "## Working with Legion" headings'),
        ("\n## Working with Legion\n\n- daemon step\n", "no text above"),
        (whole("- maybe line <!-- review_on_github: maybe -->\n"), "names neither approve nor comment"),
        (whole("- maybe line <!-- task_by_command: maybe -->\n"), "names neither yes nor no"),
        (whole(f"- line{TASK_BY_COMMAND} and text\n"), "names neither yes nor no at the end of its line"),
        (whole("- launcher line <!-- run_by_launcher: yes -->\n"), "still holds <!--"),
        (whole(f"- line <!-- run_by_launcher: yes -->{TYPED_TASK}\n"), "more than one <!--"),
        (whole(f"- line <!-- task_by_command: maybe -->{TYPED_TASK}\n"), "more than one <!--"),
        (whole(f"- line{TASK_BY_COMMAND}{COMMENT}\n"), "more than one <!--"),
        (whole("- an <!-- aside --> in text\n"), "still holds <!--"),
    ],
)
def test_stops_on_a_role_file_it_does_not_read(tmp_path: Path, text: str, why: str) -> None:
    done = cut(tmp_path, text)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
    assert "role prompt unavailable" in done.stderr


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (f"## In every role\n\n- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n", "## In every role\n\n- plain\n- approve line\n"),
        (f"- a\r\n- b{TASK_BY_COMMAND}\r\n- c{TYPED_TASK}", "- a\n- b\n"),
    ],
)
def test_a_common_part_keeps_one_variant_of_each_marked_line(tmp_path: Path, text: str, kept: str) -> None:
    done = run(tmp_path, "--approve", text)
    assert done.returncode == 0, done.stderr
    assert done.stdout == kept


def test_a_stray_comment_in_a_common_part_stops(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", "## In every role\n\n- an <!-- aside --> in text\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--" in done.stderr
    assert "role prompt unavailable" in done.stderr


FENCED_EXAMPLE = "```\n- **GitHub App budget.** An example, not policy.\n```\n"
INLINE_CODE = "```inline``` at the start of a line.\n"
OPENS_BLOCK = "a line outside the three sections opens a code fence or an HTML block"


@pytest.mark.parametrize(
    ("sections", "bullets"),
    [
        (BUDGET + CI_READS, BUDGET_OUT + CI_OUT),
        *[(BUDGET + blank + CI_READS, BUDGET_OUT + CI_OUT) for blank in ("\n", " \n")],
        *[
            (
                f"- **GitHub App budget.** Share the budget.\n{blank}  Wait on a refusal.\n" + CI_READS,
                f"- **GitHub App budget.** Share the budget.\n{blank}  Wait on a refusal.\n" + CI_OUT,
            )
            for blank in ("\n", " \n", "\t\n")
        ],
        *[
            (
                f"- **GitHub App budget.** Share the budget.\n{indent}Wait on a refusal.\n" + CI_READS,
                f"- **GitHub App budget.** Share the budget.\n{indent}Wait on a refusal.\n" + CI_OUT,
            )
            for indent in ("\t", " \t", "   ")
        ],
        (
            f"- **GitHub App budget.** Share it as the typed task says.{TYPED_TASK}\n"
            + f"- **GitHub App budget.** Share it as the task's command says.{TASK_BY_COMMAND}\n"
            + "  Wait on a refusal.\n"
            + CI_READS,
            "- **GitHub App budget.** Share it as the task's command says.\n  Wait on a refusal.\n" + CI_OUT,
        ),
        (BUDGET + "#### Notes\n" + CI_READS, BUDGET_OUT + CI_OUT),
        (
            "- **GitHub App budget.** Share the budget.\n  ```\n  gh api graphql\n  ```\n" + CI_READS,
            "- **GitHub App budget.** Share the budget.\n  ```\n  gh api graphql\n  ```\n" + CI_OUT,
        ),
        (
            "- **GitHub App budget.** Share the budget.\n  # Heading in the item\n   - nested item\n  <br>\n  * **CI reads.** A nested item.\n" + CI_READS,
            "- **GitHub App budget.** Share the budget.\n  # Heading in the item\n   - nested item\n  <br>\n  * **CI reads.** A nested item.\n" + CI_OUT,
        ),
    ],
)
def test_takes_the_budget_and_ci_sections_from_the_pod_role(legion: ServeLegion, sections: str, bullets: str) -> None:
    assert_brief(legion("whole", pod_text=pod(sections)), COMMENTS + bullets)


@pytest.mark.parametrize(
    ("principles", "comments"),
    [
        *[
            (
                f"- **Comments and guides.** Read the final diff.\n{blank}  Keep reasons.\n",
                f"- **Comments and guides.** Read the final diff.\n{blank}  Keep reasons.\n",
            )
            for blank in ("\n", " \n", "\t\n")
        ],
        (
            "- **Comments and guides.** Read the final diff.\n\tKeep reasons.\n",
            "- **Comments and guides.** Read the final diff.\n\tKeep reasons.\n",
        ),
        (
            f"- **Comments and guides.** Read the diff as the typed task says.{TYPED_TASK}\n"
            + f"- **Comments and guides.** Read the diff as the task's command says.{TASK_BY_COMMAND}\n"
            + "  Keep reasons.\n",
            "- **Comments and guides.** Read the diff as the task's command says.\n  Keep reasons.\n",
        ),
    ],
)
def test_takes_the_comments_and_guides_section_from_the_pod_role(
    legion: ServeLegion, principles: str, comments: str
) -> None:
    assert_brief(legion("whole", pod_text=pod(BUDGET + CI_READS, principles)), comments + BUDGET_OUT + CI_OUT)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (pod(CI_READS), '0 "GitHub App budget" and 1 "CI reads" sections'),
        (pod(f"- **GitHub App budget.** Share it as the typed task says.{TYPED_TASK}\n" + CI_READS), '0 "GitHub App budget"'),
        (
            pod(BUDGET + f"- **CI reads.** Read as the typed task says.{TYPED_TASK}\n  Read each log once.\n"),
            '1 "GitHub App budget" and 0 "CI reads" sections',
        ),
        (pod(BUDGET + CI_READS + CI_READS), '1 "GitHub App budget" and 2 "CI reads" sections'),
        (pod(BUDGET + CI_READS + "  Ask <!-- aside --> first.\n"), "still holds <!--"),
        (pod("<!--\n- **GitHub App budget.** Old text, not policy.\n-->\n" + CI_READS), "still holds <!--"),
        *[
            (pod(sections) + tail, OPENS_BLOCK)
            for sections, tail in (
                (BUDGET + CI_READS + "\n" + FENCED_EXAMPLE, ""),
                (BUDGET + CI_READS + "\n" + INLINE_CODE, ""),
                (BUDGET + "````markdown\n```\n- **CI reads.** An example, not policy.\n```\n````\n" + CI_READS, ""),
                ("\n" + FENCED_EXAMPLE + "\n" + CI_READS, ""),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n" + INLINE_CODE + FENCED_EXAMPLE, ""),
                (
                    BUDGET + "- **Example.** A command:\n  ```\n  gh api graphql\n" + CI_READS,
                    "\n```\n- **CI reads.** Fake CI reads inside a fence.\n```\n",
                ),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n<div>\n- **GitHub App budget.** Fake inside an HTML block.\n\n</div>\n", ""),
                (BUDGET + CI_READS + "\n<div>\n- **GitHub App budget.** Fake inside an HTML block.\n\n</div>\n", ""),
                ("  ```\n" + BUDGET + CI_READS + "\n```\n- **GitHub App budget.** Fake budget in an example.\n  ```\n", ""),
                ("  ```\n  code\n```\n" + BUDGET + CI_READS, ""),
                (BUDGET + CI_READS + "\n~~~ `text`\n- **CI reads.** Fake CI reads in a tilde fence.\n~~~\n", ""),
                (BUDGET + CI_READS + "\n````\n```\n- **CI reads.** Fake CI reads in a longer fence.\n```\n````\n", ""),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n<pre>\n- **GitHub App budget.** Fake inside a pre block.\n</pre>\n", ""),
                ("<div>\n```\n</div>\n" + BUDGET + CI_READS + "\n```\n- **GitHub App budget.** Fake budget in an example.\n  ```\n", ""),
            )
        ],
        *[
            (pod(BUDGET + CI_READS, principles), OPENS_BLOCK)
            for principles in (
                COMMENTS + "\n```\n- **Comments and guides.** An example, not policy.\n```\n",
                "```\n- **Comments and guides.** An example, not policy.\n```\n",
            )
        ],
        *[
            (pod(sections), "a line outside the three sections starts an item with a section label in another form")
            for sections in (
                *[
                    BUDGET + CI_READS + item
                    for item in (
                        "* **GitHub App budget.** Fake.\n",
                        "+ **GitHub App budget.** Fake.\n",
                        "-  **GitHub App budget.** Fake.\n",
                        "-\t**CI reads.** Fake.\n",
                        "1. **CI reads.** Fake.\n",
                        "2) **Comments and guides.** Fake.\n",
                    )
                ],
                " - **CI reads.** Fake.\n" + BUDGET + CI_READS,
                "   123456789. **GitHub App budget.** Fake.\n" + BUDGET + CI_READS,
            )
        ],
        (
            pod("- **GitHub App budget.** Share the budget.\nWait on a refusal.\n" + CI_READS),
            'after the "GitHub App budget" section is not indented',
        ),
        *[
            (pod(BUDGET + line + CI_READS), 'after the "GitHub App budget" section is not indented')
            for line in ("#16769 changed this bullet.\n", "####### Seven marks.\n")
        ],
        (pod(BUDGET + CI_READS + " - **Next.** A sibling item.\n"), 'in the "CI reads" section is indented by one space'),
        *[
            (pod(BUDGET + line + CI_READS), 'in the "GitHub App budget" section is indented by one space')
            for line in ("\n Not part of the budget.\n", " # A heading.\n", " ```\ngh api graphql\n ```\n")
        ],
        (pod(BUDGET + CI_READS, ""), '0 "Comments and guides", 1 "GitHub App budget" and 1 "CI reads" sections'),
        (
            pod(BUDGET + CI_READS, f"- **Comments and guides.** Read the diff as the typed task says.{TYPED_TASK}\n  Keep reasons.\n"),
            '0 "Comments and guides"',
        ),
        (pod(BUDGET + CI_READS, COMMENTS + "\n" + COMMENTS), '2 "Comments and guides"'),
        (pod(BUDGET + CI_READS, COMMENTS + "  Ask <!-- aside --> first.\n"), "still holds <!--"),
        (
            pod(BUDGET + CI_READS, "<!--\n- **Comments and guides.** Old text, not policy.\n-->\n"),
            "still holds <!--",
        ),
        (
            pod(BUDGET + CI_READS, "- **Comments and guides.** Read the final diff.\nKeep reasons.\n"),
            'after the "Comments and guides" section is not indented',
        ),
    ],
)
def test_stops_on_a_pod_role_file_it_does_not_read(legion: ServeLegion, text: str, why: str) -> None:
    done = legion("whole", pod_text=text)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
    assert "role prompt unavailable" in done.stderr


@pytest.fixture
def legion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ServeLegion:
    curl = tmp_path / "curl"
    _ = curl.write_text("""#!/usr/bin/env bash
fixture="${0%/*}/${6#https://}"
if [[ -f "$fixture.status" ]]; then
  cat "$fixture.status"
elif [[ -f "$fixture" ]]; then
  if [[ "$fixture" == */core/common.md ]] && ! mkdir "$fixture.read"; then
    printf 503
    exit 0
  fi
  if [[ "$fixture" == */core/common.md ]]; then
    printf '%s' "$3" > "${0%/*}/core-response-path"
  fi
  cat "$fixture" > "$3"
  printf 200
else
  printf 404
fi
""")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    def serve(
        layout: str, script: Path = SCRIPT, pod_text: str = POD, eol: str = "\n"
    ) -> subprocess.CompletedProcess[str]:
        def write(path: Path, text: str) -> None:
            _ = path.write_text(text.replace("\n", eol), encoding="utf-8")

        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        write(role_dir / "common.md", "\n" if layout == "blank-common" else "# Common\n")
        role = ROLE
        if role_dir == raw:
            role += "\n## Working with Legion\n\n- daemon step\n"
            write(raw / "pod.md", pod_text)
        write(role_dir / "implementer.md", "\n" if layout == "blank-role" else role)
        if layout == "unavailable":
            (raw / "core").mkdir()
            _ = (raw / "core" / "common.md.status").write_text("503")
        if layout == "partial":
            cat = tmp_path / "cat"
            _ = cat.write_text("""#!/usr/bin/env bash
record="${0%/*}/core-response-path"
if [[ -f "$record" && "$1" == "$(<"$record")" ]]; then
  printf '# Partial response\\n'
  exit 1
fi
exec "$(command -p -v cat)" "$@"
""")
            cat.chmod(0o755)
        return subprocess.run(
            ["bash", str(script), "implement", LEGION_COMMIT], capture_output=True, encoding="utf-8"
        )

    return serve


def skill_copy(tmp_path: Path, mechanics: str | None) -> Path:
    """Copies the script into a skill with mechanics in assets/interactive.md, or no assets for None."""
    scripts = tmp_path / "skill" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / SCRIPT.name
    _ = shutil.copy2(SCRIPT, script)
    if mechanics is not None:
        (tmp_path / "skill" / "assets").mkdir()
        _ = (tmp_path / "skill" / "assets" / "interactive.md").write_text(mechanics, encoding="utf-8")
    return script


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_core_layout_appends_the_skill_mechanics(legion: ServeLegion, eol: str) -> None:
    done = legion("core", eol=eol)
    assert done.returncode == 0, done.stderr
    assert done.stdout == ROLE_PART + MECHANICS.read_text(encoding="utf-8")


def test_a_whole_layout_with_windows_line_ends_gives_the_same_brief(legion: ServeLegion) -> None:
    assert_brief(legion("whole", eol="\r\n"), COMMENTS + BUDGET_OUT + CI_OUT)


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_the_implement_brief_names_no_legion_completion_tool(legion: ServeLegion, layout: str) -> None:
    done = legion(layout)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count(TASK_BY_COMMAND_LINE) == 1
    assert "handoff_complete" not in done.stdout
    assert "<!--" not in done.stdout


def test_core_fetch_error_does_not_fall_back_to_whole_layout(legion: ServeLegion) -> None:
    done = legion("unavailable")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "core/common.md (HTTP 503)" in done.stderr


def test_core_body_read_error_prints_no_brief(legion: ServeLegion) -> None:
    done = legion("partial")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "core/common.md (could not read response body)" in done.stderr


@pytest.mark.parametrize(("layout", "path"), [("blank-common", "common.md"), ("blank-role", "implementer.md")])
def test_blank_core_part_prints_no_brief(legion: ServeLegion, layout: str, path: str) -> None:
    done = legion(layout)
    assert done.returncode == 1
    assert done.stdout == ""
    assert f"core/{path} (HTTP 200, blank body)" in done.stderr


@pytest.mark.parametrize(
    ("mechanics", "why"),
    [
        (None, "is missing or unreadable"),
        ("", "no text for approve"),
        ("\n\t \n", "no text for approve"),
        (f"- for comment-only projects{COMMENT}\n", "no text for approve"),
    ],
)
def test_unusable_skill_mechanics_prints_no_brief(
    legion: ServeLegion, tmp_path: Path, mechanics: str | None, why: str
) -> None:
    done = legion("core", skill_copy(tmp_path, mechanics))
    assert done.returncode == 1
    assert done.stdout == ""
    assert "role prompt unavailable" in done.stderr
    assert "assets/interactive.md" in done.stderr
    assert why in done.stderr
