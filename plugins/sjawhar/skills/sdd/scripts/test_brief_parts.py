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
YES = " <!-- task_by_command: yes -->"
NO = " <!-- task_by_command: no -->"
YES_TEXT = "   After pushing, follow the task’s completion instructions. Give the exact pushed revision."
BY_COMMAND = (
    "   After pushing, follow the task’s completion instructions. For the built-in implementer, call"
    f" `handoff_complete` with your `implement` handoff as `report`. Give the exact pushed revision.{NO}\n"
    f"{YES_TEXT}{YES}\n"
)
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


def test_keeps_the_approve_variant_without_its_marker_and_drops_the_rest(tmp_path: Path) -> None:
    done = cut(tmp_path, whole(f"- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "# Reviewer\n\n## Principles\n\n- plain\n- approve line\n\n"


def test_keeps_both_kept_variants_without_their_markers_and_drops_both_others(tmp_path: Path) -> None:
    done = cut(tmp_path, whole(f"- plain\n- approve line{APPROVE}\n- comment line{COMMENT}\n{BY_COMMAND}- last\n"))
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Reviewer\n\n## Principles\n\n- plain\n- approve line\n{YES_TEXT}\n- last\n\n"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Reviewer\n\n- plain\n", '0 "## Working with Legion" headings'),
        (whole("- plain\n") + "## Working with Legion\n", '2 "## Working with Legion" headings'),
        ("\n## Working with Legion\n\n- daemon step\n", "no text above"),
        (whole("- maybe line <!-- review_on_github: maybe -->\n"), "names neither approve nor comment"),
        (whole("- maybe line <!-- task_by_command: maybe -->\n"), "names neither yes nor no"),
        (whole(f"- yes line{YES} and more\n"), "names neither yes nor no"),
        (whole(f"- no line{NO} and more\n"), "names neither yes nor no"),
        (whole(f"- yes line{YES} \n"), "names neither yes nor no"),
        (whole(f"- approve line{APPROVE} and more\n"), "names neither approve nor comment"),
        (whole(f"- comment line{COMMENT} and more\n"), "names neither approve nor comment"),
        (whole("- launcher line <!-- run_by_launcher: yes -->\n"), "still holds <!--"),
        (whole(f"- two markers{YES}{APPROVE}\n"), "still holds <!--"),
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


def test_a_common_part_keeps_its_task_by_command_yes_variant_and_drops_its_no_variant(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", f"## In every role\n\n- plain\n{BY_COMMAND}- last\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"## In every role\n\n- plain\n{YES_TEXT}\n- last\n"


def test_a_stray_comment_in_a_common_part_stops(tmp_path: Path) -> None:
    done = run(tmp_path, "--approve", "## In every role\n\n- an <!-- aside --> in text\n")
    assert done.returncode == 1
    assert done.stdout == ""
    assert "still holds <!--" in done.stderr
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
        layout: str, script: Path = SCRIPT, role: str = "# Implementer\n", common: str = "# Common\n"
    ) -> subprocess.CompletedProcess[str]:
        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        _ = (role_dir / "common.md").write_text("\n" if layout == "blank-common" else common, encoding="utf-8")
        if role_dir == raw:
            role += "\n## Working with Legion\n\n- daemon step\n"
        _ = (role_dir / "implementer.md").write_text("\n" if layout == "blank-role" else role, encoding="utf-8")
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
        _ = (tmp_path / "skill" / "assets" / "interactive.md").write_text(mechanics)
    return script


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_appends_the_skill_mechanics(legion: ServeLegion, layout: str) -> None:
    done = legion(layout)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n{MECHANICS.read_text()}"


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_the_implement_brief_keeps_the_task_by_command_yes_line_and_names_no_handoff_complete(
    legion: ServeLegion, layout: str
) -> None:
    common = f"# Common\n\n- common yes{YES}\n- common no{NO}\n- common approve{APPROVE}\n- common comment{COMMENT}\n"
    done = legion(layout, role=f"# Implementer\n\n{BY_COMMAND}", common=common)
    assert done.returncode == 0, done.stderr
    brief = f"# Common\n\n- common yes\n- common approve\n\n# Implementer\n\n{YES_TEXT}\n\n"
    assert done.stdout == brief + MECHANICS.read_text()
    assert "handoff_complete" not in done.stdout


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
