"""Checks of the brief that brief-parts.sh builds from Legion's role parts and the skill's mechanics."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Literal, Protocol

import pytest

SCRIPT = Path(__file__).with_name("brief-parts.sh")
READER = SCRIPT.with_name("role_parts.py")
APPROVE = " <!-- review_on_github: approve -->"
COMMENT = " <!-- review_on_github: comment -->"
TYPED_TASK = " <!-- task_by_command: no -->"
TASK_BY_COMMAND = " <!-- task_by_command: yes -->"
LEGION_COMMIT = "a" * 40
LEGION_REPO = "cybermonklabs/legion"
ROLES_PATH = "packages/daemon/internal/prompts/roles"
MECHANICS = SCRIPT.parent.parent / "assets" / "interactive.md"
Layout = Literal["whole", "core", "unavailable", "partial", "blank-common", "blank-role"]


class ServeLegion(Protocol):
    """Runs brief-parts.sh implement against Legion's role files served in a layout."""

    def __call__(
        self, layout: Layout, script: Path = ..., pod_text: str = ..., eol: str = ..., common: str = ...
    ) -> subprocess.CompletedProcess[str]: ...


def execute(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Runs a command and decodes its output without turning a carriage return into a line feed."""
    done = subprocess.run(args, capture_output=True, env=env)
    return subprocess.CompletedProcess(args, done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8"))


def run(tmp_path: Path, mode: Literal["--cut", "--approve"], text: str | bytes) -> subprocess.CompletedProcess[str]:
    part = tmp_path / "part.md"
    _ = part.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return execute(["bash", str(SCRIPT), mode, str(part)])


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
    """The brief is the role part, a heading, a paragraph, exactly the bullets, then the mechanics."""
    assert done.returncode == 0, done.stderr
    tail = bullets + "\n" + MECHANICS.read_text(encoding="utf-8")
    assert done.stdout.startswith(ROLE_PART), done.stdout
    assert done.stdout.endswith(tail), done.stdout
    between = done.stdout[len(ROLE_PART) : len(done.stdout) - len(tail)].split("\n")
    assert len(between) == 5 and between[0].startswith("## ") and between[2] and between[1] == between[3] == between[4] == "", between
    for line in POD_ONLY_LINES:
        assert line not in done.stdout


@pytest.mark.parametrize(("kept", "dropped"), [(APPROVE, COMMENT), (TASK_BY_COMMAND, TYPED_TASK)])
def test_keeps_one_variant_without_its_marker_and_drops_the_other(tmp_path: Path, kept: str, dropped: str) -> None:
    done = cut(tmp_path, whole(f"- plain\n- kept line{kept}\n- dropped line{dropped}\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n- kept line\n\n"


def test_a_dropped_line_may_use_a_reference_defined_below_the_cut(tmp_path: Path) -> None:
    done = cut(tmp_path, whole(f"- plain\n- see [the guide]{TYPED_TASK}\n") + "\n[the guide]: https://example.com/guide\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n\n"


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
        (whole(f"```\n- a code line{TASK_BY_COMMAND}\n```\n"), "not an HTML comment"),
        ("# Reviewer\n\nSee [the guide].\n\n## Working with Legion\n\n[the guide]: https://example.com/guide\n", "reads differently"),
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
        ("# Reviewer\n\n- plain\r## Working with Legion\n\n- daemon step\n", "# Reviewer\n\n- plain\n"),
        (
            "# Reviewer\n\n```\n## Working with Legion\n```\n\n## Working with Legion\n\n- daemon step\n",
            "# Reviewer\n\n```\n## Working with Legion\n```\n\n",
        ),
        (
            "# Reviewer\n\n### Working with Legion\n\n> ## Working with Legion\n\n## Working with Legion\n\n- daemon step\n",
            "# Reviewer\n\n### Working with Legion\n\n> ## Working with Legion\n\n",
        ),
        ("# Reviewer\n\n- plain\n\n**Working** with Legi&#111;n\n---\n\n<!-- daemon only -->\n", "# Reviewer\n\n- plain\n\n"),
        (
            f"# Reviewer\n\n- plain\n\n## Working with Legion{TYPED_TASK}\n## Working with Legion{TASK_BY_COMMAND}\n\n- daemon step\n",
            "# Reviewer\n\n- plain\n\n",
        ),
    ],
)
def test_cuts_the_role_file_at_the_heading_that_commonmark_reads(tmp_path: Path, text: str, kept: str) -> None:
    done = cut(tmp_path, text)
    assert done.returncode == 0, done.stderr
    assert done.stdout == kept


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (f"## In every role\n\n- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n", "## In every role\n\n- plain\n- approve line\n"),
        (f"- a\r\n- b{TASK_BY_COMMAND}\r\n- c{TYPED_TASK}", "- a\n- b\n"),
        (f"- first line Legion keeps\r- dropped line{TYPED_TASK}\n- last\n", "- first line Legion keeps\n- last\n"),
        (f"![diagram{TASK_BY_COMMAND}\n](diagram.png)\n", "![diagram\n](diagram.png)\n"),
        (f"- a\n{TASK_BY_COMMAND}\n- b\n", "- a\n\n- b\n"),
        (f"- a\n{TYPED_TASK}\n- b\n", "- a\n- b\n"),
    ],
)
def test_a_common_part_keeps_one_variant_of_each_marked_line(tmp_path: Path, text: str, kept: str) -> None:
    done = run(tmp_path, "--approve", text)
    assert done.returncode == 0, done.stderr
    assert done.stdout == kept


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("## In every role\n\n- an <!-- aside --> in text\n", "still holds <!--"),
        (f"    an indented code line{TASK_BY_COMMAND}\n", "not an HTML comment"),
        (f"`{TASK_BY_COMMAND}\n`\n", "not an HTML comment"),
        (b"- valid\n- \xff\n", "the part is not UTF-8"),
    ],
)
def test_a_comment_that_is_no_marker_in_a_common_part_stops(tmp_path: Path, text: str | bytes, why: str) -> None:
    done = run(tmp_path, "--approve", text)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
    assert "role prompt unavailable" in done.stderr


FENCED_EXAMPLE = "```\n- **GitHub App budget.** An example, not policy.\n```\n"
INLINE_CODE = "```inline``` at the start of a line.\n"
COUNTS = 'the pod role file holds {} "Comments and guides", {} "GitHub App budget" and {} "CI reads" sections'
LABEL_FORMS = (
    ("* **GitHub App budget.** Fake.\n", COUNTS.format(1, 2, 1)),
    ("+ **GitHub App budget.** Fake.\n", COUNTS.format(1, 2, 1)),
    ("-  **GitHub App budget.** Fake.\n", COUNTS.format(1, 2, 1)),
    ("-\t**CI reads.** Fake.\n", COUNTS.format(1, 1, 2)),
    ("1. **CI reads.** Fake.\n", COUNTS.format(1, 1, 2)),
    ("2) **Comments and guides.** Fake.\n", COUNTS.format(2, 1, 1)),
    ("- __GitHub App budget.__ Fake.\n", COUNTS.format(1, 2, 1)),
    ("- __CI reads.__ Fake.\n", COUNTS.format(1, 1, 2)),
    ("- **CI reads\\.** Fake.\n", COUNTS.format(1, 1, 2)),
    ("- **GitHub App budget&period;** Fake.\n", COUNTS.format(1, 2, 1)),
    ("- **GitHub&#32;App budget.** Fake.\n", COUNTS.format(1, 2, 1)),
    ("- <strong>GitHub App budget.</strong> Fake.\n", COUNTS.format(1, 2, 1)),
    ("- <STRONG class=x>CI reads.</STRONG> Fake.\n", COUNTS.format(1, 1, 2)),
    ("- **GitHub App\n  budget.** Fake.\n", COUNTS.format(1, 2, 1)),
    ("- **CI *reads*.** Fake.\n", COUNTS.format(1, 1, 2)),
    ("- **CI reads.<wbr>** Fake.\n", COUNTS.format(1, 1, 2)),
    ("- <strong/>GitHub App budget.</strong> Fake.\n", COUNTS.format(1, 2, 1)),
    ("- ***CI reads.*** Fake.\n", COUNTS.format(1, 1, 2)),
    ("- *__GitHub App budget.__* Fake.\n", COUNTS.format(1, 2, 1)),
)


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
        (
            "- **GitHub App budget.**\n  Share the budget.\n  Wait on a refusal.\n" + CI_READS,
            "- **GitHub App budget.**\n  Share the budget.\n  Wait on a refusal.\n" + CI_OUT,
        ),
        (
            "- **GitHub App budget.** Share the budget.\nWait on a refusal.\n" + CI_READS,
            "- **GitHub App budget.** Share the budget.\nWait on a refusal.\n" + CI_OUT,
        ),
        *[(BUDGET + line + CI_READS, BUDGET_OUT + line + CI_OUT) for line in ("#16769 changed this bullet.\n", "####### Seven marks.\n")],
        ("   123456789. **GitHub App budget.** Fake.\n" + BUDGET + CI_READS, BUDGET_OUT + CI_OUT),
        (BUDGET + CI_READS + " - **Next.** A sibling item.\n", BUDGET_OUT + CI_OUT),
        *[
            (BUDGET + line + CI_READS, BUDGET_OUT + CI_OUT)
            for line in ("\n Not part of the budget.\n", " # A heading.\n", " ```\ngh api graphql\n ```\n")
        ],
        (BUDGET + CI_READS.replace("once.\n", "once.\r- **Human partner.** Fake item after a bare CR.\n"), BUDGET_OUT + CI_OUT),
        *[
            (BUDGET + CI_READS + "\n" + tail, BUDGET_OUT + CI_OUT)
            for tail in (
                FENCED_EXAMPLE,
                INLINE_CODE,
                "<div>\n- **GitHub App budget.** Fake inside an HTML block.\n\n</div>\n",
                "~~~ `text`\n- **CI reads.** Fake CI reads in a tilde fence.\n~~~\n",
                "````\n```\n- **CI reads.** Fake CI reads in a longer fence.\n```\n````\n",
                "<https://example.com/doc> names the store.\n",
                "<kbd>Ctrl</kbd> stops a run.\n",
            )
        ],
        (BUDGET + "````markdown\n```\n- **CI reads.** An example, not policy.\n```\n````\n" + CI_READS, BUDGET_OUT + CI_OUT),
        (
            BUDGET + "- **Example.** A command:\n  ```\n  gh api graphql\n" + CI_READS + "\n```\n- **CI reads.** Fake CI reads inside a fence.\n```\n",
            BUDGET_OUT + CI_OUT,
        ),
        ("  ```\n" + BUDGET + CI_READS + "\n```\n- **GitHub App budget.** Fake budget in an example.\n  ```\n", BUDGET_OUT + CI_OUT),
        (BUDGET + CI_READS + "- **Note.** A note.\n  - **GitHub App budget.** A nested item.\n", BUDGET_OUT + CI_OUT),
        (BUDGET + CI_READS + "\n> - **GitHub App budget.** Fake in a block quote.\n", BUDGET_OUT + CI_OUT),
        *[
            (decoy + BUDGET + CI_READS, BUDGET_OUT + CI_OUT)
            for decoy in (
                "- Before **CI reads.** Fake.\n",
                "- <strong>CI reads. Fake.\n",
                "- <strong>CI reads.</em> Fake.\n",
                "- **CI reads. Extra.** Fake.\n",
                "- *CI reads.* Fake.\n",
                "- `**CI reads.**` Fake.\n",
            )
        ],
        (
            "1. **GitHub App budget.** Share it.\n2. **CI reads.** Read once.\n",
            "1. **GitHub App budget.** Share it.\n2. **CI reads.** Read once.\n",
        ),
        (BUDGET + "- **CI reads.** Read\0once.\n", BUDGET_OUT + "- **CI reads.** Read\ufffdonce.\n"),
        *[
            (BUDGET + CI_READS + outside, BUDGET_OUT + CI_OUT)
            for outside in (
                "\n<!-- A comment outside the sections. -->\n",
                "\nWrite `<!--` to open a comment.\n",
                "- **Launcher.** A line <!-- run_by_launcher: yes -->\n",
                f"\n```\n- a code line{TASK_BY_COMMAND}\n```\n",
            )
        ],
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
        (
            "- **Comments and guides.** Read the final diff.\nKeep reasons.\n",
            "- **Comments and guides.** Read the final diff.\nKeep reasons.\n",
        ),
        (COMMENTS + "\n```\n- **Comments and guides.** An example, not policy.\n```\n", COMMENTS),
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
        (pod("<!--\n- **GitHub App budget.** Old text, not policy.\n-->\n" + CI_READS), COUNTS.format(1, 0, 1)),
        (pod(BUDGET + CI_READS + f"  ```\n  - a code line{TASK_BY_COMMAND}\n  ```\n"), "not an HTML comment"),
        (pod(BUDGET + f"  Ask first.{COMMENT}{TASK_BY_COMMAND}\n" + CI_READS), "more than one <!--"),
        *[
            (pod(sections), COUNTS.format(*counts))
            for sections, counts in (
                ("\n" + FENCED_EXAMPLE + "\n" + CI_READS, (1, 0, 1)),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n" + INLINE_CODE + FENCED_EXAMPLE, (1, 0, 1)),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n<div>\n- **GitHub App budget.** Fake inside an HTML block.\n\n</div>\n", (1, 0, 1)),
                ("- **App budget.** Renamed.\n" + CI_READS + "\n<pre>\n- **GitHub App budget.** Fake inside a pre block.\n</pre>\n", (1, 0, 1)),
                ("  ```\n  code\n```\n" + BUDGET_OUT + CI_READS, (1, 0, 0)),
                ("<div>\n```\n</div>\n" + BUDGET_OUT + CI_READS + "\n```\n- **GitHub App budget.** Fake budget in an example.\n  ```\n", (1, 0, 0)),
                (" - **CI reads.** Fake.\n" + BUDGET + CI_READS, (1, 1, 2)),
            )
        ],
        *[(pod(BUDGET + CI_READS + item), why) for item, why in LABEL_FORMS],
        (pod(BUDGET + CI_READS, COMMENTS + "\n- __Comments and guides.__ Fake.\n"), COUNTS.format(2, 1, 1)),
        (pod(BUDGET + CI_READS, "```\n- **Comments and guides.** An example, not policy.\n```\n"), COUNTS.format(0, 1, 1)),
        (
            pod(BUDGET + CI_READS).replace("Use Dispatch.\n", "Use Dispatch.\r- **GitHub App budget.** Fake budget after a bare CR.\n"),
            COUNTS.format(1, 2, 1),
        ),
        (
            pod("1. **Note.** A note.\n1. **GitHub App budget.** Share it.\n" + CI_READS),
            "read differently when put together",
        ),
        (
            pod(BUDGET + "\n999999999. Omitted.\n1. **CI reads.** Read once.\n"),
            "read differently when put together",
        ),
        (
            pod("\n#### Budget\n\n   - **GitHub App budget.** Share the budget.\n     Wait on a refusal.\n" + CI_READS),
            "read differently when put together",
        ),
        (
            pod(BUDGET + CI_READS.replace("the store", "[the store]")) + "\n[the store]: https://example.com/store\n",
            "read differently when put together",
        ),
        (
            pod(BUDGET + CI_READS.replace("the store", "[the store]")) + "\n[the store]: file:///store\n",
            "read differently when put together",
        ),
        (
            pod(BUDGET + CI_READS + "".join("  " * k + f"- level {k}\n" for k in range(1, 26)) + "  " * 26 + "See [the store].\n")
            + "\n[the store]: https://example.com/store\n",
            "read differently when put together",
        ),
        (pod(BUDGET + CI_READS + "\n" + ">" * 3000 + " Deep.\n"), "nests deeper than this script can read"),
        (pod(BUDGET + CI_READS, ""), COUNTS.format(0, 1, 1)),
        (
            pod(BUDGET + CI_READS, f"- **Comments and guides.** Read the diff as the typed task says.{TYPED_TASK}\n  Keep reasons.\n"),
            '0 "Comments and guides"',
        ),
        (pod(BUDGET + CI_READS, COMMENTS + "\n" + COMMENTS), '2 "Comments and guides"'),
        (pod(BUDGET + CI_READS, COMMENTS + "  Ask <!-- aside --> first.\n"), "still holds <!--"),
        (
            pod(BUDGET + CI_READS, "<!--\n- **Comments and guides.** Old text, not policy.\n-->\n"),
            COUNTS.format(0, 1, 1),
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
  cat "$fixture" > "$3"
  if [[ "$fixture" == */core/common.md && -f "${0%/*}/unreadable" ]]; then
    chmod 000 "$3"
  fi
  printf 200
else
  printf 404
fi
""")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    def serve(
        layout: Layout, script: Path = SCRIPT, pod_text: str = POD, eol: str = "\n", common: str = "# Common\n"
    ) -> subprocess.CompletedProcess[str]:
        def write(path: Path, text: str) -> None:
            _ = path.write_text(text.replace("\n", eol), encoding="utf-8")

        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        write(role_dir / "common.md", "\n" if layout == "blank-common" else common)
        role = ROLE
        if role_dir == raw:
            role += "\n## Working with Legion\n\n- daemon step\n"
            write(raw / "pod.md", pod_text)
        write(role_dir / "implementer.md", "\n" if layout == "blank-role" else role)
        if layout == "unavailable":
            (raw / "core").mkdir()
            _ = (raw / "core" / "common.md.status").write_text("503")
        if layout == "partial":
            (tmp_path / "unreadable").touch()
        return execute(["bash", str(script), "implement", LEGION_COMMIT])

    return serve


