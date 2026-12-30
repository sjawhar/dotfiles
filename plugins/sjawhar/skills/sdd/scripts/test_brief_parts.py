"""Checks of the brief that brief-parts.sh builds from Legion's role parts and the skill's mechanics."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Literal, Protocol

import pytest

SCRIPT = Path(__file__).with_name("brief-parts.sh")
APPROVE = " <!-- review_on_github: approve -->"
COMMENT = " <!-- review_on_github: comment -->"
BY_TOOL = " <!-- task_by_command: no -->"
BY_COMMAND = " <!-- task_by_command: yes -->"
NO_HEADING = '0 "## Working with Legion" headings'
LEGION_COMMIT = "a" * 40
LEGION_REPO = "cybermonklabs/legion"
ROLES_PATH = "packages/daemon/internal/prompts/roles"
MECHANICS = SCRIPT.parent.parent / "assets" / "interactive.md"
Layout = Literal["core", "whole", "unavailable", "partial", "blank-common", "blank-role"]
COLLATING_AWK = os.environ.get("BRIEF_PARTS_COLLATING_AWK", "")
ZWSP_LOCALE = os.environ.get("BRIEF_PARTS_ZWSP_LOCALE", "")
ZWSP_LOCPATH = os.environ.get("BRIEF_PARTS_ZWSP_LOCPATH", "")


class ServeLegion(Protocol):
    def __call__(
        self, layout: Layout, script: Path = ..., *, role: str = ..., common: str = ...
    ) -> subprocess.CompletedProcess[str]: ...


def run(tmp_path: Path, mode: str, text: str) -> subprocess.CompletedProcess[str]:
    part = tmp_path / "part.md"
    _ = part.write_text(text)
    return subprocess.run(["bash", str(SCRIPT), mode, str(part)], capture_output=True, text=True)


def cut(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    return run(tmp_path, "--cut", text)


def whole(above: str) -> str:
    return f"# Reviewer\n\n## Principles\n\n{above}\n## Working with Legion\n\n- daemon step\n"


def test_keeps_the_approve_variant_without_its_marker_and_drops_the_rest(tmp_path: Path) -> None:
    done = cut(tmp_path, whole(f"- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n- approve line\n\n"


def test_keeps_the_task_by_tool_variant_without_its_marker_and_drops_the_task_by_command_one(tmp_path: Path) -> None:
    done = cut(tmp_path, whole(f"- the task’s tool line{BY_TOOL}\n- the task’s command line{BY_COMMAND}\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- the task’s tool line\n\n"


def test_cuts_at_the_heading_that_legions_markers_keep(tmp_path: Path) -> None:
    heads = f"## Working with Legion{BY_TOOL}\n## Working with Legion{BY_COMMAND}\n"
    text = f"# Reviewer\n\n- plain\n\n{heads}\n- daemon step\n"
    done = cut(tmp_path, text)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n- plain\n\n"


def test_ignores_comments_below_the_heading_that_the_brief_leaves_out(tmp_path: Path) -> None:
    below = "- daemon <!-- aside --> step\n- daemon <!-- task_by_command: maybe -->\n"
    done = cut(tmp_path, whole("- plain\n") + below)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n\n"


@pytest.mark.skipif(
    not (COLLATING_AWK and ZWSP_LOCALE),
    reason="needs BRIEF_PARTS_COLLATING_AWK, an awk that compares strings by collation, and "
    "BRIEF_PARTS_ZWSP_LOCALE, a locale whose collation ignores U+200B (BRIEF_PARTS_ZWSP_LOCPATH: its LOCPATH)",
)
def test_a_heading_that_only_collates_equal_is_not_the_heading(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "awk").symlink_to(COLLATING_AWK)
    part = tmp_path / "part.md"
    _ = part.write_text(f"# Reviewer\n## Work\u200bing with Legion{BY_TOOL}\n", encoding="utf-8")
    env = {**os.environ, "LC_ALL": ZWSP_LOCALE, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    if ZWSP_LOCPATH:
        env["LOCPATH"] = ZWSP_LOCPATH
    done = subprocess.run(["bash", str(SCRIPT), "--cut", str(part)], capture_output=True, text=True, env=env)
    assert done.returncode == 1
    assert done.stdout == ""
    assert NO_HEADING in done.stderr


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Reviewer\n\n- plain\n", '0 "## Working with Legion" headings'),
        (whole("- plain\n") + "## Working with Legion\n", '2 "## Working with Legion" headings'),
        ("\n## Working with Legion\n\n- daemon step\n", "no text above"),
        ("\r\n## Working with Legion\n\n- daemon step\n", "no text above"),
        ("\f\n\t\n## Working with Legion\n\n- daemon step\n", "no text above"),
        (whole("- maybe line <!-- review_on_github: maybe -->\n"), "still holds <!--: - maybe line"),
        (whole("- plain\n").replace("Legion\n", f"Legion{BY_COMMAND}\n"), NO_HEADING),
        (whole("- plain\n").replace("Legion\n", "Legion <!-- task_by_command: maybe -->\n"), NO_HEADING),
        (whole(f"- trailing space{BY_TOOL} \n"), "still holds <!--: - trailing space"),
        (whole("- maybe line <!-- task_by_command: maybe -->\n"), "still holds <!--: - maybe line"),
        (whole("- new line <!-- deployment: cloud -->\n"), "still holds <!--: - new line <!-- deployment: cloud -->"),
        (whole("- tight line<!-- task_by_command: no -->\n"), "still holds <!--"),
        (whole(f"- an <!-- aside{BY_TOOL}\n"), "still holds <!--: - an <!-- aside"),
        (whole("- an <!-- aside --> in text\n"), "still holds <!--"),
    ],
)
def test_stops_on_a_role_file_it_does_not_read(tmp_path: Path, text: str, why: str) -> None:
    done = cut(tmp_path, text)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
    assert "role prompt unavailable" in done.stderr


def test_a_common_part_keeps_its_approve_variant_and_drops_its_comment_variant(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", f"## In every role\n\n- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "## In every role\n\n- plain\n- approve line\n"


def test_a_stray_comment_in_a_common_part_stops(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", "## In every role\n\n- an <!-- aside --> in text\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--" in done.stderr
    assert "role prompt unavailable" in done.stderr


def test_filter_uses_the_last_opener_when_openers_share_a_space(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", f"keep\nhide <!--{BY_COMMAND}\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "keep\n"


def test_filter_handles_a_long_line_with_a_closer_and_no_opener(tmp_path: Path) -> None:
    part = tmp_path / "part.md"
    _ = part.write_text("x" * 80_000 + " -->\n", encoding="utf-8")
    done = subprocess.run(["bash", str(SCRIPT), "--approve", str(part)], capture_output=True, timeout=5)
    assert done.returncode == 0, done.stderr
    assert done.stdout == part.read_bytes()


def test_filter_handles_a_long_line_with_overlapping_openers(tmp_path: Path) -> None:
    part = tmp_path / "part.md"
    _ = part.write_text("hide" + " <!--" * 400_000 + BY_COMMAND + "\nkeep\n", encoding="utf-8")
    done = subprocess.run(["bash", str(SCRIPT), "--approve", str(part)], capture_output=True, timeout=5)
    assert done.returncode == 0, done.stderr
    assert done.stdout == b"keep\n"


@pytest.mark.parametrize(
    ("mode", "text", "kept"),
    [
        (
            "--approve",
            f"“Hand off” it.\n- the task’s tool{BY_TOOL}\n- the task’s command{BY_COMMAND}\n",
            "“Hand off” it.\n- the task’s tool\n",
        ),
        (
            "--cut",
            whole(f"- the task’s tool{BY_TOOL}\n“Hand off” it.\n"),
            "# Reviewer\n\n## Principles\n\n- the task’s tool\n“Hand off” it.\n\n",
        ),
    ],
)
def test_filter_reads_unicode_prose_in_the_c_locale(tmp_path: Path, mode: str, text: str, kept: str) -> None:
    part = tmp_path / "part.md"
    _ = part.write_text(text, encoding="utf-8")
    env = {**os.environ, "LC_ALL": "C"}
    done = subprocess.run(["bash", str(SCRIPT), mode, str(part)], capture_output=True, env=env)
    assert done.returncode == 0, done.stderr
    assert done.stdout == kept.encode("utf-8")


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("keep <!-- task_by_command -->", "still holds <!--: keep <!-- task_by_command -->"),
        ("keep <!-- task_by_command:  -->", "still holds <!--: keep <!-- task_by_command:  -->"),
        ("<!-- -->", "still holds <!--"),
        ("keep <!-- -->", "still holds <!--"),
        (f"keep <!--{BY_TOOL}", "still holds <!--: keep <!--"),
        (f"keep{BY_TOOL}\r", "still holds <!--"),
    ],
)
def test_filter_refuses_lines_with_comments_legion_would_leave(tmp_path: Path, line: str, message: str) -> None:
    done = run(tmp_path, "--approve", f"plain text\n{line}\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert message in done.stderr


def test_filter_keeps_a_bare_closing_delimiter_and_carriage_return(tmp_path: Path) -> None:
    part = tmp_path / "part.md"
    _ = part.write_bytes(f" -->\nplain\r\nI’m here{BY_TOOL}\n".encode("utf-8"))
    done = subprocess.run(["bash", str(SCRIPT), "--approve", str(part)], capture_output=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout == " -->\nplain\r\nI’m here\n".encode("utf-8")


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
        layout: Layout, script: Path = SCRIPT, *, role: str = "# Implementer\n", common: str = "# Common\n"
    ) -> subprocess.CompletedProcess[str]:
        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        _ = (role_dir / "common.md").write_text("\n" if layout == "blank-common" else common)
        if role_dir == raw:
            role += "\n## Working with Legion\n\n- daemon step\n"
        _ = (role_dir / "implementer.md").write_text("\n" if layout == "blank-role" else role)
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
            ["bash", str(script), "implement", LEGION_COMMIT], capture_output=True, text=True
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
        _ = (tmp_path / "skill" / "assets" / "interactive.md").write_text(mechanics)
    return script


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_appends_the_skill_mechanics(legion: ServeLegion, layout: Layout) -> None:
    done = legion(layout)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n{MECHANICS.read_text()}"


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_filters_markers_in_the_skill_mechanics(legion: ServeLegion, tmp_path: Path, layout: Layout) -> None:
    mechanics = f"I’m here{BY_TOOL}\nremove <!--{BY_COMMAND}\n"
    done = legion(layout, skill_copy(tmp_path, mechanics))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Common\n\n# Implementer\n\nI’m here\n"


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_a_role_part_keeps_its_task_by_tool_variant(legion: ServeLegion, layout: Layout) -> None:
    done = legion(layout, role=f"# Implementer\n\n- by tool{BY_TOOL}\n- by command{BY_COMMAND}\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n- by tool\n\n{MECHANICS.read_text()}"


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_a_common_part_keeps_its_task_by_tool_variant(legion: ServeLegion, layout: Layout) -> None:
    done = legion(layout, common=f"# Common\n\n- common tool{BY_TOOL}\n- common command{BY_COMMAND}\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n- common tool\n\n# Implementer\n\n{MECHANICS.read_text()}"


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_a_role_part_with_a_marker_legion_does_not_know_prints_no_brief(legion: ServeLegion, layout: Layout) -> None:
    done = legion(layout, role=f"# Implementer\n\n- by tool{BY_TOOL}\n- new line <!-- deployment: cloud -->\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--: - new line <!-- deployment: cloud -->" in done.stderr


@pytest.mark.parametrize(
    ("layout", "part", "path"),
    [
        ("core", "common", "core/common.md"),
        ("whole", "common", "/common.md"),
        ("core", "role", "core/implementer.md"),
        ("whole", "role", "/implementer.md"),
    ],
)
def test_a_part_whose_lines_legion_drops_prints_no_brief(
    legion: ServeLegion, layout: Layout, part: str, path: str
) -> None:
    dropped = f"- only by command{BY_COMMAND}\n"
    done = legion(layout, common=dropped) if part == "common" else legion(layout, role=dropped)
    assert done.returncode == 1
    assert done.stdout == ""
    assert f"{path} has no text for approve" in done.stderr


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
