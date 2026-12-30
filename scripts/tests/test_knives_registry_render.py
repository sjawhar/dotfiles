#!/usr/bin/env python3
"""scripts/knives-registry-render refuses to overwrite a copy of the knives registry that was
edited by hand since the render last wrote it.

~/.config/knives/repos.toml is rendered from the committed knives/repos.toml. On 2026-12-17 a
[repos.pulumi] entry was pasted into the copy, where `knives register` then said to paste it, and the
render of 2026-12-19T12:28:41Z, run for an unrelated registry change, replaced the copy and
deleted that entry without a word: knives stopped reading the fork's 17 ledger entries, and every
ledger sweep on the machine reported them as unclaimed. The render now keeps the sha256 of what
it wrote in its record, and refuses (exit 3) to replace a plain-file copy that holds other bytes,
printing the hand edit as a diff and naming the file the entry belongs in.

Where the private overlay holds a whole knives/repos.toml, the render writes that one instead, and
records its real path. A copy rendered from the overlay is kept when the overlay is gone: the render
says so and exits 4, until the record is removed.

Each case runs the real script from a scratch checkout with a scratch HOME; RegistryCopy (in
test_dotfiles_follow) is the one oracle of what the render writes from the public file.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_dotfiles_follow import OMP_WORKSPACES, REGISTRY_V1, REGISTRY_V2, RegistryCopy

DOTFILES = Path(__file__).resolve().parents[2]
HAND_EDIT = '\n[repos.pulumi]\nupstream = "https://github.com/pulumi/pulumi.git"\n'


class KnivesRegistryRender(RegistryCopy, unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="knives-registry-render-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.nvme_root = self.root / "nvme"
        self.checkout = self.home / ".dotfiles"
        for name in ("scripts/knives-registry-render", "scripts/overlay-env.sh", "installers/lib.sh"):
            (self.checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(DOTFILES / name, self.checkout / name)
        self.write_source(REGISTRY_V1)

    @property
    def overlay_source(self) -> Path:
        return self.checkout / ".secrets/dotfiles/knives/repos.toml"

    def write_overlay(self, text: str) -> None:
        self.overlay_source.parent.mkdir(parents=True, exist_ok=True)
        self.overlay_source.write_text(text, encoding="utf-8")

    def write_source(self, text: str) -> None:
        (self.checkout / "knives").mkdir(exist_ok=True)
        (self.checkout / "knives/repos.toml").write_text(text, encoding="utf-8")

    def render(self, *flags: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "KNIVES_REGISTRY_NVME_ROOT": str(self.nvme_root),
        }
        return subprocess.run(
            [str(self.render_script()), *flags], capture_output=True, text=True, env=env, check=False
        )

    def first_render(self) -> None:
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V1)

    def hand_edit(self) -> str:
        """Paste an entry into the copy, as `knives register` once said to; return the copy's text."""
        edited = self.copy.read_text() + HAND_EDIT
        self.copy.write_text(edited)
        return edited

    def assert_refused(self, result: subprocess.CompletedProcess[str], edited: str, record: str) -> None:
        """The render exited 3, left the copy and the record as they were, and said why, with the
        hand edit as diff lines and the file the entry belongs in."""
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.copy.read_text(), edited)
        self.assertEqual(self.render_record.read_text(), record)
        self.assertIn("edited by hand", result.stderr)
        for line in HAND_EDIT.strip().splitlines():
            self.assertIn(f"\n+{line}\n", result.stderr)
        self.assertIn(f"{self.checkout}/knives/repos.toml", result.stderr)
        self.assertEqual(list(self.copy.parent.glob("repos.toml.*.*")), [], "no temporary file left behind")

    def test_a_registry_change_refuses_to_replace_a_hand_edited_copy(self) -> None:
        self.first_render()
        edited = self.hand_edit()
        record = self.render_record.read_text()
        self.write_source(REGISTRY_V2)
        for flags in (("--if-changed",), ()):
            with self.subTest(flags=flags):
                self.assert_refused(self.render(*flags), edited, record)

    def test_a_changed_render_script_refuses_to_replace_a_hand_edited_copy(self) -> None:
        self.first_render()
        edited = self.hand_edit()
        record = self.render_record.read_text()
        script = self.render_script()
        script.write_text(script.read_text() + "# one more comment line\n")
        self.assert_refused(self.render("--if-changed"), edited, record)

    def assert_says_the_work_entries_are_left_out(self, result: subprocess.CompletedProcess[str]) -> None:
        """stderr is one line: the overlay's sentence, which says the copy leaves out the work entries."""
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertTrue(lines[0].startswith("knives-registry-render: "), lines[0])
        self.assertIn(f"(knives/repos.toml) comes from the private overlay at {self.checkout}/.secrets/dotfiles, ",
                      lines[0])

    def test_an_unedited_copy_is_replaced_by_the_new_render(self) -> None:
        self.first_render()
        self.write_source(REGISTRY_V2)
        for flags in (("--if-changed",), ()):
            with self.subTest(flags=flags):
                result = self.render(*flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_says_the_work_entries_are_left_out(result)
                self.assert_copy_renders(REGISTRY_V2)

    def test_without_the_overlay_the_public_registry_is_rendered_and_one_line_says_so(self) -> None:
        """The overlay's whole registry only adds the work entries to the public one: without it the
        render writes the public file and says, in one line, that the work entries are left out; a run
        that writes nothing says it too. The overlay's render (the control) says nothing."""
        for flags in ((), ("--if-changed",)):
            with self.subTest(flags=flags):
                result = self.render(*flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_copy_renders(REGISTRY_V1)
                self.assert_says_the_work_entries_are_left_out(result)
        self.write_overlay(REGISTRY_V2)
        result = self.render()
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)

    def test_the_record_holds_the_sha256_of_what_the_render_wrote(self) -> None:
        self.first_render()
        written = hashlib.sha256(self.copy.read_bytes()).hexdigest()
        self.assertIn(f"copy {written}", self.render_record.read_text().splitlines())

    def test_the_record_names_the_real_path_of_the_file_it_rendered(self) -> None:
        self.first_render()
        source = (self.checkout / "knives/repos.toml").resolve()
        self.assertIn(f"source {source}", self.render_record.read_text().splitlines())

    def test_the_record_names_the_target_of_a_symlinked_source(self) -> None:
        target = self.checkout / "knives/registry-target.toml"
        target.write_text(REGISTRY_V1, encoding="utf-8")
        (self.checkout / "knives/repos.toml").unlink()
        (self.checkout / "knives/repos.toml").symlink_to(target.name)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = self.render_record.read_text().splitlines()
        self.assertIn(f"source {target.resolve()}", lines)
        self.assertNotIn(f"source {self.checkout / 'knives/repos.toml'}", lines)

    def test_a_source_whose_real_path_holds_a_line_break_records_no_source(self) -> None:
        for name in ("shared.toml\n", "a\ncopy 0000.toml"):
            with self.subTest(name=name):
                (self.checkout / "knives/shared.toml").write_text("# another file\n", encoding="utf-8")
                target = self.checkout / "knives" / name
                target.write_text(REGISTRY_V1, encoding="utf-8")
                link = self.checkout / "knives/repos.toml"
                link.unlink()
                link.symlink_to(name)
                result = self.render()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                lines = self.render_record.read_text().splitlines()
                self.assertEqual([line.split(" ")[0] for line in lines], ["sha256", "workspaces", "render", "copy", "source"])
                self.assertEqual(lines[-1], "source ")
                target.write_text(REGISTRY_V2, encoding="utf-8")
                result = self.render("--if-changed")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.copy.read_text(), self.rendered(REGISTRY_V2))
                link.unlink()
                target.unlink()
                link.write_text(REGISTRY_V1, encoding="utf-8")
                self.render_record.unlink()

    def test_a_source_that_did_not_change_leaves_a_hand_edited_copy_as_it_is(self) -> None:
        self.first_render()
        edited = self.hand_edit()
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unchanged", result.stdout)
        self.assertEqual(self.copy.read_text(), edited)

    def test_a_hand_edit_the_source_now_holds_byte_for_byte_is_accepted(self) -> None:
        self.first_render()
        self.hand_edit()
        self.write_source(REGISTRY_V1 + HAND_EDIT)
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V1 + HAND_EDIT)

    def test_removing_the_refused_copy_lets_the_next_run_render(self) -> None:
        self.first_render()
        edited = self.hand_edit()
        record = self.render_record.read_text()
        self.write_source(REGISTRY_V2)
        self.assert_refused(self.render("--if-changed"), edited, record)
        self.write_source(REGISTRY_V2 + HAND_EDIT)
        self.copy.unlink()
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V2 + HAND_EDIT)

    def legacy_record(self) -> None:
        """The record an older render wrote: three lines, no `copy` or `source` line."""
        lines = self.render_record.read_text().splitlines(keepends=True)
        self.assertEqual([line.split()[0] for line in lines], ["sha256", "workspaces", "render", "copy", "source"])
        self.render_record.write_text("".join(lines[:3]))

    def test_an_older_record_still_protects_a_hand_edit_when_the_source_is_the_one_it_names(self) -> None:
        self.first_render()
        self.legacy_record()
        edited = self.hand_edit()
        record = self.render_record.read_text()
        script = self.render_script()
        script.write_text(script.read_text() + "# one more comment line\n")
        self.assert_refused(self.render("--if-changed"), edited, record)

    def test_an_older_record_and_an_unedited_copy_render_and_gain_the_copy_line(self) -> None:
        self.first_render()
        self.legacy_record()
        script = self.render_script()
        script.write_text(script.read_text() + "# one more comment line\n")
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V1)

    def test_a_copy_with_no_record_is_rendered(self) -> None:
        self.copy.parent.mkdir(parents=True)
        self.copy.write_text("# what install.sh wrote from an older knives/repos.toml\n")
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V1)

    def assert_overlay_render(self, source: str) -> None:
        """The copy holds the render of SOURCE, and the record names the overlay's file as the one rendered."""
        self.assertEqual(self.copy.read_text(), self.rendered(source))
        lines = self.render_record.read_text().splitlines()
        self.assertEqual(lines[0], f"sha256 {hashlib.sha256(source.encode()).hexdigest()}")
        self.assertEqual(lines[-1], f"source {self.overlay_source.resolve()}")

    def test_the_overlays_registry_is_rendered_where_the_overlay_holds_one(self) -> None:
        self.write_overlay(REGISTRY_V2)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("from .secrets/dotfiles/knives/repos.toml", result.stdout)
        self.assert_overlay_render(REGISTRY_V2)
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unchanged", result.stdout)

    def test_a_copy_rendered_from_the_public_file_is_rendered_again_from_the_overlay(self) -> None:
        self.first_render()
        self.write_overlay(REGISTRY_V2)
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_overlay_render(REGISTRY_V2)

    def test_a_copy_rendered_from_the_overlay_is_kept_when_the_overlay_is_gone(self) -> None:
        self.write_overlay(REGISTRY_V2)
        self.assertEqual(self.render().returncode, 0)
        copy, record = self.copy.read_text(), self.render_record.read_text()
        shutil.rmtree(self.checkout / ".secrets")
        for flags in (("--if-changed",), ()):
            with self.subTest(flags=flags):
                result = self.render(*flags)
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertEqual((self.copy.read_text(), self.render_record.read_text()), (copy, record))
                lines = result.stderr.splitlines()
                self.assertEqual(len(lines), 2, lines)
                self.assertTrue(lines[0].startswith(
                    f"The knives registry that ~/.config/knives/repos.toml holds comes from the private overlay at"
                    f" {self.checkout}/.secrets/dotfiles, "), lines[0])
                self.assertIn(f"remove {self.render_record}", lines[1])
        self.render_record.unlink()
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_copy_renders(REGISTRY_V1)

    def test_the_oh_my_pi_workspaces_line_of_the_overlays_registry_is_rewritten(self) -> None:
        """The overlay's file is the whole registry: the copy holds it byte for byte, except the oh-my-pi
        workspaces line, which the render points at this home's workspaces as it does the public file's."""
        overlay = REGISTRY_V2 + '\n[repos.extra]\nupstream = "https://example.com/extra"\nforbidden = ["WORK-"]\n'
        self.write_overlay(overlay)
        home_workspaces = f"{self.home}/.worktrees/oh-my-pi"
        big_disk = self.nvme_root / self.home.name / "omp-worktrees/branches"
        for where in (home_workspaces, str(big_disk)):
            with self.subTest(workspaces=where):
                if where == str(big_disk):
                    big_disk.parent.parent.mkdir(parents=True)
                result = self.render()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                expected = overlay.replace(OMP_WORKSPACES + "\n", f'workspaces = "{where}"\n')
                self.assertNotEqual(expected, overlay)
                self.assertEqual(self.copy.read_text(), expected)
                self.assertIn('workspaces = "~/.worktrees/hawk"\n', self.copy.read_text())

    def test_a_hand_edit_of_a_copy_rendered_from_the_overlay_names_the_overlays_file(self) -> None:
        self.write_overlay(REGISTRY_V1)
        self.assertEqual(self.render().returncode, 0)
        edited = self.hand_edit()
        record = self.render_record.read_text()
        self.write_overlay(REGISTRY_V2)
        result = self.render("--if-changed")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual((self.copy.read_text(), self.render_record.read_text()), (edited, record))
        self.assertIn(f"A registry entry belongs in {self.overlay_source}", result.stderr)


if __name__ == "__main__":
    unittest.main()