def skill_copy(tmp_path: Path, mechanics: str | None) -> Path:
    """Copies the scripts into a skill with mechanics in assets/interactive.md, or no assets for None."""
    scripts = tmp_path / "skill" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / SCRIPT.name
    _ = shutil.copy2(SCRIPT, script)
    _ = shutil.copy2(READER, scripts / READER.name)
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
def test_the_implement_brief_names_no_legion_completion_tool(legion: ServeLegion, layout: Layout) -> None:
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
def test_blank_core_part_prints_no_brief(legion: ServeLegion, layout: Layout, path: str) -> None:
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


def test_without_uv_prints_no_brief(tmp_path: Path) -> None:
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("bash", "dirname"):
        found = shutil.which(tool)
        assert found is not None
        (tools / tool).symlink_to(found)
    part = tmp_path / "part.md"
    _ = part.write_text("- plain\n", encoding="utf-8")
    done = execute([str(tools / "bash"), str(SCRIPT), "--approve", str(part)], env={"PATH": str(tools)})
    assert done.returncode == 1
    assert done.stdout == ""
    assert "uv is not installed" in done.stderr


def test_without_the_pinned_parser_prints_no_brief(legion: ServeLegion, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "empty-uv-cache"))
    done = legion("whole")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "markdown-it-py 4.4.0" in done.stderr
    assert "markdown-it-py was not found in the cache" in done.stderr


