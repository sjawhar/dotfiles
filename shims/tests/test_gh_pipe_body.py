#!/usr/bin/env python3
"""shims/gh gives gh every byte of a text file an agent's call names, with the public text check installed and
without it.

`gh pr edit 11 --body-file <(…)` names the read end of a pipe, /dev/fd/63, whose bytes can be read once. A gate that
read them would take them from gh, so the public text gate refused such a call, and on 2026-11-23 a builder's body edit
never reached GitHub. Where a check is installed, the shim now reads each such stream into a private unlinked file
before the gate and points the same descriptor at that file (gh_shim_buffer_fds), so the gate and then gh read the same
bytes. Where no check is installed, the shim reads nothing and gh reads the stream itself.

A fake gh, first on PATH, records each call's arguments and the bytes it read from each file the call names. The
gate's check is a stub, which reads whole each file the call names, as the fake gh does, and refuses one that is not a
regular file, as the shared check does. Each case runs a caller's bash line through BoundedTestCase.launch, so the
process substitution is bash's own."""
from __future__ import annotations

import json
import os
import re
import shutil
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
# The bytes gh reads from each file the call names, in order: an option's file, a field's @file, `-` for stdin. -O
# names a file gh writes.
prev="" i=0
for a in "$@"; do
    path=""
    case "$prev" in
        --body-file | -F | --input) path="$a" ;;
        -O) printf 'asset\n' > "$a" ;;
    esac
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
# The public text gate's check as an agent's call meets it: it reads whole each file the call names, as FAKE_GH does
# (an option's file, a field's @file), and refuses one that is not a regular file, as the shared check does
# (`file_ok`). It appends what it reads to $GATE_READ.
GATE_STUB = r"""#!/bin/bash
prev=""
for a in "$@"; do
    path=""
    case "$prev" in --body-file | -F | --input) path="$a" ;; esac
    case "$a" in --body-file=* | --input=*) path="${a#*=}" ;; esac
    [[ "$path" != *=@* ]] || path="${path#*=@}"
    if [[ -n "$path" ]]; then
        [[ -f "$path" ]] || { echo "gate stub: $path is not a regular file" >&2; exit 2; }
        cat -- "$path" >> "$GATE_READ"
    fi
    prev="$a"
done
exit 0
"""
# A body past a pipe's 64 KiB buffer, so the writer of a process substitution waits until the shim has read part of it.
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


class PipeBodyBase(BoundedTestCase):
    """The fixture of both cases: WITH_CHECK says whether the stub check is installed."""

    WITH_CHECK = True

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        write_executable(self.root / "bin" / "gh", FAKE_GH)
        self.gate = write_executable(self.root / "gate-stub", GATE_STUB)
        self.gate_read = self.root / "gate-read"
        self.calls = self.root / "calls"
        self.calls.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        # The shim runs from outside PATH, so it takes the fake gh first (real_gh in shims/gh).
        path = os.pathsep.join([str(self.root / "bin"), *(entry for entry in os.environ["PATH"].split(os.pathsep)
                                                          if entry and Path(entry).resolve() != SHIMS.resolve())])
        if not self.WITH_CHECK:
            # No check anywhere the shim looks: a check this machine has on PATH would change what the case tests.
            path = os.pathsep.join([str(self.root / "bin"), "/usr/bin", "/bin"])
            self.assertIsNone(shutil.which("public-leak-check.sh", path=path))
        inherited = {name: value for name, value in base_environment().items()
                     if not name.startswith(("GH_", "GIT_SSH", "KNIVES_", "PUBLIC_LEAK_CHECK"))}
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
            "GATE_READ": str(self.gate_read),
            # The checks are off by default (scripts/leak-check.sh, dispatch://INFRA-3905). These
            # cases are about what they do when they run, so each names them on; their off cases
            # are in test_leak_check_off.py.
            "DOTFILES_LEAK_CHECK": "on",
        }
        if self.WITH_CHECK:
            self.agent["PUBLIC_LEAK_CHECK"] = str(self.gate)

    def run_line(self, line: str, input: bytes | None = None, body: str = "", **extra: str
                 ) -> subprocess.CompletedProcess[bytes]:
        """LINE, an agent's bash line that runs "$GH", with EXTRA in its environment and INPUT on its stdin; $BODY
        names a file that holds BODY, and $JSON one that holds an --input payload carrying it."""
        for old in self.calls.iterdir():
            old.unlink()
        (self.root / "body").write_text(body, encoding="utf-8")
        (self.root / "body.json").write_text(json.dumps({"body": body}), encoding="utf-8")
        return self.launch(["bash", "-c", line], cwd=self.work, input=input, text=False, env={
            **self.agent, "BODY": str(self.root / "body"), "JSON": str(self.root / "body.json"), **extra})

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


