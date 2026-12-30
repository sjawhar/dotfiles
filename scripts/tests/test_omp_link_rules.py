#!/usr/bin/env python3
"""Tests for scripts/omp-link-rules: it links the checkout's omp rules and its private overlay's into
~/.omp/agent/rules/, moves a link of a rule that moved, and removes only its own links whose rule is
gone.

Each case copies the real script, the installers/lib.sh and scripts/overlay-env.sh it sources into
a throwaway checkout at $HOME/.dotfiles (or a real path that $HOME/.dotfiles links to), and runs it
with DOTFILES_DIR set, as dotfiles-follow's tools step and installers/omp.sh run it.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ("scripts/omp-link-rules", "scripts/overlay-env.sh", "installers/lib.sh")


class OmpLinkRules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.dotfiles = self.home / ".dotfiles"
        self.make_checkout(self.dotfiles)
        self.rules = self.home / ".omp/agent/rules"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_checkout(self, checkout: Path) -> None:
        for name in FILES:
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, checkout / name)
        self.public = checkout / "omp/rules"
        self.public.mkdir(parents=True)
        self.overlay = checkout / ".secrets/dotfiles/omp/rules"
        for name in ("a.md", "b.md"):
            (self.public / name).write_text(f"public {name}\n")

    def with_overlay(self, *names: str) -> None:
        self.overlay.mkdir(parents=True, exist_ok=True)
        for name in names:
            (self.overlay / name).write_text(f"overlay {name}\n")

    def run_linker(self, checkout: Path | None = None) -> subprocess.CompletedProcess[str]:
        checkout = checkout or self.dotfiles
        env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "DOTFILES_DIR": str(checkout),
        }
        result = subprocess.run(
            ["bash", str(checkout / "scripts/omp-link-rules")],
            env=env, capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def links(self) -> dict[str, str]:
        """{name: target} of each link in the rules directory; a plain file as "<file>"."""
        return {
            path.name: os.readlink(path) if path.is_symlink() else "<file>"
            for path in sorted(self.rules.iterdir())
        }

    def test_links_the_checkout_rules_and_the_overlay_rules_and_the_checkout_wins(self) -> None:
        self.with_overlay("b.md", "c.md", "memory-graph.md")
        self.run_linker()
        self.assertEqual(self.links(), {
            "a.md": str(self.public / "a.md"),
            "b.md": str(self.public / "b.md"),
            "c.md": str(self.overlay / "c.md"),
        })
        self.assertEqual(self.run_linker().stderr, "")
        self.assertEqual(len(self.links()), 3, "a second run changes nothing")

    def test_without_an_overlay_links_the_checkout_rules_alone(self) -> None:
        result = self.run_linker()
        self.assertEqual(self.links(), {"a.md": str(self.public / "a.md"), "b.md": str(self.public / "b.md")})
        self.assertEqual(result.stderr, "")

    def test_a_rule_that_moved_to_the_overlay_is_linked_there(self) -> None:
        self.run_linker()
        (self.public / "b.md").unlink()
        self.with_overlay("b.md")
        self.run_linker()
        self.assertEqual(self.links()["b.md"], str(self.overlay / "b.md"))

    def test_only_its_own_links_whose_rule_is_gone_are_removed(self) -> None:
        self.with_overlay("c.md")
        self.run_linker()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "kept.md").write_text("someone else's rule\n")
        (self.rules / "foreign-live.md").symlink_to(elsewhere / "kept.md")
        (self.rules / "foreign-dangling.md").symlink_to(elsewhere / "gone.md")
        (self.rules / "plain.md").write_text("a plain file\n")
        (self.rules / "home-spelling.md").symlink_to(self.home / ".dotfiles/omp/rules/deleted.md")
        (self.public / "a.md").unlink()
        (self.overlay / "c.md").unlink()

        self.run_linker()

        self.assertEqual(self.links(), {
            "b.md": str(self.public / "b.md"),
            "foreign-dangling.md": str(elsewhere / "gone.md"),
            "foreign-live.md": str(elsewhere / "kept.md"),
            "plain.md": "<file>",
        })

    def memory_graph_link(self, spelling: str) -> Path:
        """A link ctx-memory.sh made at 83f41648 to the checkout's memory-graph.md, which the row
        deleted: it dangles."""
        self.rules.mkdir(parents=True, exist_ok=True)
        link = self.rules / "memory-graph.md"
        link.symlink_to(Path(spelling) / "omp/rules/memory-graph.md")
        self.assertFalse(link.exists())
        return link

    def spellings(self) -> tuple[tuple[str, Path], ...]:
        """(name, checkout): a checkout at $HOME/.dotfiles itself, and one at a real path that
        $HOME/.dotfiles links to, whose old link spells the path through $HOME."""
        real = self.root / "real-dotfiles"
        return (("DOTFILES_DIR", self.dotfiles), ("$HOME/.dotfiles", real))

    def use_real_checkout(self, real: Path) -> None:
        shutil.rmtree(self.dotfiles)
        self.make_checkout(real)
        self.dotfiles.symlink_to(real)

    def test_a_link_to_the_old_memory_graph_rule_moves_to_the_overlay_copy(self) -> None:
        for name, checkout in self.spellings():
            with self.subTest(spelling=name):
                if checkout != self.dotfiles:
                    self.use_real_checkout(checkout)
                shutil.rmtree(self.rules, ignore_errors=True)
                self.with_overlay("memory-graph.md")
                spelled = str(self.home / ".dotfiles") if name == "$HOME/.dotfiles" else str(checkout)
                link = self.memory_graph_link(spelled)
                result = self.run_linker(checkout)
                self.assertEqual(os.readlink(link), str(self.overlay / "memory-graph.md"))
                self.assertEqual(link.read_text(), "overlay memory-graph.md\n")
                self.assertEqual(result.stderr, "")

    def test_a_link_to_the_old_memory_graph_rule_goes_when_the_overlay_has_no_copy(self) -> None:
        for name, checkout in self.spellings():
            with self.subTest(spelling=name):
                if checkout != self.dotfiles:
                    self.use_real_checkout(checkout)
                shutil.rmtree(self.rules, ignore_errors=True)
                spelled = str(self.home / ".dotfiles") if name == "$HOME/.dotfiles" else str(checkout)
                link = self.memory_graph_link(spelled)
                result = self.run_linker(checkout)
                self.assertFalse(link.is_symlink())
                self.assertIn("The memory-graph rule comes from the private overlay", result.stderr)

    def test_a_memory_graph_link_removed_while_the_overlay_was_stale_comes_back_once_it_is_pulled(self) -> None:
        """The upgrade from 83f41648: the old follower runs this script while the overlay is not yet
        pulled, so the old link goes; the record it leaves brings the link back on the first run
        whose overlay has the copy, and only then goes."""
        wanted = self.home / ".local/state/dotfiles/memory-graph-wanted"
        link = self.memory_graph_link(str(self.dotfiles))
        for run in ("stale", "still stale"):
            with self.subTest(run=run):
                result = self.run_linker()
                self.assertFalse(link.is_symlink())
                self.assertTrue(wanted.is_file(), "the removal is recorded")
                self.assertEqual(result.stderr.count("The memory-graph rule comes from the private overlay"), 1, result.stderr)
        self.with_overlay("memory-graph.md")
        result = self.run_linker()
        self.assertEqual(os.readlink(link), str(self.overlay / "memory-graph.md"))
        self.assertFalse(wanted.exists(), "the record goes once the link is back")
        self.assertEqual(result.stderr, "")
        self.run_linker()
        self.assertEqual(os.readlink(link), str(self.overlay / "memory-graph.md"))

    def test_a_record_with_something_else_at_the_rule_path_leaves_it_and_goes(self) -> None:
        wanted = self.home / ".local/state/dotfiles/memory-graph-wanted"
        wanted.parent.mkdir(parents=True)
        wanted.write_text("recorded\n")
        self.with_overlay("memory-graph.md")
        self.rules.mkdir(parents=True)
        elsewhere = self.root / "someone-elses.md"
        elsewhere.write_text("theirs\n")
        (self.rules / "memory-graph.md").symlink_to(elsewhere)
        self.run_linker()
        self.assertEqual(os.readlink(self.rules / "memory-graph.md"), str(elsewhere))
        self.assertFalse(wanted.exists())

    def test_without_a_record_the_overlay_memory_graph_rule_is_not_linked(self) -> None:
        """Control for the record: the overlay's copy alone links nothing (ctx-memory.sh decides)."""
        self.with_overlay("memory-graph.md")
        self.run_linker()
        self.assertNotIn("memory-graph.md", self.links())

    def test_a_live_memory_graph_link_is_left_alone(self) -> None:
        self.with_overlay("memory-graph.md")
        self.rules.mkdir(parents=True)
        link = self.rules / "memory-graph.md"
        link.symlink_to(self.overlay / "memory-graph.md")
        self.run_linker()
        self.assertEqual(os.readlink(link), str(self.overlay / "memory-graph.md"))
        self.overlay.joinpath("memory-graph.md").unlink()
        self.run_linker()
        self.assertFalse(link.is_symlink(), "a link of the overlay's rule that is gone is removed")


if __name__ == "__main__":
    unittest.main()
