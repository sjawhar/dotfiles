"""A bind whose parent is bound is not a lost bind.

`restart-registry-check` compares each entry's resume line with the 2026-11-04 restart that
worked, and reports binds that command had and the entry lacks. It compared the two path lists
literally, so an owner who replaced twelve sibling binds with their one parent -- a tidier entry
that gives the box exactly the same files -- was told twelve binds were missing.

On 2026-11-05 that cost three lanes a round each, and each had to prove the same thing by hand:
a deploy lane's twelve paths under `/work-ext4/sami`, a host's own work filesystem, PROCS's worktree under
`/mnt/nvme/sami/wt`, TASKCOACH's under `/mnt/durable/sami`. A box mounts a `--dir` at its own
absolute path, so binding a parent shows every child under it, and `findmnt -T` on each child
answered with the parent's device every time. Eleven drift reports became six, and the six that
remain are real.

The check is advice to an owner, so a false report is not harmless: the owners who answered it
carefully are exactly the ones who will stop reading it when it cries wolf.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "restart-registry-check"


def load():
    spec = importlib.util.spec_from_loader(
        "restart_registry_check",
        importlib.machinery.SourceFileLoader("restart_registry_check", str(SCRIPT)),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_child_of_a_bound_parent_is_covered():
    mod = load()
    assert mod.covered_by("/work-ext4/sami/roll/repin46/pc", {"/work-ext4/sami"})
    assert mod.covered_by("/mnt/nvme/sami/wt/procs-forkwait", {"/mnt/nvme/sami/wt"})


def test_an_unrelated_path_is_not_covered():
    mod = load()
    assert not mod.covered_by("/mnt/nvme/sami/cutover", {"/mnt/nvme/sami/wt"})
    assert not mod.covered_by("/mnt/nvme/sami/wt-other", {"/mnt/nvme/sami/wt"})


def test_a_path_does_not_cover_itself():
    """Self-coverage would hide a bind that is genuinely gone from a rewritten entry."""
    mod = load()
    assert not mod.covered_by("/mnt/nvme/sami/wt", {"/mnt/nvme/sami/wt"})


def test_drift_reports_the_bind_that_is_really_lost_and_not_the_covered_one():
    mod = load()
    good = {
        "s1": (
            "x",
            "agentbox new --dir /work-ext4/sami/roll --dir /mnt/nvme/sami/gone -- omp",
            "/home/sami",
        )
    }
    entry = {
        "session": "s1",
        "resume": "agentbox new --dir /work-ext4/sami -- omp",
        "cwd": "/home/sami",
    }
    out = mod.drift(entry, good)
    assert len(out) == 1, out
    assert "/mnt/nvme/sami/gone" in out[0]
    assert "/work-ext4/sami/roll" not in out[0]


def test_a_path_every_box_has_is_never_reported_lost():
    """`~/src`, the durable directory and the dotfiles are in every box without a --dir."""
    mod = load()
    good = {"s1": ("x", f"agentbox new --dir {mod.HOME}/src/repo -- omp", None)}
    entry = {"session": "s1", "resume": "agentbox new --dir /mnt/nvme/sami/x -- omp"}
    assert mod.drift(entry, good) == []


SID = "01a10000-0000-7000-8000-000000000001"
WORK_PATH = "/work-ext4/sami/notes/plan"
MNT_PATH = "/mnt/nvme/sami/notes/plan"


def check(tmp_path: Path, *, overlay: str | None, env_roots: str = "", private_mounts: str | None = "",
          other_mounts: dict[str, str] | None = None, public_mounts: str | None = None,
          after: str = "") -> subprocess.CompletedProcess[str]:
    """The script, run on one auto_restart entry whose box has no bind for WORK_PATH or MNT_PATH, both named on its
    after= line with AFTER; with a private overlay whose env.sh holds OVERLAY (None: no overlay), whose
    agentbox/mounts holds PRIVATE_MOUNTS (None: the overlay lacks that file) and whose agentbox/ holds OTHER_MOUNTS
    (file name: text), the public agentbox/mounts holding PUBLIC_MOUNTS (None: no such file), and
    RESTART_REGISTRY_ROOTS set to ENV_ROOTS in the environment."""
    registry, good, home, dot = (tmp_path / name for name in ("registry", "good", "home", "dotfiles"))
    for d in (registry, good, home, dot):
        d.mkdir()
    _ = (registry / f"{SID}.entry").write_text(
        f"session={SID}\nresume=agentbox new repo -- omp --resume {SID}\nafter=read {WORK_PATH} and {MNT_PATH}{after}\n")
    if overlay is not None:
        (dot / ".secrets" / "dotfiles" / "agentbox").mkdir(parents=True)
        _ = (dot / ".secrets" / "dotfiles" / "env.sh").write_text(overlay)
        if private_mounts is not None:
            _ = (dot / ".secrets" / "dotfiles" / "agentbox" / "mounts").write_text(private_mounts)
        for name, text in (other_mounts or {}).items():
            _ = (dot / ".secrets" / "dotfiles" / "agentbox" / name).write_text(text)
    if public_mounts is not None:
        (home / ".dotfiles" / "agentbox").mkdir(parents=True)
        _ = (home / ".dotfiles" / "agentbox" / "mounts").write_text(public_mounts)
    env = {**os.environ, "HOME": str(home), "DOTFILES_DIR": str(dot), "RESTART_REGISTRY_ROOTS": env_roots}
    return subprocess.run([sys.executable, str(SCRIPT), "--registry", str(registry), "--known-good", str(good)],
                          env=env, capture_output=True, text=True, timeout=60, check=False)


def unseen(done: subprocess.CompletedProcess[str]) -> str:
    return done.stdout.split("AFTER-LINE PATHS", 1)[1].split("No known-good restart", 1)[0]


def test_the_overlays_roots_extend_the_after_paths(tmp_path: Path):
    done = check(tmp_path, overlay="RESTART_REGISTRY_ROOTS=/work-ext4:/work-xfs\n")
    assert done.returncode == 0, done.stderr
    assert WORK_PATH in unseen(done) and MNT_PATH in unseen(done), done.stdout
    assert "private overlay" not in done.stderr


def test_the_callers_roots_win_over_the_overlay(tmp_path: Path):
    done = check(tmp_path, overlay="RESTART_REGISTRY_ROOTS=/elsewhere\n", env_roots="/work-ext4")
    assert done.returncode == 0, done.stderr
    assert WORK_PATH in unseen(done), done.stdout
    assert "private overlay" not in done.stderr


def test_without_the_overlay_the_generic_roots_alone_and_one_sentence(tmp_path: Path):
    done = check(tmp_path, overlay=None)
    assert done.returncode == 0, done.stderr
    assert MNT_PATH in unseen(done), "the generic roots are not read, so the next check cannot fail"
    assert WORK_PATH not in unseen(done), done.stdout
    lines = done.stderr.splitlines()
    assert len(lines) == 1, done.stderr
    assert "RESTART_REGISTRY_ROOTS" in lines[0] and "comes from the private overlay at" in lines[0]
    assert "agentbox/mounts" in lines[0], lines[0]


def test_an_overlay_without_the_name_is_the_generic_roots_alone(tmp_path: Path):
    done = check(tmp_path, overlay="OTHER=1\n")
    assert WORK_PATH not in unseen(done) and MNT_PATH in unseen(done), done.stdout
    assert len(done.stderr.splitlines()) == 1, done.stderr


HOME_PATHS = " ~/private-share/notes/plan ~/public-share/notes/plan ~/nowhere/notes/plan"


def test_the_overlays_mounts_cover_their_rows_beside_the_public_ones(tmp_path: Path):
    """A relative row is a home path; an absolute row, a host path the overlay names, is its own path."""
    done = check(tmp_path, overlay="RESTART_REGISTRY_ROOTS=/work-ext4\n",
                 private_mounts="rw private-share\nrw /mnt/nvme/sami/notes/\n", public_mounts="ro public-share/\n",
                 after=HOME_PATHS)
    home = tmp_path / "home"
    assert done.returncode == 0, done.stderr
    assert f"{home}/nowhere/notes/plan" in unseen(done), "a path under no row is not reported, so the rest cannot fail"
    assert WORK_PATH in unseen(done), done.stdout
    assert f"{home}/private-share" not in unseen(done), done.stdout
    assert f"{home}/public-share" not in unseen(done), done.stdout
    assert MNT_PATH not in unseen(done), done.stdout
    assert "private overlay" not in done.stderr


def test_each_overlay_mounts_file_counts_and_each_is_optional(tmp_path: Path):
    """The overlay may keep its rows in agentbox/mounts.<name> files with no agentbox/mounts at all; a file whose
    name only starts like one (mountsfoo) is not read."""
    done = check(tmp_path, overlay="RESTART_REGISTRY_ROOTS=/work-ext4\n", private_mounts=None,
                 other_mounts={"mounts.work": "rw private-share\nrw /mnt/nvme/sami/notes\n",
                               "mountsfoo": "rw nowhere\n"},
                 public_mounts="ro public-share/\n", after=HOME_PATHS)
    home = tmp_path / "home"
    assert done.returncode == 0, done.stderr
    assert f"{home}/nowhere/notes/plan" in unseen(done), done.stdout
    assert f"{home}/private-share" not in unseen(done), done.stdout
    assert f"{home}/public-share" not in unseen(done), done.stdout
    assert MNT_PATH not in unseen(done), done.stdout
    assert "private overlay" not in done.stderr


def test_an_overlay_without_mounts_keeps_the_public_rows_and_says_so_once(tmp_path: Path):
    done = check(tmp_path, overlay="RESTART_REGISTRY_ROOTS=/work-ext4\n", private_mounts=None,
                 public_mounts="ro public-share/\n", after=HOME_PATHS)
    home = tmp_path / "home"
    assert done.returncode == 0, done.stderr
    assert f"{home}/private-share/notes/plan" in unseen(done), done.stdout
    assert f"{home}/nowhere/notes/plan" in unseen(done), done.stdout
    assert f"{home}/public-share" not in unseen(done), done.stdout
    lines = done.stderr.splitlines()
    assert len(lines) == 1, done.stderr
    assert "agentbox/mounts" in lines[0] and "comes from the private overlay at" in lines[0], lines[0]
    assert "RESTART_REGISTRY_ROOTS" not in lines[0], lines[0]
