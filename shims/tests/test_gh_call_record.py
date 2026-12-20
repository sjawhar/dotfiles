#!/usr/bin/env python3
"""shims/gh appends one JSON line for each agent call it hands to a gh (gh_shim_record), to the directory knives'
own call record uses, and changes nothing the caller sees."""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
DOTFILES = Path(os.environ.get("DOTFILES_UNDER_TEST", SHIMS.parent))
GH = SHIMS / "gh"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
FAKE_GH = r"""#!/bin/bash
printf 'gh output\n'
printf 'gh error\n' >&2
exit 7
"""


class GhCallRecord(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        write_executable(self.root / "bin" / "gh", FAKE_GH)
        self.log = self.root / "calls"
        self.base = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "TMPDIR": str(self.tmpdir),
            "LANG": "C.UTF-8",
            "DOTFILES_DIR": str(DOTFILES),
            "KNIVES_GH_BYPASS": "1",
            "PUBLIC_LEAK_CHECK": str(self.root / "no-leak-check"),
            "KNIVES_GH_CALL_LOG_DIR": str(self.log),
        }

    def run_gh(self, argv: list[str], **env: str) -> subprocess.CompletedProcess[bytes]:
        return self.launch([str(GH), *argv], cwd=self.root, env={**self.base, **env}, text=False, timeout=60)

    def records(self, log: Path | None = None) -> list[tuple[Path, dict]]:
        found = []
        for file in sorted((log or self.log).glob("*/*")):
            for line in file.read_text(encoding="utf-8").splitlines():
                found.append((file, json.loads(line)))
        return found

    def test_an_agent_api_call_writes_one_line_without_its_body_or_query_and_keeps_gh_output(self) -> None:
        # Given: an agent's POST through gh api with a body field and a query string.
        argv = ["api", "repos/acme/widgets/issues?state=open", "-f", "body=private body text", "-X", "post"]

        # When: the shim hands it to gh.
        result = self.run_gh(argv, OMP_SESSION_ID=SESSION)

        # Then: gh's own output and exit code, and one line naming the call.
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, b"gh output\n")
        self.assertEqual(result.stderr, b"gh error\n")
        found = self.records()
        self.assertEqual(len(found), 1, found)
        file, record = found[0]
        text = file.read_text(encoding="utf-8")
        self.assertNotIn("private body", text)
        self.assertNotIn("state=open", text)
        self.assertEqual(record["session_id"], SESSION)
        self.assertEqual(record["command"], "api")
        self.assertEqual(record["args"], ["repos/acme/widgets/issues"])
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["path"], "repos/acme/widgets/issues")
        self.assertEqual(record["owner"], "acme")
        self.assertEqual(record["source"], "shim")
        self.assertIsNone(record["exit_code"])
        self.assertEqual(file.name, f"{record['box']}.jsonl")
        self.assertEqual(file.parent.name, record["time"][:10])
        started = datetime.datetime.strptime(record["time"], "%Y-%m-%dT%H:%M:%S.%fZ")
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        self.assertLess(abs((now - started).total_seconds()), 60, record["time"])

    def test_a_call_with_no_agent_marker_writes_nothing(self) -> None:
        result = self.run_gh(["api", "repos/acme/widgets"])
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.records(), [])

    def test_words_pass_a_leading_flag_and_keep_no_free_text_search_terms_or_url_password(self) -> None:
        cases = (
            (["-R", "acme/widgets", "pr", "view", "5"], "pr", ["view", "5"], "acme"),
            (["search", "code", "password=hunter2"], "search", ["code"], None),
            (["agent-task", "create", "Fix the private bug"], "agent-task", ["create"], None),
            # Split over lines, so that no line of this file reads as a URL with a password.
            (["repo", "clone", "https://x-access-token:"
              + "secretvalue"
              + "@github.com/acme/w"], "repo", ["clone", "https://github.com/acme/w"], None),
            (["secret", "set", "ghp_" + "personaltoken"], "secret", ["set"], None),
        )
        for argv, command, words, owner in cases:
            with self.subTest(argv=argv):
                for file in self.log.glob("*/*"):
                    file.unlink()
                result = self.run_gh(argv, OMP_SESSION_ID=SESSION)
                self.assertEqual(result.returncode, 7, result.stderr)
                found = self.records()
                self.assertEqual(len(found), 1, found)
                record = found[0][1]
                self.assertEqual(record["command"], command)
                self.assertEqual(record["args"], words)
                self.assertIsNone(record["method"])
                text = found[0][0].read_text(encoding="utf-8")
                for secret in ("hunter2", "private bug", "secretvalue", "personaltoken"):
                    self.assertNotIn(secret, text)
                if owner:
                    self.assertEqual(record["owner"], owner)

    def test_a_value_flag_ahead_of_the_subcommand_never_becomes_the_command(self) -> None:
        # gh reads `-f password=…` ahead of `api` as a flag and its value.
        result = self.run_gh(["-f", "password=hunter2", "api", "repos/acme/w"], OMP_SESSION_ID=SESSION)
        self.assertEqual(result.returncode, 7, result.stderr)
        (file, record), = self.records()
        self.assertEqual((record["command"], record["path"], record["method"]), ("api", "repos/acme/w", "GET"))
        self.assertNotIn("hunter2", file.read_text(encoding="utf-8"))

    def test_an_agent_box_records_on_its_durable_disk_under_its_box_session(self) -> None:
        durable = self.root / "durable"
        runtime = self.root / "run"
        durable.mkdir()
        runtime.mkdir()
        (runtime / "agentbox-session").write_text(f"version=1\npid=1\nsession={SESSION}\nfile=/x/y.jsonl\n")
        env = {**self.base, "KNIVES_GH_CALL_LOG_DIR": ""}
        result = self.launch([str(GH), "issue", "list", "-R", "acme/widgets"], cwd=self.root,
                             env={**env, "AGENT_SHIM_AGENT": "1", "AGENTBOX_DURABLE": str(durable),
                                  "XDG_RUNTIME_DIR": str(runtime)}, text=False, timeout=60)
        self.assertEqual(result.returncode, 7, result.stderr)
        found = self.records(durable / "knives" / "gh-calls")
        self.assertEqual(len(found), 1, found)
        self.assertEqual(found[0][1]["session_id"], SESSION)
        self.assertEqual(found[0][1]["args"], ["list"])

    def test_a_host_session_with_no_durable_disk_records_in_its_state_home(self) -> None:
        # A host session (no AGENTBOX_DURABLE) whose user has no /mnt/durable/<user> directory.
        state = self.root / "state"
        env = {**self.base, "KNIVES_GH_CALL_LOG_DIR": "", "USER": "no-such-user-gh-call-record",
               "XDG_STATE_HOME": str(state), "OMP_SESSION_ID": SESSION}
        result = self.launch([str(GH), "issue", "list", "-R", "acme/widgets"], cwd=self.root, env=env,
                             text=False, timeout=60)
        self.assertEqual(result.returncode, 7, result.stderr)
        found = self.records(state / "knives" / "gh-calls")
        self.assertEqual(len(found), 1, found)

    def test_a_log_that_cannot_be_written_or_is_a_fifo_changes_nothing(self) -> None:
        # A file where the log directory would be: nothing can be made under it.
        self.log.write_text("not a directory")
        result = self.run_gh(["api", "repos/acme/widgets"], OMP_SESSION_ID=SESSION)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, b"gh output\n", b"gh error\n"))
        self.log.unlink()
        # A FIFO with no reader at the day's file: opening it would block the shim before gh ran.
        probe = self.run_gh(["api", "repos/acme/widgets"], OMP_SESSION_ID=SESSION)
        self.assertEqual(probe.returncode, 7)
        (file, _), = self.records()
        file.unlink()
        os.mkfifo(file)
        result = self.run_gh(["api", "repos/acme/widgets"], OMP_SESSION_ID=SESSION, )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, b"gh output\n", b"gh error\n"))
        self.assertTrue(file.is_fifo())


if __name__ == "__main__":
    unittest.main()
