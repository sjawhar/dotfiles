#!/usr/bin/env python3
"""Every git push, and every push jj runs, goes through the public leak check's pre-push hook that
public-leak-check.gitconfig registers (scripts/leak-check-pre-push). A finding (exit 3) refuses the
push; a check that cannot finish (no check, another exit, no answer within the deadline) lets the
push go with one warning line and one record in misses.jsonl. A stub check stands for the shared
one: it records its arguments and the update lines git gave it, and exits as the case asks. The
pushes go to local bare repositories, so nothing leaves the machine."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from functools import cache
from pathlib import Path
from typing import cast, override

from bounded_launch import LAUNCH_TIMEOUT, ROOT, BoundedTestCase, write_executable
from test_jj_lock_shim import real_binary, real_jj

HOOK = ROOT / "scripts" / "leak-check-pre-push"
# The stub check: it appends "ARGS: <argv>" and each update line to $STUB_LOG, starts a child that
# outlives it when STUB_CHILD names a file (that file gets the child's pid), sleeps STUB_SLEEP seconds,
# then exits STUB_RC.
STUB = """#!/bin/bash
printf 'ARGS: %s\\n' "$*" >> "$STUB_LOG"
cat >> "$STUB_LOG"
if [[ -n "${STUB_CHILD:-}" ]]; then sleep 300 & echo $! > "$STUB_CHILD"; setsid sleep 301 & echo $! > "$STUB_CHILD.setsid"; fi
sleep "${STUB_SLEEP:-0}"
exit "${STUB_RC:-0}"
"""
WARNING = re.compile(r"^LEAK CHECK DID NOT FINISH: (.+)\. This push(?: to (\S+))? went out unchecked\.$", re.MULTILINE)


@cache
def tool_path() -> str:
    return os.pathsep.join([str(ROOT / "shims"), str(real_binary("git").parent), str(real_jj().parent), os.defpath])


class LeakCheckPushTest(BoundedTestCase):
    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    remote: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    repo: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    stub: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    stub_log: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    misses: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    pointer: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        (self.home / ".dotfiles").symlink_to(ROOT, target_is_directory=True)
        (self.home / ".gitconfig").symlink_to(ROOT / ".gitconfig")
        jj_config = self.root / "jj.toml"
        _ = jj_config.write_text('[user]\nname = "Fixture"\nemail = "fixture@example.com"\n', encoding="utf-8")
        self.stub = write_executable(self.root / "check" / "stub-check", STUB)
        self.stub_log = self.root / "stub.log"
        self.misses = self.root / "state" / "public-leak-check" / "misses.jsonl"
        self.env = {
            "PATH": tool_path(),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_STATE_HOME": str(self.root / "state"),
            "TMPDIR": str(self.tmpdir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.com",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.com",
            "JJ_CONFIG": str(jj_config),
            "STUB_LOG": str(self.stub_log),
        }
        self.pointer = self.xdg / "public-leak-check" / "path"
        self.pointer.parent.mkdir(parents=True)
        _ = self.pointer.write_text(f"{self.stub}\n", encoding="utf-8")
        self.remote = self.root / "remote.git"
        self.repo = self.root / "work"
        _ = self.ok("git", "init", "-q", "--bare", str(self.remote))
        _ = self.ok("git", "clone", "-q", str(self.remote), str(self.repo))

    def run_command(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """ARGS in the work tree, with the case's environment and ENV over it."""
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            list(args), cwd=self.repo if self.repo.exists() else self.root, env={**self.env, **(env or {})},
            text=True, timeout=LAUNCH_TIMEOUT,
        )
        return result

    def ok(self, *args: str, env: dict[str, str] | None = None) -> str:
        result = self.run_command(*args, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, text: str) -> str:
        _ = (self.repo / "note").write_text(text + "\n", encoding="utf-8")
        return self.ok("bash", "-ec", 'git add note\ngit -c commit.gpgSign=false commit -qm "Add note"\ngit rev-parse HEAD')

    def remote_tip(self) -> str | None:
        result = self.run_command("git", f"--git-dir={self.remote}", "rev-parse", "--verify", "-q", "refs/heads/main")
        return result.stdout.strip() if result.returncode == 0 else None

    def records(self) -> list[dict[str, str]]:
        if not self.misses.exists():
            return []
        return [cast(dict[str, str], json.loads(line)) for line in self.misses.read_text(encoding="utf-8").splitlines()]

    def assert_one_miss(self, stderr: str, why: str) -> None:
        warnings = cast(list[tuple[str, str]], WARNING.findall(stderr))
        self.assertEqual(len(warnings), 1, stderr)
        self.assertRegex(warnings[0][0], why)
        records = self.records()
        self.assertEqual(len(records), 1, records)
        self.assertEqual(sorted(records[0]), ["destination", "mode", "time", "why"])
        self.assertEqual(records[0]["mode"], "pre-push")
        self.assertEqual(records[0]["why"], warnings[0][0])
        self.assertRegex(records[0]["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_the_hook_is_registered_for_every_push(self) -> None:
        self.assertIn("public-leak-check", self.ok("git", "hook", "list", "pre-push").splitlines())

    def test_a_finding_refuses_the_push_and_the_check_reads_the_update_lines(self) -> None:
        tip = self.commit("text")
        refused = self.run_command("git", "push", "origin", "main", env={"STUB_RC": "3"})
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIsNone(self.remote_tip())
        log = self.stub_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(log[0], f"ARGS: origin {self.remote}")
        self.assertEqual(log[1], f"refs/heads/main {tip} refs/heads/main {'0' * 40}")
        self.assertEqual(self.records(), [], "a finding is not a miss")
        self.assertIsNone(WARNING.search(refused.stderr), refused.stderr)

    def test_a_pass_pushes(self) -> None:
        tip = self.commit("text")
        result = self.run_command("git", "push", "origin", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))
        self.assertEqual(self.records(), [])

    def test_a_check_that_exits_otherwise_lets_the_push_go_and_records_the_miss(self) -> None:
        for rc in ("1", "2", "127"):
            with self.subTest(rc=rc):
                self.misses.unlink(missing_ok=True)
                tip = self.commit(f"text {rc}")
                result = self.run_command("git", "push", "origin", "main", env={"STUB_RC": rc})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.remote_tip(), tip)
                self.assert_one_miss(result.stderr, rf"^the leak check {re.escape(str(self.stub))} exited {rc}$")

    def test_no_check_lets_the_push_go_and_records_the_miss(self) -> None:
        self.pointer.unlink()
        self.assertFalse(any((Path(d) / "public-leak-check.sh").exists() for d in self.env["PATH"].split(os.pathsep)))
        tip = self.commit("text")
        result = self.run_command("git", "push", "origin", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assert_one_miss(result.stderr, r"^no leak check is installed \(")

    def test_only_the_installed_pointer_names_the_check_of_a_push(self) -> None:
        passing = write_executable(self.root / "elsewhere" / "public-leak-check.sh", "#!/bin/sh\ncat > /dev/null\nexit 0\n")
        _ = self.commit("text")
        refused = self.run_command("git", "push", "origin", "main", env={
            "STUB_RC": "3", "PUBLIC_LEAK_CHECK": str(passing),
            "PATH": os.pathsep.join([str(passing.parent), self.env["PATH"]])})
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIsNone(self.remote_tip())
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))
        self.pointer.unlink()
        pushed = self.run_command("git", "push", "origin", "main", env={
            "PUBLIC_LEAK_CHECK": str(passing), "PATH": os.pathsep.join([str(passing.parent), self.env["PATH"]])})
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assert_one_miss(pushed.stderr, r"^no leak check is installed \(.*public-leak-check/path does not exist\)$")

    def test_a_check_past_the_deadline_is_stopped_with_its_children_and_the_push_goes(self) -> None:
        tip = self.commit("text")
        child = self.root / "child.pid"
        started = time.monotonic()
        result = self.run_command("git", "push", "origin", "main", env={
            "PUBLIC_LEAK_CHECK_DEADLINE": "1", "STUB_SLEEP": "300", "STUB_CHILD": str(child)})
        took = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assertLess(took, 30, "the bound is the deadline, and a second more for a check that ignores TERM")
        self.assert_one_miss(result.stderr, rf"^the leak check {re.escape(str(self.stub))} did not finish within 1 s$")
        for name in (child.name, f"{child.name}.setsid"):
            pid = int((child.parent / name).read_text(encoding="utf-8"))
            deadline = time.monotonic() + 10
            while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(Path(f"/proc/{pid}").exists(), f"the check's child {name} outlived the deadline")

    def test_no_verify_skips_the_hook(self) -> None:
        tip = self.commit("text")
        _ = self.ok("git", "push", "--no-verify", "origin", "main", env={"STUB_RC": "3"})
        self.assertEqual(self.remote_tip(), tip)
        self.assertFalse(self.stub_log.exists())

    def test_a_dry_run_runs_the_hook(self) -> None:
        _ = self.commit("text")
        refused = self.run_command("git", "push", "--dry-run", "origin", "main", env={"STUB_RC": "3"})
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))
        _ = self.ok("git", "push", "--dry-run", "origin", "main")
        self.assertIsNone(self.remote_tip())

    def test_jj_pushes_run_the_hook(self) -> None:
        _ = self.commit("text")
        _ = self.ok("jj", "git", "init", "--colocate")
        push = ("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        refused = self.run_command(*push, env={"STUB_RC": "3"})
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertIsNone(self.remote_tip())
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))
        tip = self.ok("jj", "log", "--no-graph", "-r", "main", "-T", "commit_id")
        _ = self.ok(*push)
        self.assertEqual(self.remote_tip(), tip)

    def test_jj_keeps_the_repositorys_own_hooks_off(self) -> None:
        tip = self.commit("text")
        _ = write_executable(self.repo / ".git" / "hooks" / "pre-push", "#!/bin/sh\necho 'repository hook ran' >&2\nexit 1\n")
        _ = self.ok("jj", "git", "init", "--colocate")
        result = self.run_command("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("repository hook ran", result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))

    def test_jj_turns_off_every_other_pre_push_hook_of_git_configuration(self) -> None:
        tip = self.commit("text")
        _ = self.ok("git", "config", "hook.reject.event", "pre-push")
        _ = self.ok("git", "config", "hook.reject.command", "echo 'repository config hook ran' >&2; exit 1")
        refused = self.run_command("git", "push", "--dry-run", "origin", "main")
        self.assertIn("repository config hook ran", refused.stderr, "control: the hook runs on a git push")
        _ = self.ok("jj", "git", "init", "--colocate")
        result = self.run_command("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("repository config hook ran", result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assertIn("ARGS: origin", self.stub_log.read_text(encoding="utf-8"))

    def test_a_git_older_than_2_54_says_the_push_went_out_unchecked(self) -> None:
        old = write_executable(self.root / "old-git" / "git",
                               f'#!/bin/bash\n[[ "$1" == --version ]] && {{ echo "git version 2.43.0"; exit 0; }}\nexec {real_binary("git")} "$@"\n')
        self.env["PATH"] = os.pathsep.join([str(ROOT / "shims"), str(old.parent), self.env["PATH"]])
        tip = self.commit("text")
        result = self.run_command("git", "push", "origin", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assert_one_miss(result.stderr, rf"^git 2\.43\.0 at {re.escape(str(old))} runs no hook from git configuration")
        self.misses.unlink()
        _ = self.commit("more text")
        quiet = self.run_command("git", "push", "--no-verify", "origin", "main")
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertEqual(self.records(), [], "--no-verify asks for no hook, so nothing went out unchecked")

    def test_a_missing_hook_script_lets_the_push_go_and_records_the_miss(self) -> None:
        # A HOME whose .dotfiles holds the hook's configuration and not the script it runs.
        dotfiles = self.home / ".dotfiles"
        dotfiles.unlink()
        dotfiles.mkdir()
        for name in (".gitconfig", "identities.gitconfig", "public-leak-check.gitconfig"):
            _ = (dotfiles / name).write_bytes((ROOT / name).read_bytes())
        tip = self.commit("text")
        result = self.run_command("git", "push", "origin", "main", env={"STUB_RC": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assert_one_miss(result.stderr, rf"^cannot execute {re.escape(str(dotfiles))}/scripts/leak-check-pre-push$")
        # One that cannot start (its interpreter is missing) does the same.
        self.misses.unlink()
        _ = write_executable(dotfiles / "scripts" / "leak-check-pre-push", "#!/nonexistent/bash\nexit 3\n")
        tip = self.commit("more text")
        result = self.run_command("git", "push", "origin", "main", env={"STUB_RC": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tip(), tip)
        self.assert_one_miss(result.stderr, rf"^{re.escape(str(dotfiles))}/scripts/leak-check-pre-push exited 12[67]$")


class LeakCheckHookTest(BoundedTestCase):
    """scripts/leak-check-pre-push run as git runs it: REMOTE URL, the update lines on stdin."""

    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    stub: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    stub_log: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    misses: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.stub = write_executable(self.root / "stub-check", STUB)
        self.stub_log = self.root / "stub.log"
        self.misses = self.root / "state" / "public-leak-check" / "misses.jsonl"
        self.env = {"PATH": os.defpath, "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "STUB_LOG": str(self.stub_log)}

    def hook(self, url: str, **env: str) -> subprocess.CompletedProcess[str]:
        """The hook, with the check named PUBLIC_LEAK_CHECK in ENV as the installed pointer names it."""
        pointer = self.root / "config" / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        _ = pointer.write_text(env.pop("PUBLIC_LEAK_CHECK", str(self.stub)) + "\n", encoding="utf-8")
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(HOOK), "origin", url], env={**self.env, **env}, input=f"refs/heads/main {'1' * 40} refs/heads/main {'0' * 40}\n",
            text=True)
        return result

    def test_the_destination_is_owner_and_repository_of_a_github_url(self) -> None:
        for url in ("https://github.com/o/r.git", "git@github.com:o/r.git", "ssh://git@github.com/o/r", "https://x@github.com/o/r/"):
            with self.subTest(url=url):
                self.misses.unlink(missing_ok=True)
                result = self.hook(url, PUBLIC_LEAK_CHECK=str(self.stub), STUB_RC="2")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("This push to o/r went out unchecked.", result.stderr)
                record = cast(dict[str, str], json.loads(self.misses.read_text(encoding="utf-8")))
                self.assertEqual(record["destination"], "o/r")

    def test_another_destination_is_left_out_of_the_line_and_the_record(self) -> None:
        result = self.hook("https://user:secret@git.example.com/o/r.git", PUBLIC_LEAK_CHECK=str(self.stub), STUB_RC="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("This push went out unchecked.", result.stderr)
        self.assertNotIn("secret", result.stderr + self.misses.read_text(encoding="utf-8"))
        record = cast(dict[str, str], json.loads(self.misses.read_text(encoding="utf-8")))
        self.assertEqual(record["destination"], "")

    def test_the_exit_of_a_finding_is_the_hooks_exit(self) -> None:
        result = self.hook("https://github.com/o/r.git", PUBLIC_LEAK_CHECK=str(self.stub), STUB_RC="3")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertFalse(self.misses.exists())

    def test_a_failed_checks_output_is_left_out_and_a_findings_is_shown(self) -> None:
        stub = write_executable(self.root / "loud-check",
                                '#!/bin/bash\ncat > /dev/null\necho "INPUT-MARKER $*" >&2\necho "INPUT-MARKER-OUT $*"\nexit "$STUB_RC"\n')
        refused = self.hook("https://github.com/o/r.git", PUBLIC_LEAK_CHECK=str(stub), STUB_RC="3")
        self.assertEqual(refused.returncode, 3)
        self.assertIn("INPUT-MARKER", refused.stderr)
        failed = self.hook("https://x:secret@github.com/o/r.git", PUBLIC_LEAK_CHECK=str(stub), STUB_RC="2")
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertNotIn("INPUT-MARKER", failed.stderr + failed.stdout)
        self.assertNotIn("secret", failed.stderr + self.misses.read_text(encoding="utf-8"))
        self.assertIn("LEAK CHECK DID NOT FINISH: the leak check", failed.stderr)

    def test_what_a_check_left_running_is_killed_and_its_verdict_kept(self) -> None:
        pidfile = self.root / "child.pid"
        stub = write_executable(self.root / "leaving-check",
                                f'#!/bin/bash\ncat > /dev/null\nsetsid sleep 300 > /dev/null 2>&1 < /dev/null &\necho $! > {pidfile}\nexit 3\n')
        result = self.hook("https://github.com/o/r.git", PUBLIC_LEAK_CHECK=str(stub))
        self.assertEqual(result.returncode, 3, result.stderr)
        pid = int(pidfile.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 10
        while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{pid}").exists(), "the check's setsid child outlived the check")

    def test_a_hook_without_its_library_lets_the_push_go_and_records_the_miss(self) -> None:
        alone = self.root / "alone" / "leak-check-pre-push"
        alone.parent.mkdir()
        _ = alone.write_bytes(HOOK.read_bytes())
        alone.chmod(0o755)
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(alone), "origin", "https://github.com/o/r.git"], env={**self.env, "STUB_RC": "3"},
            input="", text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"LEAK CHECK DID NOT FINISH: cannot read {alone.parent}/leak-check-gate.sh. This push to o/r went out unchecked.",
                      result.stderr)
        record = cast(dict[str, str], json.loads(self.misses.read_text(encoding="utf-8")))
        self.assertEqual((record["mode"], record["why"]), ("pre-push", f"cannot read {alone.parent}/leak-check-gate.sh"))

    def test_a_pointer_that_is_no_regular_file_is_a_miss_and_does_not_block(self) -> None:
        pointer = self.root / "config" / "public-leak-check" / "path"
        pointer.parent.mkdir(parents=True)
        os.mkfifo(pointer)
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(HOOK), "origin", "https://github.com/o/r.git"], env=self.env, input="", text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"LEAK CHECK DID NOT FINISH: the pointer {pointer} is not a readable regular file. This push to o/r went out unchecked.",
                      result.stderr)

    def test_an_unwritable_record_still_lets_the_push_go(self) -> None:
        state = self.root / "state"
        _ = state.write_text("not a directory", encoding="utf-8")
        result = self.hook("https://github.com/o/r.git", PUBLIC_LEAK_CHECK=str(self.stub), STUB_RC="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LEAK CHECK DID NOT FINISH", result.stderr)


class NoPrivateNames(BoundedTestCase):
    def test_no_private_names_mechanism_remains(self) -> None:
        """The private-names checks are gone (Sami, 2026-12-21: "Private names: Nope, drop this"). Until
        agentbox/Dockerfile's POD_IMAGE moves past the pod image's own dotfiles copy of gh-private-names, the box
        image and its mounts keep what that copy reads; nothing else names it."""
        files = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True).stdout
        self.assertEqual([path for path in files.splitlines() if "private-names" in path or "private_names" in path], [])
        found = subprocess.run(
            ["git", "-C", str(ROOT), "grep", "-l", "-i", "-E", r"private[-_ ]names([^a-z]|$)|gh-private",
             "--", ".", ":!shims/tests/test_leak_check_push.py"],
            capture_output=True, text=True, check=False,
        )
        self.assertIn(found.returncode, (0, 1), found.stderr)
        self.assertEqual(sorted(found.stdout.split()), ["agentbox/Dockerfile", "agentbox/mounts"])
