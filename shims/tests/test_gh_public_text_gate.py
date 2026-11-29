#!/usr/bin/env python3
"""scripts/public-text-gate gives a gh command line to the shared public text check, and shims/gh
refuses the call when the check refuses it. A stub check records the argv it was given and returns
the code the test asks for, so these tests need no network and no real check on the machine. The
last pair of Gate tests covers a machine with no check at all: a read runs, a write is refused. The
Stdin tests cover the check's exit 4 (the call reads text from stdin): the shim reads stdin into an
unlinked private file, hands it to the check again as PUBLIC_LEAK_CHECK_STDIN=/dev/fd/N, and gives gh
the same bytes only when that second check passes."""

import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SHIMS = Path(__file__).parents[1]
DOTFILES = SHIMS.parent
GATE = DOTFILES / "scripts" / "public-text-gate"
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_LOG"
exit ${STUB_RC:-0}
"""
# A check that asks for stdin (exit 4) when no buffer is handed over, as the shared check does for `--input -`; with
# a buffer it records how the buffer was handed over and the bytes it read, then exits STUB_RC2.
STDIN_STUB = """#!/bin/bash
printf 'run pointer=%s\\n' "${PUBLIC_LEAK_CHECK_STDIN:-none}" >> "$STUB_LOG"
[ -n "${PUBLIC_LEAK_CHECK_STDIN:-}" ] || exit 4
[[ $PUBLIC_LEAK_CHECK_STDIN =~ ^/dev/fd/[0-9]+$ ]] && [ -f "$PUBLIC_LEAK_CHECK_STDIN" ] || exit 2
cat "$PUBLIC_LEAK_CHECK_STDIN" > "$STUB_READ"
exit ${STUB_RC2:-0}
"""
FAKE_GH = """#!/bin/bash
printf '%s\\n' "$*" >> "$GH_LOG"
[ -z "${GH_STDIN:-}" ] || cat > "$GH_STDIN"
exit 0
"""


def leak_terms_check():
    """scripts/leak-terms-check as a module, for its tables of the gh commands whose text it reads."""
    loader = importlib.machinery.SourceFileLoader("leak_terms_check_gate", str(DOTFILES / "scripts" / "leak-terms-check"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.stub = self.bin / "stub-check"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.stub_log = self.tmp / "stub.log"
        self.stub_log.touch()
        fake_gh = self.bin / "gh"
        fake_gh.write_text(FAKE_GH)
        fake_gh.chmod(0o755)
        self.gh_log = self.tmp / "gh.log"
        self.gh_log.touch()
        self.env = {
            **{k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_CONFIG_", "PUBLIC_LEAK_CHECK"))},
            # The shim takes no gh above its own PATH entry (real_gh in shims/gh), so this checkout's
            # shims/, which a run inside the checkout has on PATH, is left out: the shim runs from outside PATH and
            # takes the fake gh first.
            "PATH": os.pathsep.join([str(self.bin), *(entry for entry in os.environ["PATH"].split(os.pathsep)
                                                      if Path(entry).resolve() != SHIMS.resolve())]),
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "DOTFILES_DIR": str(DOTFILES),
            "STUB_LOG": str(self.stub_log),
            "GH_LOG": str(self.gh_log),
            "KNIVES_GH_BYPASS": "1",
            "OMP_SESSION_ID": SESSION,
        }
        (self.tmp / "home").mkdir()
        (self.tmp / "config").mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_gate(self, *argv, rc="0", check_path=None):
        env = {**self.env, "STUB_RC": rc}
        if check_path is not None:
            env["PUBLIC_LEAK_CHECK"] = check_path
        return subprocess.run([str(GATE), *argv], env=env, capture_output=True, text=True, check=False)

    def run_shim(self, *argv, rc="0", check_path=None):
        env = {**self.env, "STUB_RC": rc}
        if check_path is not None:
            env["PUBLIC_LEAK_CHECK"] = check_path
        return subprocess.run([str(GH), *argv], env=env, capture_output=True, text=True, check=False)


class Gate(Base):
    def test_gate_hands_the_whole_command_line_to_the_check(self):
        result = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "hello", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_log.read_text().strip(), "gh-guard pr comment 9 -R o/r --body hello")

    def test_gate_hands_a_one_word_call_after_a_double_dash(self):
        # `<check> gh-guard WORD` is a call of two arguments whose first is a mode word: the shape
        # of a pre-push hook's call, which leak-check-v33 and later refuse. One word goes after `--`.
        result = self.run_gate("status", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_log.read_text().strip(), "gh-guard -- status")

    def test_gate_refuses_when_the_check_refuses(self):
        result = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x", rc="3", check_path=str(self.stub))
        self.assertNotEqual(result.returncode, 0)

    def test_gate_finds_the_check_on_path(self):
        on_path = self.bin / "public-leak-check.sh"
        shutil.copy(self.stub, on_path)
        result = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh-guard pr comment", self.stub_log.read_text())

    def test_gate_finds_the_check_through_the_machine_pointer(self):
        pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(str(self.stub))
        result = self.run_gate("issue", "comment", "1", "-R", "o/r", "--body", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh-guard issue comment", self.stub_log.read_text())

    def test_without_a_check_a_read_runs_and_a_write_is_refused(self):
        read = self.run_gate("pr", "view", "9", "-R", "o/r")
        self.assertEqual(read.returncode, 0, read.stderr)
        write = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x")
        self.assertEqual(write.returncode, 1)
        self.assertIn("no public text check", write.stderr)
        api = self.run_gate("api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=x")
        self.assertEqual(api.returncode, 1)
        self.assertEqual(self.stub_log.read_text(), "")

    def test_without_a_check_each_call_whose_text_the_term_check_reads_is_refused(self):
        # With no check, the gate refuses each command whose text scripts/leak-terms-check reads (GH_TEXT_COMMANDS),
        # under each alias gh gives it (GH_GROUP_ALIASES, GH_SUBCOMMAND_ALIASES, which test_gh_leak_terms.py holds to
        # gh's help), and lists no other, with options before its words or between them, as shims/gh finds them. A
        # call whose text the term check does not read runs.
        module = leak_terms_check()
        spellings = []
        for group, sub in module.GH_TEXT_COMMANDS:
            if group == "api":
                continue
            first, *middle = group.split()
            firsts = [first, *(alias for alias, name in module.GH_GROUP_ALIASES.items() if name == first)]
            subs = [sub, *(alias for (where, alias), name in module.GH_SUBCOMMAND_ALIASES.items()
                           if (where, name) == (group, sub))]
            spellings += [[word, *middle, last] for word in firsts for last in subs]
        for spelling in spellings:
            for argv in ([*spelling, "1"], ["-R", "o/r", *spelling, "1"], [spelling[0], "-R", "o/r", *spelling[1:]]):
                with self.subTest(argv=argv):
                    result = self.run_gate(*argv)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("no public text check", result.stderr)
        for argv in (["pr", "view", "9"], ["-R", "o/r", "pr", "view", "9"], ["pr", "-R", "o/r", "checkout", "1"],
                     ["issue", "artifact", "list", "1"], ["repo", "deploy-key", "list"], ["codespace", "ports"],
                     ["event", "subscription", "list"], ["cs", "delete", "-c", "x"]):
            with self.subTest(argv=argv):
                result = self.run_gate(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_log.read_text(), "")
        text = GATE.read_text(encoding="utf-8")
        listed = re.findall(r"'([a-z][a-z-]*(?: [a-z][a-z-]*){1,2})'", text[text.index("_writes=0"):text.index("== api ]]")])
        self.assertEqual(sorted(listed), sorted(" ".join(spelling) for spelling in spellings))


class Shim(Base):
    def test_shim_stops_a_refused_write_before_gh_runs(self):
        result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", rc="3", check_path=str(self.stub))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.gh_log.read_text(), "", "gh ran although the check refused the text")

    def test_shim_runs_gh_when_the_check_passes(self):
        result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr comment 9 -R o/r --body x", self.gh_log.read_text())

    def test_shim_asks_the_check_about_an_api_write(self):
        result = self.run_shim("api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=x",
                               rc="3", check_path=str(self.stub))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.gh_log.read_text(), "")

    def test_shim_lets_a_read_through(self):
        result = self.run_shim("pr", "view", "9", "-R", "o/r", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr view 9 -R o/r", self.gh_log.read_text())


class Stdin(Base):
    BODY = b'{"event": "COMMENT", "body": "Reviewed at abc123."}\n\x00binary\xff\n'

    def run_stdin(self, extra=None, data=BODY, rc2="0"):
        stub = self.bin / "stdin-check"
        stub.write_text(STDIN_STUB)
        stub.chmod(0o755)
        (self.tmp / "t").mkdir(exist_ok=True)
        env = {**self.env, "PUBLIC_LEAK_CHECK": str(stub), "STUB_RC2": rc2, "STUB_READ": str(self.tmp / "read"),
               "GH_STDIN": str(self.tmp / "gh-stdin"), "TMPDIR": str(self.tmp / "t"), **(extra or {})}
        result = subprocess.run([str(GH), "api", "--method", "POST", "repos/o/r/pulls/1/reviews", "--input", "-"],
                                env=env, input=data, capture_output=True, check=False)
        return result, self.stub_log.read_text().splitlines(), sorted((self.tmp / "t").iterdir())

    def test_shim_buffers_stdin_and_gh_gets_the_bytes_the_check_read(self):
        result, runs, left = self.run_stdin()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runs[0], "run pointer=none")
        self.assertRegex(runs[1], r"^run pointer=/dev/fd/[0-9]+$")
        self.assertEqual((self.tmp / "read").read_bytes(), self.BODY)
        self.assertEqual((self.tmp / "gh-stdin").read_bytes(), self.BODY)
        self.assertEqual(left, [], "the shim left its stdin buffer behind")

    def test_shim_refuses_when_the_check_refuses_the_buffered_stdin(self):
        result, runs, left = self.run_stdin(rc2="3")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.gh_log.read_text(), "", "gh ran although the check refused the stdin")
        self.assertEqual(left, [])

    def test_shim_clears_a_stdin_pointer_its_caller_set(self):
        # A caller-set pointer to a file of clean text made the check read that file while gh sent the real stdin.
        decoy = self.tmp / "decoy"
        decoy.write_text("clean")
        result, runs, _ = self.run_stdin(extra={"PUBLIC_LEAK_CHECK_STDIN": str(decoy)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runs[0], "run pointer=none")
        self.assertNotIn(str(decoy), "\n".join(runs))
        self.assertEqual((self.tmp / "read").read_bytes(), self.BODY)

    def test_shim_refuses_stdin_over_64_mib(self):
        result, runs, left = self.run_stdin(data=b"a" * (64 * 1024 * 1024 + 1))
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"over 64 MiB", result.stderr)
        self.assertEqual(self.gh_log.read_text(), "")
        self.assertEqual(len(runs), 1, "the check was run on stdin it cannot read whole")
        self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
