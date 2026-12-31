#!/usr/bin/env python3
"""scripts/dotfiles-sync --here and scripts/dotfiles-publish on a jj checkout: a refused sync or
publish leaves the working copy as it was, and a publish pushes the commit as it is after its
rebase, whether it is named by change id or commit id.

The working tree of ~/.dotfiles is production: every session and user unit reads it, and it always
holds other sessions' uncommitted edits. A sync whose working-copy change conflicts with origin's
main, or a publish whose commit (or the working copy above it) does, must refuse before it touches
a file on disk, so no session ever reads jj's conflict markers. One that does not conflict moves
onto main. On 2026-11-02 at 11:59Z the publish steps run by hand (`jj rebase -s <commit> -d
main@origin`) conflicted and left markers in shims/gh for 20 seconds.
"""

from __future__ import annotations

import json
import fcntl
import os
import re
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

SYNC = Path(__file__).resolve().parents[1] / "dotfiles-sync"
FAKE_GH = Path(__file__).resolve().with_name("fake_gh.py")


def real_binary(name: str) -> str:
    """The tool itself, not a shim: the test runs under a HOME of its own, where shims break."""
    found = subprocess.run(["mise", "which", name], capture_output=True, text=True)
    if found.returncode == 0 and found.stdout.strip():
        return found.stdout.strip()
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "shims" not in p)
    located = shutil.which(name, path=path)
    if not located:
        raise unittest.SkipTest(f"{name} is not installed")
    return located


