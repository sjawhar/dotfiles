#!/usr/bin/env python3
"""Tests for scripts/omp-link-rules: it links the checkout's omp rules and its private overlay's into
~/.omp/agent/rules/, and the overlay's omp extensions into ~/.omp/agent/extensions/; it moves a link
of a rule or extension that moved to the overlay, and removes only its own links whose file is gone.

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


# pyright: reportUninitializedInstanceVariable=false
class OmpLinkRules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.dotfiles = self.home / ".dotfiles"
        self.make_checkout(self.dotfiles)
        self.rules = self.home / ".omp/agent/rules"
        self.extensions = self.home / ".omp/agent/extensions"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_checkout(self, checkout: Path) -> None:
        for name in FILES:
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, checkout / name)
        self.public = checkout / "omp/rules"
        self.public.mkdir(parents=True)
        self.overlay = checkout / ".secrets/dotfiles/omp/rules"
        self.public_extensions = checkout / "omp/extensions"
        self.overlay_extensions = checkout / ".secrets/dotfiles/omp/extensions"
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

    def test_a_rule_that_left_the_checkout_is_named_until_the_overlay_has_it(self) -> None:
        """A link to a public rule that is gone is removed; with no overlay copy, one line names the
        rule. The next run after the overlay gains it links the overlay's copy and says nothing."""
        self.rules.mkdir(parents=True)
        link = self.rules / "gone.md"
        link.symlink_to(self.public / "gone.md")
        self.with_overlay()
        result = self.run_linker()
        self.assertFalse(link.is_symlink())
        named = [line for line in result.stderr.splitlines() if "gone.md" in line]
        self.assertEqual(len(named), 1, result.stderr)
        self.assertIn("comes from the private overlay", named[0])
        self.with_overlay("gone.md")
        result = self.run_linker()
        self.assertEqual(os.readlink(link), str(self.overlay / "gone.md"))
        self.assertNotIn("gone.md", result.stderr)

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

    def with_overlay_extensions(self, *names: str) -> None:
        self.overlay_extensions.mkdir(parents=True, exist_ok=True)
        for name in names:
            _ = (self.overlay_extensions / name).write_text(f"// overlay {name}\n")

    def extension_links(self) -> dict[str, str]:
        """{name: target} of each entry in the extensions directory; a plain file as "<file>"."""
        return {
            path.name: os.readlink(path) if path.is_symlink() else "<file>"
            for path in sorted(self.extensions.iterdir())
        }

    def test_links_each_overlay_extension_and_the_checkouts_of_its_name_wins(self) -> None:
        """A fresh machine: each file of the overlay's omp/extensions/ is linked into
        ~/.omp/agent/extensions/, except one whose name the checkout's omp/extensions/ holds, whose
        link installers/omp.sh makes. A second run changes nothing and says nothing."""
        self.public_extensions.mkdir(parents=True)
        _ = (self.public_extensions / "shared.ts").write_text("// public shared.ts\n")
        self.extensions.mkdir(parents=True)
        (self.extensions / "shared.ts").symlink_to(self.public_extensions / "shared.ts")
        self.with_overlay_extensions("moved.ts", "shared.ts")
        expected = {
            "moved.ts": str(self.overlay_extensions / "moved.ts"),
            "shared.ts": str(self.public_extensions / "shared.ts"),
        }
        for run in ("first", "second"):
            with self.subTest(run=run):
                result = self.run_linker()
                self.assertEqual(self.extension_links(), expected)
                self.assertEqual(result.stderr, "")

    def test_a_link_to_an_extension_that_moved_to_the_overlay_moves_there(self) -> None:
        """The upgrade: installers/omp.sh linked an extension of the checkout that then moved to the
        overlay, so the link dangles; the run points it at the overlay's copy, under either spelling
        of the old link, and says nothing."""
        for name, checkout in self.spellings():
            with self.subTest(spelling=name):
                if checkout != self.dotfiles:
                    self.use_real_checkout(checkout)
                shutil.rmtree(self.extensions, ignore_errors=True)
                self.extensions.mkdir(parents=True)
                self.with_overlay_extensions("moved.ts")
                spelled = str(self.home / ".dotfiles") if name == "$HOME/.dotfiles" else str(checkout)
                link = self.extensions / "moved.ts"
                link.symlink_to(Path(spelled) / "omp/extensions/moved.ts")
                self.assertFalse(link.exists())
                result = self.run_linker(checkout)
                self.assertEqual(os.readlink(link), str(self.overlay_extensions / "moved.ts"))
                self.assertEqual(link.read_text(), "// overlay moved.ts\n")
                self.assertEqual(result.stderr, "")

    def test_a_link_to_an_extension_that_left_the_checkout_goes_and_is_named(self) -> None:
        """With no overlay copy, the dangling link goes, under either spelling of the old link, and one
        line names the extension. The next run after the overlay gains it links the overlay's copy and
        says nothing."""
        for name, checkout in self.spellings():
            with self.subTest(spelling=name):
                if checkout != self.dotfiles:
                    self.use_real_checkout(checkout)
                shutil.rmtree(self.extensions, ignore_errors=True)
                self.extensions.mkdir(parents=True)
                spelled = str(self.home / ".dotfiles") if name == "$HOME/.dotfiles" else str(checkout)
                link = self.extensions / "moved.ts"
                link.symlink_to(Path(spelled) / "omp/extensions/moved.ts")
                result = self.run_linker(checkout)
                self.assertFalse(link.is_symlink())
                named = [line for line in result.stderr.splitlines() if "moved.ts" in line]
                self.assertEqual(len(named), 1, result.stderr)
                self.assertIn("The omp extension moved.ts, which this checkout no longer holds, comes from "
                              + "the private overlay", named[0])
                self.with_overlay_extensions("moved.ts")
                result = self.run_linker(checkout)
                self.assertEqual(os.readlink(link), str(self.overlay_extensions / "moved.ts"))
                self.assertEqual(result.stderr, "")

    def test_only_its_own_extension_links_whose_file_is_gone_are_removed(self) -> None:
        """A link to an overlay extension that the overlay dropped goes without a line, whether it
        spells the checkout's real path or $HOME/.dotfiles; a link elsewhere, live or dangling, and a
        plain file stay."""
        real = self.root / "real-dotfiles"
        self.use_real_checkout(real)
        self.with_overlay_extensions("dropped.ts", "kept.ts")
        _ = self.run_linker(real)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        _ = (elsewhere / "theirs.ts").write_text("// someone else's extension\n")
        (self.extensions / "foreign-live.ts").symlink_to(elsewhere / "theirs.ts")
        (self.extensions / "foreign-dangling.ts").symlink_to(elsewhere / "gone.ts")
        _ = (self.extensions / "plain.ts").write_text("// a plain file\n")
        (self.extensions / "home-spelling.ts").symlink_to(self.home / ".dotfiles/.secrets/dotfiles/omp/extensions/gone.ts")
        (self.overlay_extensions / "dropped.ts").unlink()
        self.assertFalse((self.extensions / "dropped.ts").exists())
        result = self.run_linker(real)
        self.assertEqual(self.extension_links(), {
            "foreign-dangling.ts": str(elsewhere / "gone.ts"),
            "foreign-live.ts": str(elsewhere / "theirs.ts"),
            "kept.ts": str(self.overlay_extensions / "kept.ts"),
            "plain.ts": "<file>",
        })
        self.assertEqual(result.stderr, "")

    def test_an_extensions_link_is_left_for_the_installer(self) -> None:
        """An old ~/.omp/agent/extensions that links to a directory (it may be the checkout's
        omp/extensions/): nothing is written through it, and one line says installers/omp.sh makes it a
        directory."""
        target = self.root / "linked-extensions"
        target.mkdir()
        self.extensions.parent.mkdir(parents=True)
        self.extensions.symlink_to(target)
        self.with_overlay_extensions("moved.ts")
        result = self.run_linker()
        self.assertEqual(list(target.iterdir()), [])
        named = [line for line in result.stderr.splitlines() if str(self.extensions) in line]
        self.assertEqual(len(named), 1, result.stderr)
        self.assertIn("installers/omp.sh", named[0])


if __name__ == "__main__":
    unittest.main()
