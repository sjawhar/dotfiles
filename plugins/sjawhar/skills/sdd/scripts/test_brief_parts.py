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
BY_COMMAND = " <!-- task_by_command: yes -->"
NOT_BY_COMMAND = " <!-- task_by_command: no -->"
MARKED = (
    f"- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n"
    f"- report line{BY_COMMAND}\n- handoff_complete line{NOT_BY_COMMAND}\n"
)
LEGION_COMMIT = "a" * 40
LEGION_REPO = "cybermonklabs/legion"
ROLES_PATH = "packages/daemon/internal/prompts/roles"
MECHANICS = SCRIPT.parent.parent / "assets" / "interactive.md"
Mode = Literal["--cut", "--approve"]
Layout = Literal["core", "whole", "unavailable", "partial", "blank-common", "blank-role"]


class ServeLegion(Protocol):
    def __call__(self, layout: Layout, script: Path = ..., body: str = ...) -> subprocess.CompletedProcess[str]: ...


def run(tmp_path: Path, mode: Mode, text: str) -> subprocess.CompletedProcess[str]:
    part = tmp_path / "part.md"
    _ = part.write_text(text)
    return subprocess.run(["bash", str(SCRIPT), mode, str(part)], capture_output=True, text=True)


def cut(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    return run(tmp_path, "--cut", text)


def whole(above: str) -> str:
    return f"# Reviewer\n\n## Principles\n\n{above}\n## Working with Legion\n\n- daemon step\n"


def test_keeps_the_approve_and_task_by_command_variants_without_their_markers_and_drops_the_rest(
    tmp_path: Path,
) -> None:
    done = cut(tmp_path, whole(MARKED))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n- approve line\n- report line\n\n"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Reviewer\n\n- plain\n", '0 "## Working with Legion" headings'),
        (whole("- plain\n") + "## Working with Legion\n", '2 "## Working with Legion" headings'),
        ("\n## Working with Legion\n\n- daemon step\n", "no text above"),
        (whole("- maybe line <!-- review_on_github: maybe -->\n"), "names neither approve nor comment"),
        (whole("- an <!-- aside --> in text\n"), "still holds <!--"),
        (whole(MARKED + "- maybe line <!-- task_by_command: maybe -->\n"), "a task_by_command marker names neither yes nor no"),
        (whole(MARKED + f"- trailing line{BY_COMMAND} after\n"), "a task_by_command marker names neither yes nor no"),
        (whole(MARKED + "- other line <!-- other_marker: yes -->\n"), "still holds <!--"),
        (whole(MARKED + "- an <!-- aside --> in text\n"), "still holds <!--"),
    ],
)
def test_stops_on_a_role_file_it_does_not_read(tmp_path: Path, text: str, why: str) -> None:
    done = cut(tmp_path, text)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr
    assert "role prompt unavailable" in done.stderr


def test_a_common_part_keeps_its_approve_and_task_by_command_variants_and_drops_the_rest(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", f"## In every role\n\n{MARKED}")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "## In every role\n\n- plain\n- approve line\n- report line\n"


def test_a_stray_comment_in_a_common_part_stops(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", "## In every role\n\n- an <!-- aside --> in text\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--" in done.stderr
    assert "role prompt unavailable" in done.stderr


@pytest.mark.parametrize(
    "markers",
    [
        pytest.param(BY_COMMAND + BY_COMMAND, id="two-kept-markers"),
        pytest.param(BY_COMMAND + NOT_BY_COMMAND, id="same-marker-name"),
        pytest.param(BY_COMMAND + COMMENT, id="different-marker-names"),
        pytest.param(" <!-- task_by_command: maybe -->" + NOT_BY_COMMAND, id="unknown-value"),
        pytest.param(" <!-- aside -->" + NOT_BY_COMMAND, id="stray-comment"),
    ],
)
def test_a_second_comment_opener_is_rejected_even_on_a_dropped_line(tmp_path: Path, markers: str) -> None:
    done = run(tmp_path, "--approve", f"- plain\n- ambiguous{markers}\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--" in done.stderr


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (f"- uses a marker{BY_COMMAND} \t\n", "names neither yes nor no"),
        (f"- uses a marker{BY_COMMAND}\r\n", "names neither yes nor no"),
        (f"- uses a marker{NOT_BY_COMMAND} after\n", "names neither yes nor no"),
        (f"- uses a marker{COMMENT} after\n", "names neither approve nor comment"),
        ("- uses a marker <!-- task_by: yes -->\n", "still holds <!--"),
        ("- uses a marker <!-- task_by_command_v2: yes -->\n", "still holds <!--"),
        ("- uses a marker <!-- task_by_comm[a]nd: yes -->\n", "still holds <!--"),
        ("- uses a marker <!-- task_by_command: y.s|no -->\n", "names neither yes nor no"),
    ],
)
def test_only_exact_marker_suffixes_are_accepted(tmp_path: Path, line: str, why: str) -> None:
    done = run(tmp_path, "--approve", line)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ""),
        (f"- daemon step{NOT_BY_COMMAND}\n", ""),
        (f"- literal [$.*?] \\n %s{BY_COMMAND}\n", "- literal [$.*?] \\n %s\n"),
    ],
)
def test_filters_each_line_independently(tmp_path: Path, text: str, expected: str) -> None:
    done = run(tmp_path, "--approve", text)
    assert done.returncode == 0, done.stderr
    assert done.stdout == expected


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

    def serve(layout: Layout, script: Path = SCRIPT, body: str = "") -> subprocess.CompletedProcess[str]:
        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        _ = (role_dir / "common.md").write_text("\n" if layout == "blank-common" else "# Common\n")
        role = "# Implementer\n" + body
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
def test_a_marked_role_file_gives_the_approve_and_task_by_command_variants(legion: ServeLegion, layout: Layout) -> None:
    done = legion(layout, body=MARKED)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n- plain\n- approve line\n- report line\n\n{MECHANICS.read_text()}"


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
