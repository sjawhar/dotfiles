"""Run the shim's private-configuration branch: omp 19.9 must read the root it makes.

omp 19.9 reads no OMP_CONFIG_ROOT; it joins PI_CONFIG_DIR to HOME (utils/src/dirs.ts
getBaseConfigRoot). The branch must name its scratch root both ways, and keep the launch's own
PI_CONFIG_DIR for the adoption that looks at the source root.
"""

import os
import subprocess
from pathlib import Path

import pytest

SHIM = Path(__file__).resolve().parents[1] / "omp"


def _branch() -> str:
    text = SHIM.read_text()
    start = text.index('root="$HOME/${PI_CONFIG_DIR:-.omp}"\n')
    end = text.index("\nfi\n", start) + len("\nfi\n")
    return text[start:end]


def _run(tmp_path: Path, profile: str, extra: dict[str, str]) -> dict[str, str]:
    home = tmp_path / "home"
    source = home / ".omp" if "PI_CONFIG_DIR" not in extra else home / extra["PI_CONFIG_DIR"]
    for agent in (source / "agent", source / "profiles" / "p1" / "agent"):
        agent.mkdir(parents=True)
        _ = (agent / "config.yml").write_text(f"source: {agent}\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    prelude = f"set -euo pipefail\n_omp_self=/elsewhere/shims/omp\nprofile={profile!r}\n"
    report = "\nenv -0\n"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "DOTFILES_DIR": str(tmp_path / "checkout"),
           "TMPDIR": str(scratch), **extra}
    proc = subprocess.run(["/bin/bash", "-c", prelude + _branch() + report], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    return dict(item.split("=", 1) for item in proc.stdout.split("\0") if "=" in item)


@pytest.mark.parametrize("profile", ["", "p1"])
@pytest.mark.parametrize("extra", [{}, {"PI_CONFIG_DIR": ".omp-alt"}])
def test_private_root_is_the_root_omp_19_9_reads(tmp_path: Path, profile: str, extra: dict[str, str]) -> None:
    got = _run(tmp_path, profile, extra)
    root = Path(got["OMP_CONFIG_ROOT"])
    assert root.parent == tmp_path / "scratch"
    # What omp 19.9 computes: path.join(os.homedir(), PI_CONFIG_DIR).
    assert os.path.normpath(os.path.join(got["HOME"], got["PI_CONFIG_DIR"])) == str(root)
    agent = root / "profiles" / profile / "agent" if profile else root / "agent"
    source = tmp_path / "home" / extra.get("PI_CONFIG_DIR", ".omp")
    expected = source / "profiles" / profile / "agent" if profile else source / "agent"
    assert (agent / "config.yml").read_text() == f"source: {expected}\n"


@pytest.mark.parametrize("extra", [{}, {"PI_CONFIG_DIR": ".omp-alt"}])
def test_adoption_keeps_the_launch_config_dir(tmp_path: Path, extra: dict[str, str]) -> None:
    got = _run(tmp_path, "", extra)
    assert got["DOTFILES_OMP_ADOPTION_CONFIG_DIR"] == extra.get("PI_CONFIG_DIR", "")
    assert got["DOTFILES_OMP_ADOPTION_ROOT"] == ""