def kill_session(sid: int) -> None:
    """SIGKILL every process left in session SID: a stand-in's sleep, and a timeout that made a
    process group of its own in it."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if os.getsid(int(entry.name)) == sid:
                os.kill(int(entry.name), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class DotfilesCheckout(unittest.TestCase):
    """An origin, a plain clone that pushes to it as another machine, and the colocated jj
    checkout under a HOME of its own that the script under test works in."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name in ("jj", "git"):
            (bin_dir / name).symlink_to(real_binary(name))
        for name in ("mise", "bun"):
            stand_in = bin_dir / name
            stand_in.write_text("#!/bin/sh\nexit 0\n")
            stand_in.chmod(0o755)
        (bin_dir / "gh").symlink_to(FAKE_GH)
        self.gh_state = root / "gh-state.json"
        self.home = root / "home"
        self.home.mkdir()
        jj_config = root / "jj.toml"
        jj_config.write_text('[user]\nname = "Test"\nemail = "test@example.com"\n[signing]\nbehavior = "drop"\n')
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "JJ_CONFIG": str(jj_config),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "DOTFILES_PUBLISH_RETRY_SLEEP": "0",
        }
        self.origin = root / "origin.git"
        self.env["FAKE_GH_ORIGIN"] = str(self.origin)
        self.env["FAKE_GH_STATE"] = str(self.gh_state)
        self.run_ok("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.upstream = root / "upstream"
        self.run_ok("git", "clone", "-q", str(self.origin), str(self.upstream))
        (self.upstream / "shared.txt").write_text("base\n")
        (self.upstream / "other.txt").write_text("base\n")
        (self.upstream / "wip.txt").write_text("base\n")
        self.commit_upstream("base")
        self.checkout = self.home / ".dotfiles"
        self.run_ok("jj", "git", "clone", "--quiet", "--colocate", str(self.origin), str(self.checkout))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_ok(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(args, cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, f"{args}: {result.stderr}")
        return result.stdout

    def commit_upstream(self, message: str) -> None:
        self.run_ok("git", "add", "-A", cwd=self.upstream)
        self.run_ok("git", "commit", "-q", "-m", message, cwd=self.upstream)
        self.run_ok("git", "push", "-q", "origin", "HEAD:main", cwd=self.upstream)

    def jj(self, *args: str) -> str:
        return self.run_ok("jj", *args, cwd=self.checkout)


class SyncHere(DotfilesCheckout):
    def sync(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SYNC), "--here", ""], env=self.env, capture_output=True, text=True)

    def tools(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SYNC), "--tools", str(self.checkout)], env=self.env, capture_output=True, text=True,
        )

    def test_tools_runs_claude_plugins_update_and_last_the_overlay_installer(self) -> None:
        scripts = self.checkout / "scripts"
        scripts.mkdir()
        claude = scripts / "claude-plugins-update"
        claude.write_text('#!/bin/sh\nprintf "claude %s\\n" "$DOTFILES_DIR" >>"$HOME/tools-calls"\n')
        claude.chmod(0o755)
        marker = self.home / "tools-calls"
        installer = self.checkout / ".secrets/dotfiles/install.sh"
        with self.subTest(overlay="none"):
            result = self.tools()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(marker.read_text().splitlines(), [f"claude {self.checkout}"])
            self.assertIn(
                f"tools: {self.checkout} has no .secrets/dotfiles/install.sh; nothing of the private overlay to install\n",
                result.stdout,
            )
        installer.parent.mkdir(parents=True)
        installer.write_text('printf "overlay %s\\n" "$DOTFILES_DIR" >>"$HOME/tools-calls"\nexit "${OVERLAY_RC:-0}"\n')
        with self.subTest(overlay="an installer that passes"):
            marker.unlink()
            result = self.tools()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(marker.read_text().splitlines(), [f"claude {self.checkout}", f"overlay {self.checkout}"])
            self.assertIn(f"tools: `bash .secrets/dotfiles/install.sh` passed in {self.checkout}\n", result.stdout)
        with self.subTest(overlay="an installer that fails"):
            self.env["OVERLAY_RC"] = "5"
            result = self.tools()
            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            self.assertIn("`bash .secrets/dotfiles/install.sh`", result.stderr)

    def overlay_fixture(self) -> tuple[Path, Path]:
        """~/.dotfiles/.secrets as a clone of an overlay origin, which main's .gitignore covers:
        (the overlay, a clone of its origin that pushes to it)."""
        (self.upstream / ".gitignore").write_text(".secrets/\n")
        self.commit_upstream("ignore the overlay")
        self.assertEqual(self.sync().returncode, 0)
        root = Path(self.temp_dir.name)
        origin, writer = root / "overlay.git", root / "overlay-upstream"
        self.run_ok("git", "init", "-q", "--bare", "-b", "main", str(origin))
        self.run_ok("git", "clone", "-q", str(origin), str(writer))
        self.overlay_commit(writer, "EXAMPLE_HOST=devbox\n")
        overlay = self.checkout / ".secrets"
        self.run_ok("git", "clone", "-q", str(origin), str(overlay))
        return overlay, writer

    def overlay_commit(self, writer: Path, env_sh: str) -> str:
        (writer / "dotfiles").mkdir(exist_ok=True)
        (writer / "dotfiles/env.sh").write_text(env_sh)
        self.run_ok("git", "add", "-A", cwd=writer)
        self.run_ok("git", "commit", "-q", "-m", "overlay", cwd=writer)
        self.run_ok("git", "push", "-q", "origin", "HEAD:main", cwd=writer)
        return self.run_ok("git", "rev-parse", "HEAD", cwd=writer).strip()

    def test_the_overlay_fast_forwards_before_the_checkout_moves(self) -> None:
        overlay, writer = self.overlay_fixture()
        tip = self.overlay_commit(writer, "EXAMPLE_HOST=devbox2\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), tip)
        self.assertIn(f"private overlay {overlay} on {tip[:7]}", result.stdout)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertNotIn("has no dotfiles/env.sh", result.stderr, "control: this overlay has it")

    def test_an_overlay_with_no_env_sh_is_a_note_and_the_checkout_moves(self) -> None:
        overlay, writer = self.overlay_fixture()
        self.run_ok("git", "rm", "-q", "dotfiles/env.sh", cwd=writer)
        self.run_ok("git", "commit", "-q", "-m", "an overlay from before the move", cwd=writer)
        self.run_ok("git", "push", "-q", "origin", "HEAD:main", cwd=writer)
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"private overlay {overlay} has no dotfiles/env.sh: it predates the move", result.stderr)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")

    def test_a_dirty_overlay_behind_its_upstream_is_one_line_and_the_checkout_still_moves(self) -> None:
        overlay, writer = self.overlay_fixture()
        before = self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip()
        self.overlay_commit(writer, "EXAMPLE_HOST=devbox2\n")
        (overlay / "dotfiles/env.sh").write_text("EXAMPLE_HOST=edited-here\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        main = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        with self.subTest(skip="none"):
            result = self.sync()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stderr.count(f"OVERLAY: {overlay} is behind origin/main but holds uncommitted changes"), 1, result.stderr)
            self.assertIn("so the overlay is not moved; the checkout's sync goes on.", result.stderr)
            self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
            self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
            self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), before)
            self.assertEqual((overlay / "dotfiles/env.sh").read_text(), "EXAMPLE_HOST=edited-here\n")
        with self.subTest(skip="DOTFILES_SYNC_SKIP_OVERLAY, as dotfiles-follow calls it"):
            result = subprocess.run(
                ["bash", str(SYNC), "--here", ""], env={**self.env, "DOTFILES_SYNC_SKIP_OVERLAY": "1"},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("OVERLAY", result.stderr, "the step that says it is skipped")
            self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
            self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), before)

    def test_an_overlay_whose_git_status_fails_is_one_line_and_the_checkout_still_moves(self) -> None:
        """A `git status` that fails in an overlay behind its upstream says nothing about its changes,
        so it is no clean answer: the overlay is not moved and the line names the failure. The
        checkout's sync goes on as it would with no overlay."""
        overlay, writer = self.overlay_fixture()
        before = self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip()
        self.overlay_commit(writer, "EXAMPLE_HOST=devbox2\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        main = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        stand_in = Path(self.temp_dir.name) / "bin/git"
        real = os.readlink(stand_in)
        stand_in.unlink()
        stand_in.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = -C ] && [ "$2" = "{overlay}" ] && [ "$3" = status ]; then\n'
            '  echo "fatal: index file corrupt (stand-in)" >&2\n'
            "  exit 128\n"
            "fi\n"
            f'exec "{real}" "$@"\n'
        )
        stand_in.chmod(0o755)
        control = subprocess.run(["git", "-C", str(overlay), "status", "--porcelain"], env=self.env, capture_output=True, text=True)
        self.assertEqual(control.returncode, 128, "control: the stand-in fails the overlay's status")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count(f"OVERLAY: git -C {overlay} status failed, so the overlay is not moved"), 1, result.stderr)
        self.assertIn("fatal: index file corrupt (stand-in)", result.stderr)
        self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), before)
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")

    def test_an_overlay_fetch_that_never_returns_is_one_line_and_the_checkout_still_moves(self) -> None:
        """A fetch of the overlay whose remote never answers (a stand-in that sleeps longer than the
        test's limit) stops at its deadline (DOTFILES_SYNC_OVERLAY_TIMEOUT, 20 s here): the overlay is
        not moved, one OVERLAY line says so, and the checkout's sync goes on within the limit. Before
        each overlay git call had a deadline, such a fetch held the sync lock and the checkout stayed
        on its old main. The deadline covers every overlay git call, so it must outlast a local one:
        at a load average near 70, 2 s did not. The limit is generous for the same reason: one run of
        this sync took more than 60 s."""
        overlay, writer = self.overlay_fixture()
        before = self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip()
        self.overlay_commit(writer, "EXAMPLE_HOST=devbox2\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        main = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        stand_in = Path(self.temp_dir.name) / "bin/git"
        real = os.readlink(stand_in)
        stand_in.unlink()
        stand_in.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = -C ] && [ "$2" = "{overlay}" ] && [ "$3" = fetch ]; then\n'
            "  exec sleep 600\n"
            "fi\n"
            f'exec "{real}" "$@"\n'
        )
        stand_in.chmod(0o755)
        control = subprocess.run(["timeout", "1", "git", "-C", str(overlay), "fetch", "--quiet"], env=self.env)
        self.assertEqual(control.returncode, 124, "control: the stand-in stalls the overlay's fetch")
        limit = 180
        deadline = 20
        sync = subprocess.Popen(
            ["bash", str(SYNC), "--here", ""], env={**self.env, "DOTFILES_SYNC_OVERLAY_TIMEOUT": str(deadline)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        try:
            stdout, stderr = sync.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            kill_session(sync.pid)
            stdout, stderr = sync.communicate()
            self.fail(f"the sync did not finish in {limit} s; shared.txt holds "
                      + f"{(self.checkout / 'shared.txt').read_text()!r}; it said:\n{stdout}{stderr}")
        finally:
            kill_session(sync.pid)
        self.assertEqual(sync.returncode, 0, stdout + stderr)
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), before)
        output = stdout + stderr
        self.assertEqual(output.count("OVERLAY: "), 1, output)
        self.assertIn(
            f"OVERLAY: git -C {overlay} fetch did not finish in {deadline} s, so the overlay is not moved; the checkout's sync goes on.",
            stderr,
        )

    # The three cases below, run on main 5da7740d (which had no overlay step): the unrelated change
    # exits 0 with the checkout on the new main, with or without a .secrets clone; the change to
    # secrets.env exits 1 with "CONFLICT: the working-copy change ... conflicts with main; not
    # moved", the checkout and secrets.env as they were. The overlay adds its one line and nothing else.

    def test_an_overlay_with_no_upstream_is_one_line_and_an_unrelated_change_moves_as_on_main(self) -> None:
        overlay, _ = self.overlay_fixture()
        before = self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip()
        self.run_ok("git", "branch", "--unset-upstream", cwd=overlay)
        (self.upstream / "other.txt").write_text("an unrelated change\n")
        self.commit_upstream("an unrelated change")
        main = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "an unrelated change\n")
        self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=overlay).strip(), before)
        output = result.stdout + result.stderr
        self.assertEqual(output.count("OVERLAY: "), 1, output)
        self.assertIn(f"OVERLAY: {overlay} has no upstream branch, so the overlay is not moved; the checkout's sync goes on.", result.stderr)

    def test_no_overlay_is_one_line_and_the_checkout_moves(self) -> None:
        (self.upstream / "other.txt").write_text("an unrelated change\n")
        self.commit_upstream("an unrelated change")
        main = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((result.stdout + result.stderr).count("no private overlay: "), 1, result.stdout + result.stderr)
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "an unrelated change\n")

    def test_a_change_to_a_kept_file_is_refused_as_on_main_beside_an_overlay_with_no_upstream(self) -> None:
        (self.upstream / "secrets.env").write_text("COMMITTED=1\n")
        overlay, _ = self.overlay_fixture()
        self.run_ok("git", "branch", "--unset-upstream", cwd=overlay)
        kept = self.checkout / "secrets.env"
        kept.write_text("COMMITTED=1\nWORKING_COPY=1\n")
        (self.upstream / "secrets.env").write_text("COMMITTED=2\n")
        self.commit_upstream("rotate a key")
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        result = self.sync()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("conflicts with main; not moved, nothing on disk changed", result.stderr)
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)
        self.assertEqual(kept.read_text(), "COMMITTED=1\nWORKING_COPY=1\n")
        self.assertEqual(result.stderr.count(f"OVERLAY: {overlay} has no upstream branch"), 1, result.stderr)

    def test_a_conflicting_change_is_refused_and_no_file_moves(self) -> None:
        local = self.checkout / "shared.txt"
        local.write_text("local edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")

        result = self.sync()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CONFLICT", result.stderr)
        self.assertEqual(local.read_text(), "local edit\n")
        self.assertEqual((self.checkout / "other.txt").read_text(), "base\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)
        self.assertEqual(self.jj("log", "-r", "@", "--no-graph", "-T", "conflict"), "false")
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")

    def test_a_change_that_does_not_conflict_moves_onto_main(self) -> None:
        (self.checkout / "other.txt").write_text("local edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")

        result = self.sync()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "other.txt").read_text(), "local edit\n")
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )

    def test_an_unpublished_commit_under_the_working_copy_is_refused_and_no_file_moves(self) -> None:
        (self.checkout / "other.txt").write_text("their edit\n")
        self.jj("commit", "--quiet", "-m", "theirs", "other.txt")
        (self.checkout / "wip.txt").write_text("local edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")

        result = self.sync()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("UNPUBLISHED", result.stderr)
        self.assertIn("theirs", result.stderr)
        self.assertEqual((self.checkout / "other.txt").read_text(), "their edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "local edit\n")
        self.assertEqual((self.checkout / "shared.txt").read_text(), "base\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)

    def test_a_commit_under_the_working_copy_that_main_already_has_is_dropped(self) -> None:
        (self.checkout / "other.txt").write_text("published edit\n")
        self.jj("commit", "--quiet", "-m", "published as a copy", "other.txt")
        (self.checkout / "wip.txt").write_text("local edit\n")
        (self.upstream / "other.txt").write_text("published edit\n")
        self.commit_upstream("the copy")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")

        result = self.sync()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "other.txt").read_text(), "published edit\n")
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "local edit\n")
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )
        self.assertEqual(
            self.jj("log", "-r", "all() ~ ::main@origin", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "@", "--no-graph", "-T", "commit_id"),
        )

    def published_then_edited_on_main(self, also: dict[str, str]) -> str:
        """A commit under the working copy changes line 2 of other.txt (and each path in `also`).
        Main gets a copy of the line-2 change on a base whose line 1 differs, then changes line 2
        again: the copy's full patch differs from the original's, and the original no longer applies."""
        (self.upstream / "other.txt").write_text("1\n2\n3\n")
        self.commit_upstream("three lines")
        self.jj("git", "fetch", "--quiet")
        self.jj("new", "--quiet", "main@origin")
        (self.checkout / "other.txt").write_text("1\nX\n3\n")
        for path, text in also.items():
            (self.checkout / path).write_text(text)
        self.jj("commit", "--quiet", "-m", "published as a copy", "other.txt", *also)
        (self.checkout / "wip.txt").write_text("local edit\n")
        (self.upstream / "other.txt").write_text("one\n2\n3\n")
        self.commit_upstream("main changes line 1")
        (self.upstream / "other.txt").write_text("one\nX\n3\n")
        self.commit_upstream("the copy")
        (self.upstream / "other.txt").write_text("one\nY\n3\n")
        self.commit_upstream("main changes line 2 again")
        return self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")

    def test_a_published_commit_whose_lines_main_changed_again_is_dropped(self) -> None:
        self.published_then_edited_on_main({})

        result = self.sync()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "other.txt").read_text(), "one\nY\n3\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "local edit\n")
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )
        self.assertEqual(
            self.jj("log", "-r", "all() ~ ::main@origin", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "@", "--no-graph", "-T", "commit_id"),
        )

    def test_a_published_commit_with_one_hunk_main_never_made_is_refused_and_no_file_moves(self) -> None:
        parent = self.published_then_edited_on_main({"shared.txt": "only here\n"})

        result = self.sync()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("UNPUBLISHED", result.stderr)
        self.assertEqual((self.checkout / "other.txt").read_text(), "1\nX\n3\n")
        self.assertEqual((self.checkout / "shared.txt").read_text(), "only here\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "local edit\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)

    def test_a_published_commit_another_commit_builds_on_stays_and_that_commit_is_not_rewritten(self) -> None:
        (self.checkout / "other.txt").write_text("published edit\n")
        self.jj("commit", "--quiet", "-m", "published as a copy", "other.txt")
        published = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        self.jj("new", "--quiet", "--no-edit", published, "-m", "a side branch")
        side = self.jj("log", "-r", f"children({published}) ~ @", "--no-graph", "-T", "commit_id")
        (self.checkout / "wip.txt").write_text("local edit\n")
        (self.upstream / "other.txt").write_text("published edit\n")
        self.commit_upstream("the copy")

        result = self.sync()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )
        self.assertEqual(self.jj("log", "-r", f"{side}-", "--no-graph", "-T", "commit_id"), published)
        self.assertEqual(self.jj("log", "-r", "visible_heads() & description(exact:'a side branch\n')", "--no-graph", "-T", "commit_id"), side)

    def test_after_a_squash_an_old_commit_a_side_branch_builds_on_stays_and_the_side_branch_is_not_rewritten(self) -> None:
        base = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        for path, text in (("shared.txt", "a1\n"), ("other.txt", "a2\n"), ("wip.txt", "a3\n")):
            (self.upstream / path).write_text(text)
            self.commit_upstream(f"old week: {path}")
        old = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        a2 = self.run_ok("git", "rev-parse", "HEAD^", cwd=self.upstream).strip()
        self.jj("git", "fetch", "--quiet")
        self.jj("new", "--quiet", a2, "-m", "a side branch")
        (self.checkout / "other.txt").write_text("side\n")
        self.jj("new", "--quiet", old)
        side = self.jj("log", "-r", f"children({a2}) & description(exact:'a side branch\n')", "--no-graph", "-T", "commit_id")
        self.run_ok("git", "reset", "-q", "--soft", base, cwd=self.upstream)
        self.run_ok("git", "commit", "-q", "-m", "the squashed week", cwd=self.upstream)
        self.run_ok("git", "push", "-q", "--force", "origin", "HEAD:main", cwd=self.upstream)

        result = subprocess.run(["bash", str(SYNC), "--here", old], env=self.env, capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )
        self.assertEqual(self.jj("log", "-r", "visible_heads() & description(exact:'a side branch\n')", "--no-graph", "-T", "commit_id"), side)
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "commit_id"), "")
        self.assertEqual(self.jj("log", "-r", f"{old} & ::visible_heads()", "--no-graph", "-T", "commit_id"), "")
        self.assertEqual(self.jj("log", "-r", f"{a2} & ::visible_heads()", "--no-graph", "-T", "commit_id"), a2)

    def test_the_common_directory_lock_refuses_without_moving_then_allows_the_move(self) -> None:
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        common = self.run_ok("git", "rev-parse", "--git-common-dir", cwd=self.checkout).strip()
        lock = self.checkout / common / "dotfiles-sync.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(
                ["bash", str(SYNC), "--here", ""],
                env={**self.env, "DOTFILES_SYNC_LOCK_WAIT": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(f"another dotfiles-sync holds {common}/dotfiles-sync.lock; not moved", result.stderr)
            self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)
            self.assertEqual((self.checkout / "shared.txt").read_text(), "base\n")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
            self.jj("log", "-r", "main@origin", "--no-graph", "-T", "commit_id"),
        )


