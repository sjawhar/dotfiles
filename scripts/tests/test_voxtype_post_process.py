#!/usr/bin/env python3
"""voxtype/voxtype-post-process: the spellings of the cleanup prompt.

The prompt that cleans up a dictation lists the spellings voxtype passes in VOXTYPE_VOCABULARY, and
those of the private overlay's voxtype/vocabulary.json after them. The private list only adds to the
public one: without it the dictation is still cleaned up with the public spellings, and one line on
stderr says the private ones are left out.

Technique: the real script in a scratch checkout (voxtype/ and scripts/overlay-env.sh), whose
overlay each case writes or leaves out, with a stand-in curl that records the request body it was
given and answers as the model would; jq is /usr/bin/jq, since the script skips a PATH directory
named for shims.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, override

DOTFILES = Path(__file__).resolve().parents[2]
RAW = "please run the tests again"
CURL = r"""#!/bin/bash
prev=""
for a in "$@"; do
    [ "$prev" != -d ] || printf '%s' "$a" >"$STUB_BODY"
    prev="$a"
done
printf '{"choices":[{"finish_reason":"stop","message":{"content":"Please run the tests again."}}]}'
"""


class VoxtypePostProcess(unittest.TestCase):
    root: Path = Path()
    dotfiles: Path = Path()
    body: Path = Path()
    env: dict[str, str] = {}  # noqa: RUF012

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dotfiles = self.root / "dotfiles"
        for name in ("voxtype/voxtype-post-process", "scripts/overlay-env.sh"):
            (self.dotfiles / name).parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(DOTFILES / name, self.dotfiles / name)
        stubs = self.root / "bin"
        stubs.mkdir()
        _ = (stubs / "curl").write_text(CURL, encoding="utf-8")
        (stubs / "curl").chmod(0o755)
        self.body = self.root / "body.json"
        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(self.root / "home"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "VOXTYPE_WHISPER_API_KEY": "test-key",
            "VOXTYPE_VOCABULARY": "PublicSpelling",
            "STUB_BODY": str(self.body),
        }

    def run_script(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.dotfiles / "voxtype" / "voxtype-post-process")], input=RAW,
                              capture_output=True, text=True, env=self.env, check=False, timeout=60)

    def system_prompt(self) -> str:
        body = cast(dict[str, list[dict[str, str]]], json.loads(self.body.read_text(encoding="utf-8")))
        return body["messages"][0]["content"]

    def test_the_overlays_spellings_follow_the_public_ones(self) -> None:
        vocabulary = self.dotfiles / ".secrets" / "dotfiles" / "voxtype" / "vocabulary.json"
        vocabulary.parent.mkdir(parents=True)
        _ = vocabulary.write_text('["PrivateSpelling"]\n', encoding="utf-8")
        done = self.run_script()
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "Please run the tests again.", ""))
        self.assertTrue(self.system_prompt().endswith("PublicSpelling\nPrivateSpelling"), self.system_prompt())

    def test_without_the_overlay_the_public_spellings_are_used_and_one_line_says_so(self) -> None:
        done = self.run_script()
        self.assertEqual((done.returncode, done.stdout), (0, "Please run the tests again."), done.stderr)
        self.assertTrue(self.system_prompt().endswith("PublicSpelling"), self.system_prompt())
        lines = done.stderr.splitlines()
        self.assertEqual(len(lines), 1, done.stderr)
        self.assertTrue(lines[0].startswith("voxtype-post-process: "), lines[0])
        self.assertIn(f"(voxtype/vocabulary.json) comes from the private overlay at {self.dotfiles}/.secrets/dotfiles, ",
                      lines[0])
        history = (self.root / "data" / "voxtype" / "history.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["raw"] for line in history], [RAW])


if __name__ == "__main__":
    _ = unittest.main()
