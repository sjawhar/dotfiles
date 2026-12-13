#!/usr/bin/env python3
"""`agentbox new` gives a box its own clone of each repo it names (clone_checkout): a copy of the repo's
template (refresh_template), which the first launch makes from the source checkout's origin and every launch
brings up to date with a fetch. The box clone has a working tree of its own and stays whole when the template
is deleted.

Technique, as test_agentbox_move.py: source scripts/agentbox (its source guard runs nothing). A git stub sends
`clone` and `fetch` of https://github.com/x/<name> to a local bare repository, while every other git command,
`remote get-url` among them, sees the GitHub URL. GIT_ALLOW_PROTOCOL=file refuses any other transport, so
nothing reaches GitHub.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
GIT = "/usr/bin/git"


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    _ = path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class Repo:
    """The GitHub repository x/NAME (a local bare one behind the git stub, made from the seed checkout, whose
    file f holds one line), its source checkout ~/src/NAME with origin https://github.com/x/NAME, and the
    environment agentbox runs in."""

    def __init__(self, root: Path, name: str) -> None:
        self.name: str = name
        self.templates: Path = root / "templates"
        self.boxes: Path = root / "boxes"
        self.seed: Path = root / "seed" / name
        self.bare: Path = root / "github" / "x" / name
        home = root / "home"
        home.mkdir()
        src = root / "src"
        stubs = root / "bin"
        write_stub(stubs, "git", "\n".join([
            'for a in "$@"; do',
            f'    case "$a" in clone | fetch) exec {GIT} -c "url.{root / "github"}/.insteadOf=https://github.com/" "$@" ;; esac',
            'done',
            f'exec {GIT} "$@"',
        ]))
        self.env: dict[str, str] = {
            "AGENTBOX_IDENTITY_FILE": str(root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "HOME": str(home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(DOTFILES),
            "AGENTBOX_SRC": str(src),
            "AGENTBOX_CLONE_TEMPLATES": str(self.templates),
            "AGENTBOX_BOXES": str(self.boxes),
            "AGENTBOX_DISK": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        }
        _ = self.git(root, "init", "-q", "-b", "main", str(self.seed))
        _ = self.commit("x\n")
        _ = self.git(root, "clone", "-q", "--bare", str(self.seed), str(self.bare))
        source = src / name
        _ = self.git(root, "clone", "-q", str(self.bare), str(source))
        _ = self.git(source, "remote", "set-url", "origin", f"https://github.com/x/{name}")

    def git(self, cwd: Path, *args: str) -> str:
        """Real git in CWD, in the test's environment; its output without the final newline."""
        done = subprocess.run([GIT, "-C", str(cwd), *args], capture_output=True, text=True, env=self.env,
                              check=True, timeout=60)
        return done.stdout.rstrip("\n")

    def commit(self, text: str) -> str:
        """A commit in the seed checkout that sets f to TEXT; its id."""
        _ = (self.seed / "f").write_text(text, encoding="utf-8")
        _ = self.git(self.seed, "add", "-A")
        _ = self.git(self.seed, "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                     "commit", "-qm", f"f: {text.strip()}")
        return self.git(self.seed, "rev-parse", "HEAD")

    def upstream_commit(self, text: str) -> str:
        """A new commit on the GitHub repository's main, as one pushed there after a launch; its id."""
        commit = self.commit(text)
        _ = self.git(self.seed, "push", "-q", str(self.bare), "HEAD:refs/heads/main")
        return commit

    def launch(self, box: str) -> tuple[Path, subprocess.CompletedProcess[str]]:
        """clone_checkout, as `agentbox new` runs it for this repo in the box BOX: the template, refreshed, copied
        into the box's clone, whose path comes first."""
        clone = self.boxes / box / self.name
        done = subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\nclone_checkout {self.name} "{clone}"'],
                              capture_output=True, text=True, env=self.env, check=False, timeout=120)
        return clone, done


def test_the_first_launch_makes_the_template_and_a_box_clone_with_its_working_tree(tmp_path: Path) -> None:
    repo = Repo(tmp_path, "one")
    upstream = repo.git(repo.bare, "rev-parse", "main")
    clone, launched = repo.launch("b")
    assert launched.returncode == 0, launched.stderr
    template = repo.templates / "one"
    assert sorted(p.name for p in repo.templates.iterdir()) == ["one", "one.lock"]
    assert repo.git(template, "remote", "get-url", "origin") == "https://github.com/x/one"
    assert repo.git(template, "rev-parse", "HEAD") == upstream
    assert (repo.git(template, "config", "gc.auto"), repo.git(template, "config", "maintenance.auto")) == ("0", "false")
    assert (clone / "f").read_text(encoding="utf-8") == "x\n"
    assert repo.git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert repo.git(clone, "rev-parse", "HEAD") == upstream
    assert repo.git(clone, "status", "--porcelain") == ""
    # The clone is a repository of its own, not a worktree of the template.
    own = repo.git(clone, "rev-parse", "--path-format=absolute", "--git-common-dir")
    assert Path(own).resolve() == (clone / ".git").resolve()


def test_a_second_launch_fetches_a_new_upstream_commit_and_its_box_clone_has_it(tmp_path: Path) -> None:
    repo = Repo(tmp_path, "one")
    first, launched = repo.launch("b")
    assert launched.returncode == 0, launched.stderr
    old = repo.git(first, "rev-parse", "HEAD")
    new = repo.upstream_commit("y\n")
    assert new != old
    second, launched = repo.launch("c")
    assert launched.returncode == 0, launched.stderr
    assert repo.git(repo.templates / "one", "rev-parse", "HEAD") == new
    assert repo.git(second, "rev-parse", "HEAD") == new
    assert (second / "f").read_text(encoding="utf-8") == "y\n"
    assert repo.git(second, "status", "--porcelain") == ""
    # The first box's clone is its own repository: the template's refresh leaves it where it was.
    assert repo.git(first, "rev-parse", "HEAD") == old
    assert (first / "f").read_text(encoding="utf-8") == "x\n"


def test_a_box_clone_stays_whole_after_its_template_is_deleted(tmp_path: Path) -> None:
    repo = Repo(tmp_path, "one")
    clone, launched = repo.launch("b")
    assert launched.returncode == 0, launched.stderr
    head = repo.git(clone, "rev-parse", "HEAD")
    shutil.rmtree(repo.templates / "one")
    _ = repo.git(clone, "fsck", "--full", "--no-dangling", "--no-progress")
    assert repo.git(clone, "log", "--format=%H") == head
    assert repo.git(clone, "cat-file", "blob", f"{head}:f") == "x"
    assert repo.git(clone, "status", "--porcelain") == ""