class Machines(unittest.TestCase):
    def test_oryx_is_not_a_sync_machine(self) -> None:
        match = re.search(r"^MACHINES=\(\n(?P<entries>.*?)^\)", SYNC.read_text(), re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        entries = re.findall(r"^\s*(\S+?)=(\S+)\s*$", match.group("entries"), re.MULTILINE)
        self.assertTrue(entries)
        for name, destination in entries:
            self.assertNotEqual(name, "oryx")
            self.assertNotEqual(destination.rsplit("@", 1)[-1], "oryx")


class SystemPython(unittest.TestCase):
    """The tools step's check that /usr/bin/python3 is Python 3.11 or later, which shims/jj needs for tomllib;
    `--python-check PYTHON` runs it alone on PYTHON."""

    WHY = ("dotfiles needs Python 3.11 or later there: shims/git and shims/jj run it by that path, and shims/jj "
           "imports tomllib, which Python has from 3.11")

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def check(self, python: Path | str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SYNC), "--python-check", str(python)], capture_output=True, text=True,
                              check=False)

    def stub(self, output: str) -> Path:
        stub = self.root / "python3"
        stub.write_text(f"#!/bin/sh\nprintf '%s' '{output}'\n")
        stub.chmod(0o755)
        return stub

    def test_an_interpreter_older_than_3_11_is_refused_with_its_version(self) -> None:
        stub = self.stub("3.9.18\n")
        result = self.check(stub)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr, f"dotfiles-sync: tools step: {stub} is Python 3.9.18; {self.WHY}\n")

    def test_no_interpreter_or_no_version_is_refused(self) -> None:
        missing = self.root / "none" / "python3"
        result = self.check(missing)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr, f"dotfiles-sync: tools step: there is no executable {missing}; {self.WHY}\n")
        silent = self.stub("")
        result = self.check(silent)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(
            result.stderr, f"dotfiles-sync: tools step: {silent} is a program that gave no Python version; {self.WHY}\n"
        )

    def test_3_11_and_later_pass(self) -> None:
        for version in ("3.11.0", "3.12.3", "4.0.0"):
            with self.subTest(version=version):
                stub = self.stub(f"{version}\n")
                result = self.check(stub)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (0, f"tools: {stub} is Python {version}\n", ""))
        if Path("/usr/bin/python3").exists():
            result = self.check("/usr/bin/python3")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(result.stdout, r"^tools: /usr/bin/python3 is Python 3\.(1[1-9]|[2-9][0-9])\.\d+\n$")


