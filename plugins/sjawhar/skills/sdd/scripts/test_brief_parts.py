"""Checks of the Legion parts that brief-parts.sh fetches and keeps in a worker brief."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("brief-parts.sh")
APPROVE = " <!-- review_on_github: approve -->"
COMMENT = " <!-- review_on_github: comment -->"
LEGION_COMMIT = "a" * 40
LEGION_REPO = "cybermonklabs/legion"
ROLES_PATH = "packages/daemon/internal/prompts/roles"
REMOTE_MECHANICS = "## How you run\n\n- Text from Legion's mechanics fragment.\n"
ServeLegion = Callable[..., subprocess.CompletedProcess[str]]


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


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Reviewer\n\n- plain\n", '0 "## Working with Legion" headings'),
        (whole("- plain\n") + "## Working with Legion\n", '2 "## Working with Legion" headings'),
        ("\n## Working with Legion\n\n- daemon step\n", "no text above"),
        (whole("- maybe line <!-- review_on_github: maybe -->\n"), "names neither approve nor comment"),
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


def test_no_local_worker_mechanics_copy() -> None:
    assert not os.path.lexists(SCRIPT.parent.parent / "references" / "worker-mechanics.md")


@pytest.fixture
def legion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ServeLegion:
    # Unknown URLs return 404, including a wrong commit.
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
        layout: str, mechanics: str | None, prompts_mechanics: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        raw = tmp_path / f"raw.githubusercontent.com/{LEGION_REPO}/{LEGION_COMMIT}/{ROLES_PATH}"
        role_dir = raw if layout in {"whole", "unavailable"} else raw / "core"
        role_dir.mkdir(parents=True)
        _ = (role_dir / "common.md").write_text("\n" if layout == "blank-common" else "# Common\n")
        role = "# Implementer\n"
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
        if mechanics is not None:
            (raw / "mechanics").mkdir()
            _ = (raw / "mechanics" / "interactive.md").write_text(mechanics)
        if prompts_mechanics is not None:
            _ = (raw.parent / "interactive.md").write_text(prompts_mechanics)
        return subprocess.run(
            ["bash", str(SCRIPT), "implement", LEGION_COMMIT], capture_output=True, text=True
        )

    return serve


@pytest.mark.parametrize("layout", ["core", "whole"])
def test_appends_legion_mechanics_at_the_role_commit(legion: ServeLegion, layout: str) -> None:
    done = legion(layout, REMOTE_MECHANICS)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n{REMOTE_MECHANICS}"


def test_reads_the_mechanics_moved_out_of_roles_first(legion: ServeLegion) -> None:
    moved = "## How you run\n\n- Text from Legion's moved mechanics file.\n"
    done = legion("core", REMOTE_MECHANICS, moved)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n{moved}"


def test_reads_the_moved_mechanics_alone(legion: ServeLegion) -> None:
    done = legion("whole", None, REMOTE_MECHANICS)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"# Common\n\n# Implementer\n\n{REMOTE_MECHANICS}"


def test_core_fetch_error_does_not_fall_back_to_whole_layout(legion: ServeLegion) -> None:
    done = legion("unavailable", REMOTE_MECHANICS)
    assert done.returncode == 1
    assert done.stdout == ""
    assert "core/common.md (HTTP 503)" in done.stderr


def test_core_body_read_error_prints_no_brief(legion: ServeLegion) -> None:
    done = legion("partial", REMOTE_MECHANICS)
    assert done.returncode == 1
    assert done.stdout == ""
    assert "core/common.md (could not read response body)" in done.stderr


@pytest.mark.parametrize(("layout", "path"), [("blank-common", "common.md"), ("blank-role", "implementer.md")])
def test_blank_core_part_prints_no_brief(legion: ServeLegion, layout: str, path: str) -> None:
    done = legion(layout, REMOTE_MECHANICS)
    assert done.returncode == 1
    assert done.stdout == ""
    assert f"core/{path} (HTTP 200, blank body)" in done.stderr


@pytest.mark.parametrize(
    ("mechanics", "why"),
    [
        (None, "HTTP 404"),
        ("", "empty body"),
        ("\n\t \n", "blank body"),
        (f"- for comment-only projects{COMMENT}\n", "no text for approve"),
    ],
)
def test_unavailable_legion_mechanics_prints_no_brief(
    legion: ServeLegion, mechanics: str | None, why: str
) -> None:
    done = legion("core", mechanics)
    assert done.returncode == 1
    assert done.stdout == ""
    assert "mechanics/interactive.md" in done.stderr
    assert why in done.stderr
