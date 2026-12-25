#!/usr/bin/env python3
"""scripts/public-text-gate gives a gh command line to the shared public text check, and shims/gh
refuses the call when the check finds something (exit 3), for an agent's call and a person's alike. A
stub check records the argv it was given and returns the code the test asks for, so these tests need
no network and no real check on the machine. A check that cannot finish (no check at all, another
exit, no answer within the deadline) lets every call run, a write included, with one warning line and
one record of the miss. The Stdin tests cover the check's exit 4 (the call reads text from stdin):
the shim reads stdin into an unlinked private file, hands it to the check again as
PUBLIC_LEAK_CHECK_STDIN=/dev/fd/N, and gives gh the same bytes only when that second check passes."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast

from bounded_launch import AGENT_MARKERS

SHIMS = Path(__file__).parents[1]
DOTFILES = SHIMS.parent
GATE = DOTFILES / "scripts" / "public-text-gate"
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_LOG"
sleep "${STUB_SLEEP:-0}"
exit ${STUB_RC:-0}
"""
WARNING = re.compile(r"^LEAK CHECK DID NOT FINISH: (.+)\. This gh call went out unchecked\.$", re.MULTILINE)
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
               if not k.startswith(("GIT_CONFIG_", "PUBLIC_LEAK_CHECK")) and k != "GH_CONFIG_DIR"},
            # The shim takes no gh above its own PATH entry (real_gh in shims/gh), so this checkout's
            # shims/, which a run inside the checkout has on PATH, is left out: the shim runs from outside PATH and
            # takes the fake gh first.
            "PATH": os.pathsep.join([str(self.bin), *(entry for entry in os.environ["PATH"].split(os.pathsep)
                                                      if Path(entry).resolve() != SHIMS.resolve())]),
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_STATE_HOME": str(self.tmp / "state"),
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

    def misses(self) -> list[dict[str, str]]:
        path = self.tmp / "state" / "public-leak-check" / "misses.jsonl"
        if not path.exists():
            return []
        return [cast(dict[str, str], json.loads(line)) for line in path.read_text().splitlines()]

    def assert_misses(self, stderrs: list[str], why: str) -> None:
        """One warning line in each of STDERRS, and one record of each, whose reason matches WHY."""
        records = self.misses()
        self.assertEqual(len(records), len(stderrs), records)
        for stderr, record in zip(stderrs, records):
            warnings = cast(list[str], WARNING.findall(stderr))
            self.assertEqual(len(warnings), 1, stderr)
            self.assertRegex(warnings[0], why)
            self.assertEqual(record, {"time": record["time"], "mode": "gh-guard", "destination": "", "why": warnings[0]})
            self.assertRegex(record["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def as_person(self) -> dict[str, str]:
        """The environment of a person's own call: no agent marker at all."""
        return {k: v for k, v in self.env.items() if k not in AGENT_MARKERS and not k.startswith(("PI_", "LEGION_"))}

    def pin_no_check(self):
        """No check anywhere the gate and the shim look: a check this machine has on PATH would change the case."""
        self.env["PATH"] = os.pathsep.join([str(self.bin), "/usr/bin", "/bin"])
        self.assertIsNone(shutil.which("public-leak-check.sh", path=self.env["PATH"]))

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
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.misses(), [], "a finding is not a miss")

    def test_gate_lets_the_call_run_when_the_check_cannot_finish(self):
        results = [self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x", rc=rc, check_path=str(self.stub))
                   for rc in ("1", "2", "5")]
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_misses([result.stderr for result in results],
                           rf"^the leak check {re.escape(str(self.stub))} exited [125]$")

    def test_gate_passes_the_checks_request_for_stdin_on(self):
        result = self.run_gate("api", "--input", "-", "repos/o/r/issues", rc="4", check_path=str(self.stub))
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.misses(), [])

    def test_gate_stops_a_check_past_the_deadline(self):
        env = {**self.env, "STUB_SLEEP": "300", "PUBLIC_LEAK_CHECK_DEADLINE": "1", "PUBLIC_LEAK_CHECK": str(self.stub)}
        result = subprocess.run([str(GATE), "pr", "comment", "9", "--body", "x"], env=env, capture_output=True,
                                text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_misses([result.stderr], r"did not finish within 1 s$")

    def test_gate_finds_the_check_on_path(self):
        on_path = self.bin / "public-leak-check.sh"
        shutil.copy(self.stub, on_path)
        result = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh-guard pr comment", self.stub_log.read_text())

    def test_the_installed_pointer_wins_over_path_and_the_variable(self):
        pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(str(self.stub))
        passing = self.bin / "public-leak-check.sh"
        passing.write_text("#!/bin/sh\nexit 0\n")
        passing.chmod(0o755)
        gate = self.run_gate("pr", "comment", "9", "--body", "x", rc="3", check_path=str(passing))
        self.assertEqual(gate.returncode, 3, gate.stderr)
        shim = self.run_shim("pr", "comment", "9", "--body", "x", rc="3", check_path=str(passing))
        self.assertEqual(shim.returncode, 1, shim.stderr)
        self.assertEqual(self.gh_log.read_text(), "")
        self.assertEqual(self.stub_log.read_text().splitlines(), ["gh-guard pr comment 9 --body x"] * 2)

    def test_a_pointer_that_is_no_regular_file_is_a_miss_and_does_not_block(self):
        self.pin_no_check()
        pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        os.mkfifo(pointer)
        gate = subprocess.run([str(GATE), "pr", "comment", "9", "--body", "x"], env={**self.env, "STUB_RC": "3"},
                              capture_output=True, text=True, check=False, timeout=30)
        shim = subprocess.run([str(GH), "pr", "comment", "9", "--body", "x"], env={**self.env, "STUB_RC": "3"},
                              capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual((gate.returncode, shim.returncode), (0, 0), gate.stderr + shim.stderr)
        self.assertIn("pr comment 9 --body x", self.gh_log.read_text())
        self.assert_misses([gate.stderr, shim.stderr], r"^the pointer \S+ is not a readable regular file$")

    def test_gate_finds_the_check_through_the_machine_pointer(self):
        pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(str(self.stub))
        result = self.run_gate("issue", "comment", "1", "-R", "o/r", "--body", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh-guard issue comment", self.stub_log.read_text())

    def test_without_a_check_every_call_runs(self):
        self.pin_no_check()
        read = self.run_gate("pr", "view", "9", "-R", "o/r")
        self.assertEqual(read.returncode, 0, read.stderr)
        write = self.run_gate("pr", "comment", "9", "-R", "o/r", "--body", "x")
        self.assertEqual(write.returncode, 0, write.stderr)
        api = self.run_gate("api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=x")
        self.assertEqual(api.returncode, 0, api.stderr)
        self.assertEqual(self.stub_log.read_text(), "")
        self.assert_misses([read.stderr, write.stderr, api.stderr], r"^no leak check is installed \(")

    def test_a_check_named_but_not_executable_lets_the_call_run_with_a_warning(self):
        missing = self.tmp / "no-such-check"
        for name in ("pointer", "PUBLIC_LEAK_CHECK"):
            with self.subTest(named_by=name):
                if name == "pointer":
                    self.pin_no_check()
                    pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
                    pointer.parent.mkdir(parents=True, exist_ok=True)
                    pointer.write_text(f"{missing}\n")
                    gate, shim = self.run_gate("pr", "comment", "9", "--body", "x"), self.run_shim("pr", "comment", "9", "--body", "x")
                else:
                    gate = self.run_gate("pr", "comment", "9", "--body", "x", check_path=str(missing))
                    shim = self.run_shim("pr", "comment", "9", "--body", "x", check_path=str(missing))
                self.assertEqual((gate.returncode, shim.returncode), (0, 0), gate.stderr + shim.stderr)
                self.assertIn("pr comment 9 --body x", self.gh_log.read_text())
                self.assert_misses([gate.stderr, shim.stderr], rf"^the leak check {re.escape(str(missing))} is not an executable file$")
                (self.tmp / "state" / "public-leak-check" / "misses.jsonl").unlink()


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

    def test_a_persons_call_goes_through_the_check_too(self):
        self.env = self.as_person()
        refused = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", rc="3", check_path=str(self.stub))
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertEqual(self.gh_log.read_text(), "", "gh ran although the check refused the text")
        result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr comment 9 -R o/r --body x", self.gh_log.read_text())
        self.assertEqual(self.stub_log.read_text().splitlines(), ["gh-guard pr comment 9 -R o/r --body x"] * 2)

    def test_shim_runs_gh_when_the_check_cannot_finish(self):
        for env in (self.env, self.as_person()):
            with self.subTest(agent="OMP_SESSION_ID" in env):
                self.env = env
                (self.tmp / "state").mkdir(exist_ok=True)
                for path in (self.tmp / "state").rglob("misses.jsonl"):
                    path.unlink()
                result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", rc="2",
                                       check_path=str(self.stub))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("pr comment 9 -R o/r --body x", self.gh_log.read_text())
                self.assert_misses([result.stderr], r"exited 2$")

    def test_a_persons_git_credential_request_skips_the_check(self):
        self.env = self.as_person()
        result = self.run_shim("auth", "git-credential", "get", rc="3", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("auth git-credential get", self.gh_log.read_text())
        self.assertEqual(self.stub_log.read_text(), "")

    def test_shim_lets_a_read_through(self):
        result = self.run_shim("pr", "view", "9", "-R", "o/r", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr view 9 -R o/r", self.gh_log.read_text())

    def test_an_unreadable_pointer_names_no_check(self):
        # The gate reads such a pointer as no check, so the shim must too: under set -e its failed read stopped gh.
        self.pin_no_check()
        pointer = Path(self.env["XDG_CONFIG_HOME"]) / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(str(self.stub))
        pointer.chmod(0)
        try:
            if os.access(pointer, os.R_OK):
                self.skipTest("this user reads a mode-000 file (root), so the case cannot be made")
            result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x")
        finally:
            pointer.chmod(0o600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr comment 9 -R o/r --body x", self.gh_log.read_text())
        self.assertEqual(self.stub_log.read_text(), "")
        self.assert_misses([result.stderr], r"^the pointer \S+/public-leak-check/path is not a readable regular file$")

    def test_a_gate_that_cannot_run_lets_the_call_go_with_a_warning(self):
        self.env = {**self.as_person(), "DOTFILES_DIR": str(self.tmp / "no-dotfiles")}
        result = self.run_shim("pr", "comment", "9", "-R", "o/r", "--body", "x", rc="3", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr comment 9 -R o/r --body x", self.gh_log.read_text())
        self.assert_misses([result.stderr], r"/scripts/public-text-gate exited 127$")

    def test_a_checks_output_is_shown_for_a_verdict_and_left_out_otherwise(self):
        stub = self.bin / "loud-check"
        stub.write_text('#!/bin/bash\necho "INPUT-MARKER $*" >&2\necho "INPUT-MARKER-OUT $*"\nexit ${STUB_RC:-0}\n')
        stub.chmod(0o755)
        refused = self.run_gate("pr", "comment", "9", "--body", "x", rc="3", check_path=str(stub))
        self.assertEqual(refused.returncode, 3)
        self.assertIn("INPUT-MARKER", refused.stderr)
        failed = self.run_gate("pr", "comment", "9", "--body", "x", rc="2", check_path=str(stub))
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertNotIn("INPUT-MARKER", failed.stderr + failed.stdout)
        self.assert_misses([failed.stderr], r"exited 2$")
        self.assertNotIn("INPUT-MARKER", json.dumps(self.misses()))

    def test_aliases_are_expanded_before_the_check_and_a_shell_alias_is_refused(self):
        self.env = self.as_person()
        config = Path(self.env["XDG_CONFIG_HOME"]) / "gh" / "config.yml"
        config.parent.mkdir(parents=True)
        config.write_text("aliases:\n    prv: pr view\n    bad: '!gh pr comment 9 --body x'\n")
        result = self.run_shim("prv", "9", "-R", "o/r", check_path=str(self.stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_log.read_text().splitlines(), ["gh-guard pr view 9 -R o/r"])
        self.assertIn("pr view 9 -R o/r", self.gh_log.read_text())
        refused = self.run_shim("bad", check_path=str(self.stub))
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("A shell alias can write without a text check", refused.stderr)
        self.assertNotIn("comment", self.gh_log.read_text())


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

    def test_a_stdin_buffer_that_cannot_be_made_lets_the_untouched_stream_through(self):
        # A mktemp that fails for the shim's stdin buffer alone (the gate makes a file of its own too).
        fake = self.bin / "mktemp"
        fake.write_text('#!/bin/bash\ncase "$*" in *gh-shim-stdin*) exit 1 ;; esac\nexec /usr/bin/mktemp "$@"\n')
        fake.chmod(0o755)
        result, runs, _ = self.run_stdin()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runs, ["run pointer=none"])
        self.assertEqual((self.tmp / "gh-stdin").read_bytes(), self.BODY)
        self.assertRegex(result.stderr.decode(), r"(?m)^LEAK CHECK DID NOT FINISH: cannot make the private file that holds stdin for the leak check\. This gh call went out unchecked\.$")
        self.assertEqual(len(self.misses()), 1)

    def test_a_descriptor_buffer_that_cannot_be_made_lets_the_untouched_stream_through(self):
        fake = self.bin / "mktemp"
        fake.write_text('#!/bin/bash\ncase "$*" in *gh-shim-fd*) exit 1 ;; esac\nexec /usr/bin/mktemp "$@"\n')
        fake.chmod(0o755)
        env = {**self.env, "PUBLIC_LEAK_CHECK": str(self.stub), "GH_STDIN": str(self.tmp / "gh-stdin")}
        result = subprocess.run([str(GH), "pr", "edit", "11", "-R", "o/r", "--body-file", "/dev/stdin"],
                                env=env, input=self.BODY, capture_output=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.tmp / "gh-stdin").read_bytes(), self.BODY)
        self.assertEqual(self.stub_log.read_text(), "", "the gate would have read the stream gh needs")
        self.assertRegex(result.stderr.decode(), r"(?m)^LEAK CHECK DID NOT FINISH: cannot make the private file that holds /dev/stdin for the leak check\. This gh call went out unchecked\.$")
        self.assertEqual(len(self.misses()), 1)

    def test_shim_refuses_stdin_over_64_mib(self):
        result, runs, left = self.run_stdin(data=b"a" * (64 * 1024 * 1024 + 1))
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"over 64 MiB", result.stderr)
        self.assertEqual(self.gh_log.read_text(), "")
        self.assertEqual(len(runs), 1, "the check was run on stdin it cannot read whole")
        self.assertEqual(left, [])

    def test_without_a_check_a_descriptor_goes_to_gh_unbuffered(self):
        # With no check installed the shim buffers no descriptor, so text over the check's 64 MiB limit, named as
        # /dev/stdin, still reaches gh.
        self.pin_no_check()
        data = b"a" * (64 * 1024 * 1024 + 1)
        (self.tmp / "t").mkdir(exist_ok=True)
        env = {**self.env, "GH_STDIN": str(self.tmp / "gh-stdin"), "TMPDIR": str(self.tmp / "t")}
        result = subprocess.run([str(GH), "api", "--method", "POST", "repos/o/r/releases/1/assets",
                                 "--input", "/dev/stdin"], env=env, input=data, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.tmp / "gh-stdin").stat().st_size, len(data))
        self.assertEqual(self.stub_log.read_text(), "")
        self.assertEqual(sorted((self.tmp / "t").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
