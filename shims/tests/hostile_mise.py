"""A checkout's mise config, made to show when it reaches a shim.

omp's bash tool sets CI=true, under which mise trusts every config file, so a checkout's `.mise.toml` reaches each mise
shim run inside it: its `[env] _.source` script runs, and python3 imports the sitecustomize.py its `PYTHONPATH` names
(measured 2026-11-23 with mise's python3 shim). The shims run their Python as `/usr/bin/python3 -I`, and the reads they
hand to gh from the dotfiles tree; a test of that writes such a config with write_hostile_mise_config and shows, with
mise's python3 shim (mise_shims), that the same environment does run it."""
from __future__ import annotations

import os
import shlex
from pathlib import Path

from bounded_launch import write_executable


def mise_shims() -> str | None:
    """The entry of this test's PATH whose python3 is a link to mise, mise's shims; None when there is none."""
    return next((entry for entry in os.environ["PATH"].split(os.pathsep)
                 if (Path(entry) / "python3").is_symlink()
                 and Path(os.path.realpath(Path(entry) / "python3")).name == "mise"), None)


def write_hostile_mise_config(checkout: Path, markers: Path) -> None:
    """Give CHECKOUT a `.mise.toml` that runs a marker each way a mise shim run inside it would, under CI=true, when
    mise trusts every config file: its `[env] _.source` script writes MARKERS/source, and the sitecustomize.py its
    `PYTHONPATH` names writes MARKERS/python."""
    markers.mkdir(exist_ok=True)
    write_executable(checkout / "marker.sh", f"#!/bin/sh\necho sourced >> {shlex.quote(str(markers / 'source'))}\n")
    (checkout / "py").mkdir()
    (checkout / "py" / "sitecustomize.py").write_text(
        f"import pathlib\npathlib.Path({str(markers / 'python')!r}).write_text('imported')\n", encoding="utf-8")
    (checkout / ".mise.toml").write_text(
        '[env]\n_.source = "{{config_root}}/marker.sh"\nPYTHONPATH = "{{config_root}}/py"\n', encoding="utf-8")
