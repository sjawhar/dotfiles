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

Each case runs the real script from a scratch checkout with a scratch HOME; RegistryCopy (in
test_dotfiles_follow) is the one oracle of what the render writes.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_dotfiles_follow import REGISTRY_V1, REGISTRY_V2, RegistryCopy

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
        for name in ("scripts/knives-registry-render", "installers/lib.sh"):
            (self.checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(DOTFILES / name, self.checkout / name)
        self.write_source(REGISTRY_V1)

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

    def test_an_unedited_copy_is_replaced_by_the_new_render(self) -> None:
        self.first_render()
        self.write_source(REGISTRY_V2)
        for flags in (("--if-changed",), ()):
            with self.subTest(flags=flags):
                result = self.render(*flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assert_copy_renders(REGISTRY_V2)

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


if __name__ == "__main__":
    unittest.main()
