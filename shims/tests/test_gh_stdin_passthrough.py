#!/usr/bin/env python3
"""shims/gh hands an agent's call to gh with its standard input and every descriptor it names untouched, so gh reads
each byte of the text the call names.

`gh pr edit 11 --body-file <(…)` names the read end of a pipe, /dev/fd/63, whose bytes can be read once: a shim that
read them would take them from gh. `--body-file /dev/stdin` names the shim's own standard input.

A stand-in for the real gh, first on PATH, records each call's arguments and the bytes it read from each file the call
names. Each case runs an agent's bash line through BoundedTestCase.launch, so the process substitution is bash's own."""
from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, base_environment, write_executable

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = SHIMS.parent
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
REPO = "o/priv"
FAKE_GH = r"""#!/bin/bash
n=$(find "$CALLS" -name '*.args' | wc -l)
printf '%s\0' "$@" > "$CALLS/$n.args"
# The bytes gh reads from each file the call names, in order: an option's file, a field's @file, `-` for stdin.
prev="" i=0
for a in "$@"; do
    path=""
    case "$prev" in --body-file | -F | --input) path="$a" ;; esac
    case "$a" in --body-file=* | --input=*) path="${a#*=}" ;; esac
    [[ "$path" != *=@* ]] || path="${path#*=@}"
    if [[ -n "$path" ]]; then
        if [[ "$path" == - ]]; then cat; else cat -- "$path"; fi > "$CALLS/$n.$i.read"
        i=$((i + 1))
    fi
    prev="$a"
done
exit 0
"""
# A body past a pipe's 64 KiB buffer, so the writer of a process substitution waits until gh has read part of it.
LONG = "Reviewed at abc123; nothing to add.\n" * 4000
# Each way a call names a process substitution, as a caller's bash line: (name, line). $BODY names a file that holds
# the text, $JSON one with an --input payload that carries it: an environment variable holds at most 128 KiB.
PIPE_FORMS = (
    ("pr edit --body-file <(…)", '"$GH" pr edit 11 -R "$REPO" --body-file <(cat -- "$BODY")'),
    ("pr comment -F <(…)", '"$GH" pr comment 11 -R "$REPO" -F <(cat -- "$BODY")'),
    ("issue edit --body-file=<(…)", '"$GH" issue edit 4 -R "$REPO" --body-file=<(cat -- "$BODY")'),
    ("api -F body=@<(…)", '"$GH" api -X PATCH "repos/$REPO/pulls/11" -F body=@<(cat -- "$BODY")'),
    ("api -F body=@/dev/fd/3 3< <(…)", '"$GH" api -X PATCH "repos/$REPO/pulls/11" -F body=@/dev/fd/3 3< <(cat -- "$BODY")'),
    ("api --input <(…)", '"$GH" api -X PATCH "repos/$REPO/pulls/11" --input <(cat -- "$JSON")'),
)


class GhStdinPassthrough(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        write_executable(self.root / "bin" / "gh", FAKE_GH)
        self.calls = self.root / "calls"
        self.calls.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        # The shim runs from outside PATH, so it takes the fake gh first (real_gh in shims/gh).
        path = os.pathsep.join([str(self.root / "bin"), *(entry for entry in os.environ["PATH"].split(os.pathsep)
                                                          if entry and Path(entry).resolve() != SHIMS.resolve())])
        inherited = {name: value for name, value in base_environment().items()
                     if not name.startswith(("GH_", "GIT_SSH", "KNIVES_"))}
        self.agent = {
            **inherited,
            "PATH": path,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "TMPDIR": str(self.tmpdir),
            "DOTFILES_DIR": str(DOTFILES),
            "KNIVES_GH_BYPASS": "1",
            "CALLS": str(self.calls),
            "GH": str(GH),
            "REPO": REPO,
            "OMP_SESSION_ID": SESSION,
        }

    def run_line(self, line: str, input: bytes | None = None, body: str = "") -> subprocess.CompletedProcess[bytes]:
        """LINE, an agent's bash line that runs "$GH", with INPUT on its stdin; $BODY names a file that holds BODY, and
        $JSON one that holds an --input payload carrying it."""
        for old in self.calls.iterdir():
            old.unlink()
        (self.root / "body").write_text(body, encoding="utf-8")
        (self.root / "body.json").write_text(json.dumps({"body": body}), encoding="utf-8")
        return self.launch(["bash", "-c", line], cwd=self.work, input=input, text=False, env={
            **self.agent, "BODY": str(self.root / "body"), "JSON": str(self.root / "body.json")})

    def gh_calls(self) -> list[tuple[list[str], list[bytes]]]:
        """Each call the fake gh got: its arguments, and the bytes it read from each file."""
        found: list[tuple[list[str], list[bytes]]] = []
        for n in range(len(list(self.calls.glob("*.args")))):
            arguments = (self.calls / f"{n}.args").read_bytes().split(b"\0")[:-1]
            reads: list[bytes] = []
            while (read := self.calls / f"{n}.{len(reads)}.read").exists():
                reads.append(read.read_bytes())
            found.append(([a.decode("utf-8", "surrogateescape") for a in arguments], reads))
        return found

    def assert_sent(self, result: subprocess.CompletedProcess[bytes], *reads: bytes) -> list[str]:
        """The call ran once, and gh read READS, every byte, from the files it names; returns its arguments."""
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][1], list(reads))
        return calls[0][0]

    def test_a_process_substitution_reaches_gh_whole(self) -> None:
        for name, line in PIPE_FORMS:
            with self.subTest(form=name):
                result = self.run_line(line, body=LONG)
                sent = json.dumps({"body": LONG}) if "--input" in name else LONG
                arguments = self.assert_sent(result, sent.encode())
                self.assertTrue(any(re.search(r"/dev/fd/\d+$", argument) for argument in arguments), arguments)

    def test_a_regular_file_and_standard_input_reach_gh(self) -> None:
        (self.work / "body.md").write_text(LONG, encoding="utf-8")
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file body.md'), LONG.encode())
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file /dev/stdin', input=LONG.encode()),
                         LONG.encode())


if __name__ == "__main__":
    unittest.main()
