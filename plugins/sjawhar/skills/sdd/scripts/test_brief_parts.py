"""Checks of what an sdd brief keeps of Legion's parts: brief-parts.sh --cut for a whole role file,
and --approve, the filter every part of the brief passes, for any other part such as common.md."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("brief-parts.sh")
APPROVE = " <!-- review_on_github: approve -->"
COMMENT = " <!-- review_on_github: comment -->"


def run(tmp_path: Path, mode: str, text: str) -> subprocess.CompletedProcess[str]:
    part = tmp_path / "part.md"
    part.write_text(text)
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