class WithACheck(PipeBodyBase):

    def test_a_process_substitution_reaches_gh_whole_after_the_gate_reads_it(self) -> None:
        for name, line in PIPE_FORMS:
            with self.subTest(form=name):
                self.gate_read.unlink(missing_ok=True)
                result = self.run_line(line, body=LONG)
                sent = json.dumps({"body": LONG}) if "--input" in name else LONG
                arguments = self.assert_sent(result, sent.encode())
                self.assertTrue(any(re.search(r"/dev/fd/\d+$", argument) for argument in arguments), arguments)
                # The gate stub refuses a file that is not a regular file: it read the shim's buffer.
                self.assertEqual(self.gate_read.read_bytes(), sent.encode())

    def test_a_regular_file_and_standard_input_still_reach_gh(self) -> None:
        (self.work / "body.md").write_text(LONG, encoding="utf-8")
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file body.md'), LONG.encode())
        self.assertEqual(self.gate_read.read_bytes(), LONG.encode())
        self.gate_read.unlink()
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file /dev/stdin', input=LONG.encode()),
                         LONG.encode())
        self.assertEqual(self.gate_read.read_bytes(), LONG.encode())

    def test_a_stream_past_64_mib_is_refused_and_named(self) -> None:
        result = self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file <(head -c 67108865 /dev/zero)')
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertRegex(stderr, r"gh shim: refusing: /dev/fd/\d+ is over 64 MiB")
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(list(self.tmpdir.iterdir()), [], "the shim left its buffer behind")

    def test_a_descriptor_gh_writes_is_left_to_gh(self) -> None:
        # `-O >(…)` names the write end of a pipe: the shim reads nothing from it, and gh writes the asset there.
        out = self.root / "asset"
        line = '"$GH" release download v1 -R "$REPO" -O >(cat > "$OUT"); status=$?; wait $!; exit $status'
        result = self.run_line(line, OUT=str(out))
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(out.read_bytes(), b"asset\n")

    def test_a_fifo_named_by_its_own_path_is_left_to_the_gate(self) -> None:
        # mkfifo's pipe has a path of its own, which the shim cannot point at a file: the gate gets that path, and the
        # stub refuses it as no regular file. Nothing opens the pipe, so no writer is needed.
        os.mkfifo(self.work / "pipe")
        result = self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file pipe')
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("gate stub: pipe is not a regular file", stderr)
        self.assertEqual(self.gh_calls(), [])


class WithoutACheck(PipeBodyBase):
    WITH_CHECK = False

    def test_a_process_substitution_reaches_gh_whole(self) -> None:
        for name, line in PIPE_FORMS:
            with self.subTest(form=name):
                result = self.run_line(line, body=LONG)
                sent = json.dumps({"body": LONG}) if "--input" in name else LONG
                arguments = self.assert_sent(result, sent.encode())
                self.assertTrue(any(re.search(r"/dev/fd/\d+$", argument) for argument in arguments), arguments)
                self.assertFalse(self.gate_read.exists(), "the gate ran with no check installed")

    def test_a_regular_file_and_standard_input_reach_gh(self) -> None:
        (self.work / "body.md").write_text(LONG, encoding="utf-8")
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file body.md'), LONG.encode())
        self.assert_sent(self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file /dev/stdin', input=LONG.encode()),
                         LONG.encode())

    def test_a_stream_past_64_mib_reaches_gh_unbuffered(self) -> None:
        result = self.run_line('"$GH" pr edit 11 -R "$REPO" --body-file <(head -c 67108865 /dev/zero)')
        self.assert_sent(result, b"\0" * 67108865)
        self.assertEqual(list(self.tmpdir.iterdir()), [], "the shim buffered a stream with no check installed")


if __name__ == "__main__":
    unittest.main()
