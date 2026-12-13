#!/usr/bin/env python3
"""voxtype/voxtype-restart-when-idle: restart the voxtype daemon after vocabulary.json changes, only
once no dictation or meeting is under way, never on a file the daemon could not parse, and never
start a daemon that is stopped.

Technique: `systemctl`, `voxtype` and `sleep` are stubs first on PATH, and jq is the system's. Both
stubs log each call to one file. The systemctl stub answers `is-active` from $STUB_ACTIVE, and says
inactive once $STUB_STOP_FILE exists. The voxtype stub answers `status --format json --extended`
with the next line of $STUB_STATES, `<dictation state> <meeting state>`, then repeats the last line;
the state `unreadable` makes it fail with no output, as during a restart.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_arm_user_timer import write_stub

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "voxtype" / "voxtype-restart-when-idle"
RESTART = "systemctl --user try-restart voxtype.service"
STATUS = "voxtype status --format json --extended"

SYSTEMCTL_STUB = r"""
echo "systemctl $*" >>"$STUB_LOG"
case "$*" in
    "--user is-active "*)
        [[ "${STUB_ACTIVE:-active}" == active && ! -f "${STUB_STOP_FILE:-/nonexistent}" ]] ;;
esac
"""

VOXTYPE_STUB = r"""
echo "voxtype $*" >>"$STUB_LOG"
[[ "$*" == "status --format json --extended" ]] || exit 99
mapfile -t states <"$STUB_STATES"
asked=$(grep -c '^voxtype status' "$STUB_LOG")
(( asked <= ${#states[@]} )) || asked=${#states[@]}
read -r dictation meeting <<<"${states[asked - 1]}"
[[ "$dictation" != unreadable ]] || exit 1
active=true
[[ "$meeting" != idle ]] || active=false
printf '{"text": "x", "alt": "%s", "class": "%s", "meeting_active": %s, "meeting_status": "%s"}\n' \
    "$dictation" "$dictation" "$active" "$meeting"
"""


class RestartWhenIdle(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.stub_dir = root / "bin"
        self.stub_dir.mkdir()
        write_stub(self.stub_dir, "systemctl", SYSTEMCTL_STUB)
        write_stub(self.stub_dir, "voxtype", VOXTYPE_STUB)
        write_stub(self.stub_dir, "sleep", "exit 0")
        self.log = root / "calls.log"
        self.states = root / "states"
        self.vocabulary = root / "vocabulary.json"
        self.vocabulary.write_text('["agent-c", "Voxtype"]\n', encoding="utf-8")
        self.env = {
            "PATH": f"{self.stub_dir}:/usr/bin:/bin",
            "HOME": str(root),
            "STUB_LOG": str(self.log),
            "STUB_STATES": str(self.states),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_script(self, *states: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.states.write_text("\n".join(states or ("idle idle",)) + "\n", encoding="utf-8")
        return subprocess.run([str(SCRIPT), str(self.vocabulary)], capture_output=True, text=True,
                              env={**self.env, **extra}, check=False, timeout=30)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def status_calls(self) -> int:
        return sum(call == STATUS for call in self.calls())

    def test_waits_for_dictations_meetings_and_unreadable_state_before_restarting(self) -> None:
        # A restart during a dictation or a meeting loses it. During a meeting the dictation state
        # reads idle, so the meeting state must be asked too.
        result = self.run_script("recording idle", "idle recording", "unreadable", "transcribing idle",
                                 "idle idle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.status_calls(), 5)
        self.assertEqual(self.calls()[-1], RESTART)
        self.assertEqual(self.calls().count(RESTART), 1)

    def test_a_stopped_meeting_counts_as_idle(self) -> None:
        result = self.run_script("idle stopped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls().count(RESTART), 1)

    def test_a_file_that_is_not_one_json_array_of_strings_restarts_nothing(self) -> None:
        # The daemon would start with no vocabulary at all. jq alone accepts a stream of documents.
        for content in ('["agent-c",', '{"terms": ["agent-c"]}', '["agent-c", 1]',
                        '["agent-c"]\n["Voxtype"]\n', "", "null"):
            with self.subTest(content=content):
                self.log.unlink(missing_ok=True)
                self.vocabulary.write_text(content, encoding="utf-8")
                result = self.run_script("idle idle")
                self.assertEqual(result.returncode, 1)
                self.assertIn("not a JSON array of strings", result.stderr)
                self.assertNotIn(RESTART, self.calls())

    def test_an_empty_vocabulary_is_valid(self) -> None:
        self.vocabulary.write_text("[]\n", encoding="utf-8")
        result = self.run_script("idle idle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(RESTART, self.calls())

    def test_a_file_broken_during_the_wait_restarts_nothing(self) -> None:
        write_stub(self.stub_dir, "sleep", 'printf \'["unfinished",\' >"$STUB_VOCABULARY"')
        result = self.run_script("recording idle", "idle idle", STUB_VOCABULARY=str(self.vocabulary))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not a JSON array of strings", result.stderr)
        self.assertNotIn(RESTART, self.calls())

    def test_a_daemon_stopped_during_the_wait_is_not_started(self) -> None:
        stopped = Path(self.temp_dir.name) / "stopped"
        write_stub(self.stub_dir, "sleep", ': >"$STUB_STOP_FILE"')
        result = self.run_script("recording idle", "idle idle", STUB_STOP_FILE=str(stopped))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(RESTART, self.calls())
        self.assertEqual(self.status_calls(), 1)

    def test_a_stopped_daemon_is_not_started(self) -> None:
        result = self.run_script("idle idle", STUB_ACTIVE="inactive")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["systemctl --user is-active --quiet voxtype.service"])

    def test_finds_the_pinned_jq_when_the_path_has_only_mise_shims(self) -> None:
        # mise shims hang in daemon context, so the script skips them and asks mise where jq is.
        root = Path(self.temp_dir.name)
        binaries = root / "isolated-bin"
        binaries.mkdir()
        for name in ("systemctl", "voxtype", "sleep"):
            shutil.copy2(self.stub_dir / name, binaries / name)
        (binaries / "grep").symlink_to("/usr/bin/grep")
        shims = root / "mise" / "shims"
        shims.mkdir(parents=True)
        write_stub(shims, "jq", 'echo "mise shim was called" >&2; exit 99')
        mise_bin = root / ".dotfiles" / "bin"
        mise_bin.mkdir(parents=True)
        jq = shutil.which("jq", path="/usr/bin:/bin")
        self.assertIsNotNone(jq)
        write_stub(mise_bin, "mise", '[[ "$*" == "which jq" ]]; printf "%s\\n" "$STUB_JQ"')
        result = self.run_script("idle idle", PATH=f"{shims}:{binaries}", STUB_JQ=str(jq))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(RESTART, self.calls())


if __name__ == "__main__":
    unittest.main()
