#!/usr/bin/env python3
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = SHIMS.parent
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
FAKE_GH = r"""#!/bin/bash
printf '%s\n' "$*" >> "$GH_LOG"
if [[ -n "${GH_ANSWER:-}" ]]; then cat -- "$GH_ANSWER"; fi
exit 0
"""
STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_LOG"
exit 0
"""
REFUSE = r"""#!/bin/bash
printf 'synthetic check: refusing %s\n' "$*" >&2
exit 1
"""
ANSWER = (
    b'{"body":"The review quotes a LEAK CHECK refusal."}\n'
    b"LEAK CHECK\n"
    b"\x00\xff\n"
    b"last line without a newline"
)
EVENT_HINT = (
    b"hint: if you need to wait for this pull request to be reviewed, merged, or closed before continuing, "
    b"use this instead of polling:\n"
    b"    gh event listen --resource https://github.com/o/r/pull/9 "
    b"--event com.github.pull_request.review.submitted.v1,com.github.pull_request.state.changed.v1\n"
    b"  - It prints the first event as a JSON line on stdout and exits; run it again to wait for the next one.\n"
    b"  - Add `--timeout` to stop waiting after a while, for example `--timeout 30m`; it then exits with status 8.\n"
    b"  - Events carry no details; read the pull request to see what changed.\n"
    b"  - It misses changes made before it starts, so read the pull request once it is running.\n"
    b"  - See `gh event listen --help` for other event types.\n"
)
CHECKS_HINT = (
    EVENT_HINT.replace(
        b"wait for this pull request to be reviewed, merged, or closed",
        b"wait for the checks of this pull request to finish",
    ).replace(
        b"com.github.pull_request.review.submitted.v1,com.github.pull_request.state.changed.v1",
        b"com.github.pull_request.check_suite.status.changed.v1",
    ).replace(
        b"Events carry no details; read the pull request to see what changed.",
        b"Each check suite, such as a workflow run, sends its own event with its conclusion when it completes; "
        b"after each event, read the checks with `gh pr checks https://github.com/o/r/pull/9`, "
        b"and if any are still pending, run the listener again.",
    ).replace(
        b"so read the pull request once", b"so read the checks once",
    )
)
PREVIEW_NOTE = b"  - Event subscriptions are in preview and may not be enabled for your account.\n"


class GhShimStdout(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.stub: Path
        self.gh_log: Path
        self.stub_log: Path
        self.sessions: dict[str, dict[str, str]]
        self.person: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        write_executable(self.root / "bin" / "gh", FAKE_GH)
        self.stub = write_executable(self.root / "check", STUB)
        self.gh_log = self.root / "gh.log"
        self.stub_log = self.root / "stub.log"
        answer = self.root / "answer"
        answer.write_bytes(ANSWER)
        base = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "TMPDIR": str(self.tmpdir),
            "LANG": "C.UTF-8",
            "DOTFILES_DIR": str(DOTFILES),
            "KNIVES_GH_BYPASS": "1",
            "GH_LOG": str(self.gh_log),
            "STUB_LOG": str(self.stub_log),
            "GH_ANSWER": str(answer),
            # The gate is off by default (scripts/leak-check.sh, dispatch://INFRA-3905). These
            # cases read what the shim prints with the check running, so each names it on AND
            # names a checker for it to run: on with no checker is a third state, and the shim
            # says one line about it, which these cases are not about. Its cases are in
            # test_leak_check_off.py.
            "DOTFILES_LEAK_CHECK": "on",
            "PUBLIC_LEAK_CHECK": str(self.stub),
        }
        self.sessions = {
            "marker": {**base, "OMP_SESSION_ID": SESSION},
            "ssh": {**base, "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"},
        }
        self.person = base

    def test_agent_event_hint_points_to_envoy_without_touching_other_output(self) -> None:
        write_executable(self.root / "bin" / "knives", '#!/bin/bash\nshift 2\nexec "$KNIVES_REAL_GH" "$@"\n')
        cases = (
            (["pr", "view", "9", "-R", "o/r", "--json", "statusCheckRollup"], EVENT_HINT + PREVIEW_NOTE),
            (["-R", "o/r", "pr", "create"], EVENT_HINT),
            (["api", "repos/o/r/pulls/9"], EVENT_HINT),
            (["run", "--repo=o/r", "view", "10"], CHECKS_HINT + PREVIEW_NOTE),
            (["run", "view", "10", "-R", "o/r"], CHECKS_HINT),
        )
        for argv, notice in cases:
            with self.subTest(argv=argv):
                before = b"gh: keep this warning\n"
                after = b"  - It prints the first event from the cached file.\nother\x00diagnostic\nhint: keep this hint\npartial"
                # Exercise both the direct launcher and the Knives exec hand-off.
                env = {**self.sessions["marker"], "KNIVES_GH_BYPASS": "1" if argv[0] == "run" else ""}
                self.gh_hint_fixture(before + notice + after)
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env=env, text=False, timeout=60)
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertEqual(result.stdout, ANSWER)
                self.assertNotIn(b"gh event listen", result.stderr)
                self.assertTrue(result.stderr.startswith(before), result.stderr)
                self.assertTrue(result.stderr.endswith(after), result.stderr)
                replacement = result.stderr.removeprefix(before).removesuffix(after).splitlines()
                self.assertEqual(len(replacement), 1, result.stderr)
                self.assertIn(b"notifications.github.<owner>.<repo>.pr.<n>.>", replacement[0])
                self.assertIn(b".pr.<n>.checks", replacement[0])
                # Envoy writes a dot in a workflow file name as "_"; the dotted spelling never delivers.
                self.assertIn(b"workflow.ci_yaml.completed", replacement[0])
                self.assertIn(b"skill://envoy", replacement[0])

    def test_person_keeps_gh_event_hint_unchanged(self) -> None:
        self.gh_hint_fixture(EVENT_HINT)
        result: subprocess.CompletedProcess[bytes] = self.launch(
            [str(GH), "pr", "view", "9", "-R", "o/r", "--json", "statusCheckRollup"],
            cwd=self.root, env=self.person, text=False, timeout=60)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, ANSWER)
        self.assertEqual(result.stderr, EVENT_HINT)

    def test_agent_keeps_an_incomplete_event_hint_diagnostic(self) -> None:
        diagnostic = b"\n".join(EVENT_HINT.splitlines()[:3]) + b"\nactual error\n"
        self.gh_hint_fixture(diagnostic)
        result: subprocess.CompletedProcess[bytes] = self.launch(
            [str(GH), "pr", "view", "9", "-R", "o/r"], cwd=self.root,
            env=self.sessions["marker"], text=False, timeout=60)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stderr, diagnostic)

    def test_agent_with_no_checker_installed_keeps_the_notice_and_the_diagnostic(self) -> None:
        # The cases above name a checker, so none of them reads the third state: the check on with
        # none installed, where the shim says one line of its own. That line must still appear, and
        # must not disturb gh's own output. Without this case the fixture change above would have
        # moved the coverage out of the suite (sol-6-2 review of #920 at b50bd015).
        diagnostic = b"\n".join(EVENT_HINT.splitlines()[:3]) + b"\nactual error\n"
        self.gh_hint_fixture(diagnostic)
        notice = b"leak check on, but none is installed here (INFRA-3905)\n"
        result: subprocess.CompletedProcess[bytes] = self.launch(
            [str(GH), "pr", "view", "9", "-R", "o/r"], cwd=self.root,
            env={**self.sessions["marker"], "PUBLIC_LEAK_CHECK": ""}, text=False, timeout=60)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, ANSWER)
        self.assertEqual(result.stderr, notice + diagnostic)
        self.assertFalse(self.stub_log.exists(), "a checker ran although none was named")

    def test_agent_run_watch_is_refused_before_gh_runs(self) -> None:
        # gh 2.106's `run watch` reads the run and its jobs every 3 seconds, and --interval only spaces the reads out:
        # in the hour ending 05:32Z on 24 Dec 2026, 15 agent watches made about 6,100 of the agents' 12,400 calls to
        # the shared GitHub App (INFRA-3663).
        write_executable(self.root / "bin" / "knives", '#!/bin/bash\nshift 2\nexec "$KNIVES_REAL_GH" "$@"\n')
        cases = (
            ["run", "watch", "10", "-R", "o/r"],
            ["-R", "o/r", "run", "watch", "10"],
            ["run", "--repo=o/r", "watch", "10", "--interval", "120"],
            ["run", "watch", "--exit-status", "-i", "60"],
        )
        for session, env in self.sessions.items():
            for bypass in ("1", ""):
                for argv in cases:
                    with self.subTest(session=session, knives_bypass=bypass, argv=argv):
                        self.gh_log.write_text("", encoding="utf-8")
                        self.stub_log.write_text("", encoding="utf-8")
                        result: subprocess.CompletedProcess[bytes] = self.launch(
                            [str(GH), *argv], cwd=self.root,
                            env={**env, "KNIVES_GH_BYPASS": bypass, "PUBLIC_LEAK_CHECK": str(self.stub)},
                            text=False, timeout=60)
                        self.assertEqual(self.gh_log.read_text(), "", "gh ran although the call was refused")
                        self.assertEqual(self.stub_log.read_text(), "", "the leak check ran although the call was refused")
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertEqual(result.stdout, b"")
                        self.assertEqual(result.stderr.count(b"gh shim: REFUSED"), 1, result.stderr)
                        for text in (b"skill://envoy", b"notifications.github.<owner>.<repo>.job.<run_id>.completed",
                                     b"notifications.github.<owner>.<repo>.workflow.<file>.completed",
                                     b"workflow.ci_yaml.completed", b"notifications.github.<owner>.<repo>.pr.<n>.>",
                                     b"gh run view <run_id> --json"):
                            self.assertIn(text, result.stderr)

    def test_person_run_watch_reaches_gh(self) -> None:
        result: subprocess.CompletedProcess[bytes] = self.launch(
            [str(GH), "run", "watch", "10", "-R", "o/r"], cwd=self.root, env=self.person, text=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, ANSWER)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(self.gh_log.read_text(), "run watch 10 -R o/r\n")

    def test_agent_run_view_and_list_reach_gh(self) -> None:
        for argv in (["run", "view", "10", "-R", "o/r", "--json", "status,conclusion,jobs"], ["run", "list", "-R", "o/r"]):
            with self.subTest(argv=argv):
                self.gh_log.write_text("", encoding="utf-8")
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env=self.sessions["marker"], text=False, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ANSWER)
                self.assertEqual(self.gh_log.read_text(), " ".join(argv) + "\n")

    def gh_hint_fixture(self, stderr: bytes) -> None:
        (self.root / "stderr").write_bytes(stderr)
        write_executable(self.root / "bin" / "gh", '#!/bin/bash\ncat "$GH_ANSWER"\ncat "${GH_ANSWER%/*}/stderr" >&2\nexit 7\n')

    def test_a_read_reaches_the_caller_byte_for_byte(self) -> None:
        argv = ["pr", "view", "9", "-R", "o/r", "--json", "body"]
        for session, env in self.sessions.items():
            with self.subTest(session=session):
                self.gh_log.write_text("", encoding="utf-8")
                self.stub_log.write_text("", encoding="utf-8")
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env={**env, "PUBLIC_LEAK_CHECK": str(self.stub)},
                    text=False, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ANSWER)
                self.assertEqual(self.gh_log.read_text(), "pr view 9 -R o/r --json body\n")
                self.assertEqual(self.stub_log.read_text(), "gh-guard pr view 9 -R o/r --json body\n")
                if session == "ssh":
                    self.assertIn(b"gh shim: non-interactive SSH", result.stderr)

    def test_the_shim_and_gate_write_their_own_lines_only_to_stderr(self) -> None:
        refuse = write_executable(self.root / "refuse", REFUSE)
        cases = (
            ("gate", ["pr", "comment", "9", "-R", "o/r", "--body", "x"], {"PUBLIC_LEAK_CHECK": str(refuse)},
             b"synthetic check: refusing gh-guard pr comment"),
            ("shim", ["auth", "token"], {}, b"gh shim: REFUSED"),
        )
        for source, argv, check, diagnostic in cases:
            with self.subTest(source=source):
                self.gh_log.write_text("", encoding="utf-8")
                result: subprocess.CompletedProcess[bytes] = self.launch(
                    [str(GH), *argv], cwd=self.root, env={**self.sessions["marker"], **check}, text=False, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(self.gh_log.read_text(), "", "gh ran although the call was refused")


if __name__ == "__main__":
    unittest.main()
