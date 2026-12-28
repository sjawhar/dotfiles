"""scripts/pin-check: knives is mise.toml's pin, and mise has every pin of mise.toml installed.

Stand-in `knives` and `mise` on PATH: knives prints KNIVES_VERSION; `mise ls --missing`, run in the
checkout, prints MISE_MISSING and records the directory it ran in."""

import subprocess
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
PIN_CHECK = DOTFILES / "scripts" / "pin-check"
PIN_LINE = '"github:sjawhar/knives" = "3.2.2"\n'


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("knives", 'echo "knives ${KNIVES_VERSION:-3.2.2}"\n'),
        ("mise", '[ "$*" = "ls --missing" ] || exit 2\npwd >"$MISE_RAN_IN"\nprintf "%s" "${MISE_MISSING:-}"\n'),
    ):
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\n{body}")
        tool.chmod(0o755)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "mise.toml").write_text(f"[tools]\n{PIN_LINE}jq = \"1.7\"\n")
    (tmp_path / "home").mkdir()
    return tmp_path


def pin_check(tree: Path, *args: str, dotfiles: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    base = {"PATH": f"{tree / 'bin'}:/usr/bin:/bin", "HOME": str(tree / "home"), "MISE_RAN_IN": str(tree / "mise-ran-in")}
    if dotfiles is not None:
        base["DOTFILES_DIR"] = str(dotfiles)
    return subprocess.run([str(PIN_CHECK), *args], env=base | env, capture_output=True, text=True, timeout=60, check=False)


def test_both_lines_pass(tree: Path) -> None:
    result = pin_check(tree, dotfiles=tree / "checkout")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [
        "ok   knives: knives 3.2.2 (the mise.toml pin)",
        "ok   mise: every pin in mise.toml is installed",
    ]
    assert (tree / "mise-ran-in").read_text().strip() == str(tree / "checkout")


def test_a_knives_off_its_pin_fails(tree: Path) -> None:
    result = pin_check(tree, dotfiles=tree / "checkout", KNIVES_VERSION="3.2.1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL knives: want 'knives 3.2.2', got: knives 3.2.1" in result.stdout.splitlines()


def test_a_mise_toml_without_the_knives_pin_fails(tree: Path) -> None:
    (tree / "checkout" / "mise.toml").write_text('[tools]\njq = "1.7"\n')
    result = pin_check(tree, dotfiles=tree / "checkout")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL knives: want 'knives ', got: knives 3.2.2" in result.stdout.splitlines()


def test_a_missing_pin_fails(tree: Path) -> None:
    result = pin_check(tree, dotfiles=tree / "checkout", MISE_MISSING="jq 1.7\nyq 4.44\n")
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[1] == "FAIL mise ls --missing: jq 1.7;yq 4.44;"


def test_the_checkout_defaults_to_home_dotfiles(tree: Path) -> None:
    dotfiles = tree / "home" / ".dotfiles"
    dotfiles.mkdir()
    (dotfiles / "mise.toml").write_text('[tools]\n"github:sjawhar/knives" = "3.2.1"\n')
    result = pin_check(tree)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL knives: want 'knives 3.2.1', got: knives 3.2.2" in result.stdout.splitlines()
    assert (tree / "mise-ran-in").read_text().strip() == str(dotfiles)


def test_an_argument_is_refused(tree: Path) -> None:
    result = pin_check(tree, "--pins", dotfiles=tree / "checkout")
    assert (result.returncode, result.stdout, result.stderr) == (2, "", "usage: pin-check\n")