def test_the_brief_ends_with_the_mechanics_for_approve_reviews(legion: ServeLegion, tmp_path: Path) -> None:
    mechanics = f"## Mechanics\n\n- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n"
    done = legion("core", skill_copy(tmp_path, mechanics))
    assert done.returncode == 0, done.stderr
    assert done.stdout == ROLE_PART + "## Mechanics\n\n- plain\n- approve line\n"


@pytest.mark.parametrize(
    ("layout", "common", "mechanics", "pod_text"),
    [
        ("core", "# Common\n\n```\n", "## Mechanics\n", POD),
        ("core", "# Common\n\n<pre>\n", "## Mechanics\n", POD),
        ("core", "# Common\n", "    Indented below the last item.\n", POD),
        ("whole", "# Common\n", "## Mechanics\n\n[the store]: https://example.com/other\n", pod(BUDGET + CI_READS.replace("the store", "[the store]"))),
    ],
)
def test_stops_when_the_parts_read_differently_in_the_brief(
    legion: ServeLegion, tmp_path: Path, layout: Layout, common: str, mechanics: str, pod_text: str
) -> None:
    done = legion(layout, skill_copy(tmp_path, mechanics), pod_text=pod_text, common=common)
    assert done.returncode == 1
    assert done.stdout == ""
    assert "the parts of the brief read differently when put together" in done.stderr


@pytest.mark.parametrize(("code", "why"), [(3, "does not read as this script needs"), (7, "uv could not run")])
@pytest.mark.parametrize("mode", ["--approve", "implement"])
def test_a_reader_that_fails_after_writing_prints_no_brief(
    legion: ServeLegion, tmp_path: Path, code: int, why: str, mode: str
) -> None:
    uv = tmp_path / "uv"
    _ = uv.write_text(f"#!/usr/bin/env bash\nprintf 'partial\\n'\nexit {code}\n")
    uv.chmod(0o755)
    done = run(tmp_path, "--approve", "- plain\n") if mode == "--approve" else legion("whole")
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