PUBLISH = Path(__file__).resolve().parents[1] / "dotfiles-publish"


class Publish(DotfilesCheckout):
    def origin_main(self) -> str:
        return self.run_ok("git", "rev-parse", "main", cwd=self.origin).strip()

    def my_commit(self, path: str, text: str) -> str:
        """Commit one path of mine, leaving another session's uncommitted edit in wip.txt."""
        (self.checkout / path).write_text(text)
        self.jj("commit", "--quiet", "-m", "mine", path)
        (self.checkout / "wip.txt").write_text("another session's edit\n")
        return self.jj("log", "-r", "@-", "--no-graph", "-T", "change_id")

    def publish(self, rev: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(PUBLISH), rev], env=self.env, capture_output=True, text=True)

    def test_an_already_published_change_runs_no_tools_step(self) -> None:
        scripts = self.checkout / "scripts"
        scripts.mkdir()
        publish = scripts / PUBLISH.name
        shutil.copyfile(PUBLISH, publish)
        tools = scripts / SYNC.name
        tools.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >"$HOME/tools-ran"\n')
        tools.chmod(0o755)
        head = self.origin_main()
        result = subprocess.run(["bash", str(publish), "main@origin"], env=self.env, capture_output=True, text=True)
        self.assertIn("nothing to publish", result.stdout, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "tools-ran").exists())
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), head)
        self.assertFalse(self.gh()["calls"])

    def gh(self) -> dict:
        """The fake GitHub's pull requests and the calls it took (fake_gh.py)."""
        return json.loads(self.gh_state.read_text()) if self.gh_state.exists() else {"prs": [], "calls": []}

    def set_gh(self, **values: object) -> None:
        state = self.gh() | {"next": self.gh().get("next", 1)}
        state.setdefault("before_merge", [])
        state.update(values)
        self.gh_state.write_text(json.dumps(state))

    def visible(self, change: str) -> str:
        """The commit ids that hold <change> now, space-separated; empty once it is abandoned."""
        return self.jj("log", "-r", f"present(change_id({change}))", "--no-graph", "-T", 'commit_id ++ " "').strip()

    def assert_squash_merged(self, base: str, path: str, text: str) -> str:
        """origin's main is one squash commit on <base> whose <path> holds <text>, its pull request
        is merged and its branch is gone."""
        main = self.origin_main()
        self.assertEqual(self.run_ok("git", "rev-parse", f"{main}^", cwd=self.origin).strip(), base)
        self.assertEqual(self.run_ok("git", "show", f"{main}:{path}", cwd=self.origin), text)
        prs = self.gh()["prs"]
        self.assertEqual([p["state"] for p in prs], ["MERGED"])
        self.assertEqual(prs[0]["merge_commit"], main)
        self.assertEqual(self.run_ok("git", "branch", "--list", "dotfiles-publish/*", cwd=self.origin), "")
        return main

    def timer_installer(self) -> Path:
        """A box can have the same on-disk unit links as a host."""
        devbox = self.checkout / "devbox"
        devbox.mkdir()
        unit = devbox / "example.timer"
        unit.touch()
        user_units = self.home / ".config/systemd/user"
        user_units.mkdir(parents=True)
        (user_units / unit.name).symlink_to(unit)
        installer = self.checkout / "installers/expected-timers.sh"
        installer.parent.mkdir()
        return installer

    def test_publish_in_agentbox_reports_host_timers_unknown_after_merge(self) -> None:
        installer = self.timer_installer()
        for name in (installer.name, "lib.sh"):
            shutil.copyfile(SYNC.parents[1] / "installers" / name, installer.parent / name)
        (self.checkout / "devbox/expected-timers.txt").touch()
        self.env["AGENTBOX_BOX"] = "agentbox-test"
        detect_virt = self.home.parent / "bin/systemd-detect-virt"
        detect_virt.write_text("#!/bin/sh\nprintf 'docker\\n'\n")
        detect_virt.chmod(0o755)
        base = self.origin_main()

        result = self.publish(self.my_commit("other.txt", "my edit\n"))

        self.assertIn("main is ", result.stdout, result.stdout + result.stderr)
        self.assert_squash_merged(base, "other.txt", "my edit\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UNKNOWN: host timers were not reconciled", result.stderr)
        self.assertNotIn("`expected-timers.sh`", result.stdout + result.stderr)
        self.assertIn("`mise install` passed", result.stdout)

    def test_publish_on_host_still_reports_timer_failure_after_merge(self) -> None:
        self.timer_installer().write_text("echo 'timer reconciliation failed' >&2\nexit 7\n")
        base = self.origin_main()

        result = self.publish(self.my_commit("other.txt", "my edit\n"))

        self.assertIn("main is ", result.stdout, result.stdout + result.stderr)
        self.assert_squash_merged(base, "other.txt", "my edit\n")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("timer reconciliation failed", result.stderr)
        self.assertNotIn("UNKNOWN", result.stderr)

    def test_a_conflicting_commit_is_refused_and_no_file_moves(self) -> None:
        change = self.my_commit("shared.txt", "my edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        mine = self.jj("log", "-r", change, "--no-graph", "-T", "commit_id")

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CONFLICT", result.stderr)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        self.assertEqual(self.jj("log", "-r", change, "--no-graph", "-T", "commit_id"), mine)
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")
        self.assertEqual(self.origin_main(), upstream_head)

    def test_a_working_copy_that_would_conflict_stays_and_the_commit_goes_alone(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "wip.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        mine = self.jj("log", "-r", change, "--no-graph", "-T", "commit_id")
        wc = self.jj("log", "-r", "@", "--no-graph", "-T", "commit_id")

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the working copy, which would conflict", result.stderr)
        self.assertIn("wip.txt", result.stderr)
        main = self.origin_main()
        self.assertEqual(self.run_ok("git", "rev-parse", f"{main}^", cwd=self.origin).strip(), upstream_head)
        self.assertEqual(self.run_ok("git", "show", f"{main}:other.txt", cwd=self.origin), "my edit\n")
        self.assertEqual(self.run_ok("git", "show", f"{main}:wip.txt", cwd=self.origin), "upstream edit\n")
        self.assertEqual(self.jj("log", "-r", change, "--no-graph", "-T", "commit_id"), mine)
        self.assertEqual(self.jj("log", "-r", "@", "--no-graph", "-T", "commit_id"), wc)
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")

    def test_a_commit_that_does_not_conflict_is_squash_merged_and_the_checkout_moves_onto_it(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        main = self.assert_squash_merged(upstream_head, "other.txt", "my edit\n")
        self.assertIn(f"main is {main}", result.stdout)
        self.assertEqual(self.visible(change), "")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "shared.txt").read_text(), "upstream edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        create = next(c for c in self.gh()["calls"] if c[:2] == ["pr", "create"])
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertEqual(create[create.index("--title") + 1], "mine")
        merge = next(c for c in self.gh()["calls"] if c[:2] == ["pr", "merge"])
        self.assertIn("--squash", merge)
        self.assertIn("--match-head-commit", merge)

    def test_a_commit_named_by_its_commit_id_is_rebased_and_the_rebased_commit_merged(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        old = self.jj("log", "-r", change, "--no-graph", "-T", "commit_id")

        result = subprocess.run(["bash", str(PUBLISH), old], env=self.env, capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("refused", result.stderr)
        main = self.assert_squash_merged(upstream_head, "other.txt", "my edit\n")
        merge = next(c for c in self.gh()["calls"] if c[:2] == ["pr", "merge"])
        merged_head = merge[merge.index("--match-head-commit") + 1]
        self.assertNotEqual(merged_head, old)
        self.assertEqual(self.run_ok("git", "rev-parse", f"{merged_head}^", cwd=self.checkout).strip(), upstream_head)
        self.assertEqual(self.visible(change), "")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")

    def test_a_rebased_commit_whose_push_loses_a_race_is_kept_and_merged_on_the_next_try(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\n[ -e refused-once ] && exit 0\ntouch refused-once\necho "refused once" >&2\nexit 1\n')
        hook.chmod(0o755)

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("push refused (another session pushed first?) on dotfiles-publish/", result.stderr)
        main = self.assert_squash_merged(upstream_head, "other.txt", "my edit\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")

    def test_main_moving_under_the_pull_request_lands_the_squash_on_it_and_the_checkout_follows(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        upstream_head = self.origin_main()
        (self.upstream / "new.txt").write_text("their publish\n")
        self.run_ok("git", "add", "-A", cwd=self.upstream)
        self.run_ok("git", "commit", "-q", "-m", "their publish", cwd=self.upstream)
        theirs = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        self.set_gh(before_merge=[f"git -C {self.upstream} push -q origin HEAD:main"])

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main moved under the pull request", result.stdout)
        self.assertNotIn("did not move the checkout", result.stderr)
        main = self.assert_squash_merged(theirs, "other.txt", "my edit\n")
        self.assertNotEqual(upstream_head, theirs)
        self.assertEqual(self.run_ok("git", "show", f"{main}:new.txt", cwd=self.origin), "their publish\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual(self.visible(change), "")
        self.assertEqual(self.run_ok("git", "rev-parse", "HEAD", cwd=self.checkout).strip(), main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "new.txt").read_text(), "their publish\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")

    def test_main_moving_under_the_pull_request_where_the_working_copy_would_conflict_leaves_every_file(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "wip.txt").write_text("their publish\n")
        self.run_ok("git", "add", "-A", cwd=self.upstream)
        self.run_ok("git", "commit", "-q", "-m", "their publish", cwd=self.upstream)
        theirs = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        self.set_gh(before_merge=[f"git -C {self.upstream} push -q origin HEAD:main"])
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("did not move the checkout", result.stderr)
        self.assert_squash_merged(theirs, "other.txt", "my edit\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")

    def test_main_moving_under_the_pull_request_with_a_conflict_is_refused_on_the_next_try(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "other.txt").write_text("their edit\n")
        self.run_ok("git", "add", "-A", cwd=self.upstream)
        self.run_ok("git", "commit", "-q", "-m", "their publish", cwd=self.upstream)
        theirs = self.run_ok("git", "rev-parse", "HEAD", cwd=self.upstream).strip()
        self.set_gh(before_merge=[f"git -C {self.upstream} push -q origin HEAD:main"])

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("merge of https://github.com/", result.stderr)
        self.assertIn("CONFLICT", result.stderr)
        self.assertEqual(self.origin_main(), theirs)
        self.assertEqual([p["state"] for p in self.gh()["prs"]], ["OPEN"])
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")
        self.assertEqual(self.jj("log", "-r", "conflicts()", "--no-graph", "-T", "change_id"), "")

    def with_codeowners(self) -> str:
        """origin's main gives every AGENTS.md and every skills/ file to @sjawhar."""
        (self.upstream / ".github").mkdir(exist_ok=True)
        (self.upstream / ".github" / "CODEOWNERS").write_text(
            "# Agent instruction files and skills\n**/AGENTS.md @sjawhar\n**/SKILL.md @sjawhar\nskills/ @sjawhar\n"
        )
        self.commit_upstream("code owners")
        self.jj("git", "fetch", "--quiet")
        self.jj("rebase", "--quiet", "-s", "@", "-d", "main@origin")
        return self.origin_main()

    def test_a_commit_that_changes_a_code_owned_file_waits_for_its_owner_and_merges_after_approval(self) -> None:
        base = self.with_codeowners()
        (self.checkout / "docs").mkdir()
        change = self.my_commit("docs/AGENTS.md", "an agent rule\n")

        waiting = self.publish(change)

        self.assertEqual(waiting.returncode, 3, waiting.stdout + waiting.stderr)
        self.assertIn("waits for that owner's review", waiting.stderr)
        self.assertIn("docs/AGENTS.md: @sjawhar", waiting.stderr)
        self.assertIn("https://github.com/", waiting.stderr)
        self.assertEqual(self.origin_main(), base)
        self.assertEqual([p["state"] for p in self.gh()["prs"]], ["OPEN"])
        self.assertNotEqual(self.run_ok("git", "branch", "--list", "dotfiles-publish/*", cwd=self.origin), "")
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in self.gh()["calls"]))
        self.assertEqual((self.checkout / "docs" / "AGENTS.md").read_text(), "an agent rule\n")

        state = self.gh()
        state["prs"][0]["latestReviews"] = [{"state": "APPROVED", "author": {"login": "sjawhar"}}]
        self.gh_state.write_text(json.dumps(state))
        merged = self.publish(change)

        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        main = self.assert_squash_merged(base, "docs/AGENTS.md", "an agent rule\n")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual(len([c for c in self.gh()["calls"] if c[:2] == ["pr", "create"]]), 1)

    def test_an_approval_by_someone_who_is_not_an_owner_does_not_merge(self) -> None:
        base = self.with_codeowners()
        (self.checkout / "plugins" / "skills" / "x").mkdir(parents=True)
        change = self.my_commit("plugins/skills/x/notes.md", "a skill's file\n")
        self.assertEqual(self.publish(change).returncode, 3)
        state = self.gh()
        state["prs"][0]["latestReviews"] = [{"state": "APPROVED", "author": {"login": "someone-else"}}]
        self.gh_state.write_text(json.dumps(state))

        again = self.publish(change)

        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertIn("plugins/skills/x/notes.md: @sjawhar", again.stderr)
        self.assertEqual(self.origin_main(), base)
        self.assertEqual(len([c for c in self.gh()["calls"] if c[:2] == ["pr", "create"]]), 1)

    def test_a_commit_that_changes_no_code_owned_file_merges_with_no_review(self) -> None:
        base = self.with_codeowners()
        change = self.my_commit("other.txt", "my edit\n")

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("waits", result.stderr)
        self.assert_squash_merged(base, "other.txt", "my edit\n")

    def test_a_merge_a_rule_of_main_refuses_waits_and_leaves_the_pull_request_open(self) -> None:
        upstream_head = self.origin_main()
        change = self.my_commit("other.txt", "my edit\n")
        self.set_gh(require_review=True)

        result = self.publish(change)

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("which a rule of main holds", result.stderr)
        self.assertEqual(self.origin_main(), upstream_head)
        self.assertEqual([p["state"] for p in self.gh()["prs"]], ["OPEN"])
        self.assertEqual(len([c for c in self.gh()["calls"] if c[:2] == ["pr", "merge"]]), 1)

    def test_a_change_main_already_has_under_another_commit_id_is_dropped(self) -> None:
        self.with_codeowners()
        change = self.my_commit("AGENTS.md", "a rule\n")
        self.assertEqual(self.publish(change).returncode, 3)
        merged = subprocess.run(
            ["gh", "pr", "merge", "1", "-R", "sjawhar/dotfiles", "--squash"], env=self.env, capture_output=True, text=True
        )
        self.assertEqual(merged.returncode, 0, merged.stderr)
        main = self.origin_main()

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already has", result.stdout)
        self.assertEqual(self.visible(change), "")
        self.assertEqual(self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), main)
        self.assertEqual((self.checkout / "AGENTS.md").read_text(), "a rule\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")


class PublishByCommitId(Publish):
    """Every publish case again, the commit named by its commit id instead of its change id."""

    def publish(self, rev: str) -> subprocess.CompletedProcess[str]:
        return super().publish(self.jj("log", "-r", rev, "--no-graph", "-T", "commit_id"))


ME = "01a1aaaa-0000-7000-8000-000000000001"
THEM = "01a1bbbb-0000-7000-8000-000000000002"


def session_config(session: str) -> str:
    """What omp gives each session's jj (~/.cache/omp/jj/omp-attribution-<id>.toml): its own
    trailer, and every described commit near a head that another session made is immutable."""
    return (
        f"[templates]\ncommit_trailers = '\"Omp-Session: {session}\"'\n"
        "[revset-aliases]\n"
        "\"immutable_heads()\" = 'builtin_immutable_heads() | (ancestors(visible_heads(), 4) ~ ::builtin_immutable_heads()"
        f" ~ description(glob:\"*Omp-Session: {session}*\") ~ empty() ~ present(@) ~ (description(exact:\"\") ~ working_copies()))'\n"
    )


class PublishUnderSessionGuard(Publish):
    """The publishing session's jj refuses to rewrite or abandon another session's commit, as omp
    sets it up. On 2026-11-02 at 19:41-19:42Z three runs by one session each copied another
    session's two commits above its own, could not abandon the copies, stopped there, and left 14
    commits behind; the chief-dashboard commit showed five times in `jj log`."""

    def setUp(self) -> None:
        super().setUp()
        root = Path(self.temp_dir.name)
        base = self.env["JJ_CONFIG"]
        self.configs = {}
        for session in (ME, THEM):
            path = root / f"omp-attribution-{session}.toml"
            path.write_text(session_config(session))
            self.configs[session] = f"{base}{os.pathsep}{path}"
        self.env["JJ_CONFIG"] = self.configs[ME]

    def their_commit(self, path: str, text: str) -> str:
        """Another session commits one path of its own on top of the working copy's parent."""
        (self.checkout / path).write_text(text)
        env = {**self.env, "JJ_CONFIG": self.configs[THEM]}
        result = subprocess.run(["jj", "commit", "--quiet", "-m", "theirs", path], cwd=self.checkout, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.jj("log", "-r", "@-", "--no-graph", "-T", "change_id")

    def commits(self) -> set[str]:
        """Every visible commit except those on origin's main."""
        return set(self.jj("log", "-r", "all() ~ ::main@origin", "--no-graph", "-T", 'commit_id ++ "\\n"').split())

    def test_their_commit_above_mine_stays_and_mine_goes_alone_leaving_no_copy(self) -> None:
        change = self.my_commit("other.txt", "my edit\n")
        theirs = self.their_commit("shared.txt", "their edit\n")
        (self.checkout / "wip.txt").write_text("another session's edit\n")
        (self.upstream / "new.txt").write_text("upstream\n")
        self.commit_upstream("upstream")
        before = self.commits()

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        main = self.origin_main()
        self.assertEqual(self.run_ok("git", "show", f"{main}:other.txt", cwd=self.origin), "my edit\n")
        self.assertEqual(self.run_ok("git", "show", f"{main}:shared.txt", cwd=self.origin), "base\n")
        self.assertEqual(self.commits(), before)
        self.assertEqual(self.jj("log", "-r", f"{theirs}-", "--no-graph", "-T", "change_id"), change)
        self.assertEqual((self.checkout / "shared.txt").read_text(), "their edit\n")
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")

    def test_a_refused_publish_with_their_commit_above_leaves_no_copy(self) -> None:
        change = self.my_commit("shared.txt", "my edit\n")
        self.their_commit("other.txt", "their edit\n")
        (self.upstream / "shared.txt").write_text("upstream edit\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        before = self.commits()

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CONFLICT", result.stderr)
        self.assertEqual(self.commits(), before)
        self.assertEqual(self.origin_main(), upstream_head)

    def test_a_copy_that_keeps_losing_the_race_leaves_only_my_commit(self) -> None:
        self.their_commit("shared.txt", "their edit\n")
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "new.txt").write_text("upstream\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\necho "refused" >&2\nexit 1\n')
        hook.chmod(0o755)
        before = self.commits()

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("push refused 3 times", result.stderr)
        self.assertEqual(self.commits(), before)
        self.assertEqual(self.jj("log", "-r", 'description(exact:"mine\\n\\nOmp-Session: ' + ME + '\\n")', "--no-graph", "-T", "change_id"), change)
        self.assertEqual(self.origin_main(), upstream_head)

    def test_a_copy_that_loses_one_race_is_pushed_and_leaves_no_copy(self) -> None:
        self.their_commit("shared.txt", "their edit\n")
        change = self.my_commit("other.txt", "my edit\n")
        (self.upstream / "new.txt").write_text("upstream\n")
        self.commit_upstream("upstream")
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\n[ -e refused-once ] && exit 0\ntouch refused-once\necho "refused once" >&2\nexit 1\n')
        hook.chmod(0o755)
        before = self.commits()

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("push refused", result.stderr)
        main = self.origin_main()
        self.assertEqual(self.run_ok("git", "show", f"{main}:other.txt", cwd=self.origin), "my edit\n")
        self.assertEqual(self.run_ok("git", "show", f"{main}:shared.txt", cwd=self.origin), "base\n")
        self.assertEqual(self.commits(), before)

    def test_another_sessions_commit_published_for_it_leaves_no_copy_when_every_push_is_refused(self) -> None:
        change = self.their_commit("other.txt", "their edit\n")
        (self.upstream / "new.txt").write_text("upstream\n")
        self.commit_upstream("upstream")
        upstream_head = self.origin_main()
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\necho "refused" >&2\nexit 1\n')
        hook.chmod(0o755)
        before = self.commits()

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("push refused 3 times", result.stderr)
        self.assertEqual(self.commits(), before)
        self.assertEqual(self.origin_main(), upstream_head)

    def test_commits_below_that_main_already_has_do_not_read_as_a_sync_blocker(self) -> None:
        self.their_commit("shared.txt", "their edit\n")
        (self.upstream / "shared.txt").write_text("their edit\n")
        self.commit_upstream("their copy")
        change = self.my_commit("other.txt", "my edit\n")

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("commits below it whose changes main already has", result.stderr)
        self.assertNotIn("unpublished", result.stderr)
        self.assertIn("`dotfiles-sync local` moves the working copy onto main", result.stderr)
        self.assertEqual(self.run_ok("git", "show", f"{self.origin_main()}:other.txt", cwd=self.origin), "my edit\n")


class PublishDivergent(DotfilesCheckout):
    """A change held by two commits. On 2026-11-03 two `jj commit` runs raced and gave two
    sessions' different work one change id. A copy may be dropped only when a copy on main@origin
    has its tree byte for byte, it has no children, and the working copy is not built on it; any
    other case is refused, and nothing is dropped or pushed."""

    def origin_main(self) -> str:
        return self.run_ok("git", "rev-parse", "main", cwd=self.origin).strip()

    def publish(self, rev: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(PUBLISH), rev], env=self.env, capture_output=True, text=True)

    def git(self, *args: str, **env: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.checkout, env={**self.env, **env}, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, f"git {args}: {result.stderr}")
        return result.stdout.strip()

    def copy_of(self, commit: str, other_txt: str | None = None) -> str:
        """A commit with <commit>'s parent and change-id header, another committer time, and, when
        other_txt is given, a tree whose other.txt holds it: the second commit of the change."""
        tree = self.git("rev-parse", f"{commit}^{{tree}}")
        if other_txt is not None:
            index = str(Path(self.temp_dir.name) / "copy-index")
            self.git("read-tree", commit, GIT_INDEX_FILE=index)
            blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"], cwd=self.checkout, env=self.env,
                input=other_txt, capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.git("update-index", "--cacheinfo", f"100644,{blob},other.txt", GIT_INDEX_FILE=index)
            tree = self.git("write-tree", GIT_INDEX_FILE=index)
        lines = self.git("cat-file", "commit", commit).split("\n")
        out = []
        for line in lines:
            if line.startswith("tree "):
                line = f"tree {tree}"
            elif line.startswith("committer "):
                line = line.rsplit(" ", 2)[0] + " 1700000000 +0000"
            out.append(line)
        return subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.checkout, env=self.env,
            input="\n".join(out) + "\n", capture_output=True, text=True, check=True,
        ).stdout.strip()

    def visible(self, change: str) -> set[str]:
        return set(self.jj("log", "-r", f"change_id({change})", "--no-graph", "-T", 'commit_id ++ " "').split())

    def test_two_copies_with_different_work_are_both_kept_and_nothing_is_pushed(self) -> None:
        (self.checkout / "other.txt").write_text("my edit\n")
        self.jj("commit", "--quiet", "-m", "mine", "other.txt")
        mine = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        change = self.jj("log", "-r", "@-", "--no-graph", "-T", "change_id")
        theirs = self.copy_of(mine, other_txt="their edit\n")
        self.git("update-ref", "refs/heads/race", theirs)
        self.jj("git", "import", "--quiet")
        self.assertEqual(self.visible(change), {mine, theirs})
        upstream_head = self.origin_main()

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("is divergent: 2 commits hold it", result.stderr)
        self.assertIn(mine[:12], result.stderr)
        self.assertIn(theirs[:12], result.stderr)
        self.assertIn("abandons none of them", result.stderr)
        self.assertIn("Publish each", result.stderr)
        self.assertEqual(self.visible(change), {mine, theirs})
        self.assertEqual(self.origin_main(), upstream_head)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")

    def main_copy(self) -> tuple[str, str, str]:
        """My commit, and a copy of it with the same tree pushed to main by another machine."""
        (self.checkout / "other.txt").write_text("my edit\n")
        self.jj("commit", "--quiet", "-m", "mine", "other.txt")
        mine = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        change = self.jj("log", "-r", "@-", "--no-graph", "-T", "change_id")
        on_main = self.copy_of(mine)
        self.git("push", "-q", "origin", f"{on_main}:refs/heads/main")
        self.jj("git", "fetch", "--quiet")
        self.assertEqual(self.visible(change), {mine, on_main})
        return mine, on_main, change

    def test_a_copy_main_holds_byte_for_byte_with_no_children_is_dropped(self) -> None:
        mine, on_main, change = self.main_copy()
        self.jj("new", "--quiet", on_main)
        self.assertEqual(self.jj("log", "-r", f"children({mine})", "--no-graph", "-T", "commit_id"), "")

        result = self.publish(change)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dropped the copies main@origin already holds byte for byte", result.stderr)
        self.assertIn("already has", result.stdout)
        self.assertEqual(self.visible(change), {on_main})
        self.assertEqual(self.origin_main(), on_main)
        self.assertEqual((self.checkout / "other.txt").read_text(), "my edit\n")

    def test_a_copy_main_holds_byte_for_byte_but_the_working_copy_is_built_on_is_refused(self) -> None:
        mine, on_main, change = self.main_copy()
        (self.checkout / "wip.txt").write_text("another session's edit\n")

        result = self.publish(change)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("is divergent", result.stderr)
        self.assertIn("it has children", result.stderr)
        self.assertEqual(self.visible(change), {mine, on_main})
        self.assertEqual(self.origin_main(), on_main)
        self.assertEqual((self.checkout / "wip.txt").read_text(), "another session's edit\n")


if __name__ == "__main__":
    unittest.main()
