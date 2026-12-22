#!/usr/bin/env python3
"""shims/theorem-session sends a session that Sami's box launches to a microVM pod on theorem-us-central1.

theorem-session's own default target is dispatch, and no setting of it turns on --microvm, so a box launch that named
no --cluster landed on dispatch (dispatch://INFRA-9191, task 7). The shim adds `--cluster theorem-us-central1 --region
us-central1` and `--microvm` to `launch --type session` outside a pod when the call and the environment name no
target, and passes every other call through unchanged: a job, a schedule, a call that names a target, a call in a pod.

Technique: the real shim, through BoundedTestCase.launch, with a stand-in theorem-session after the shims directory on
PATH that prints the arguments it got, one per line.
"""

from __future__ import annotations

from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
STAND_IN = '#!/bin/bash\nprintf "%s\\n" "$@"\n'
CENTRAL = ["--cluster", "theorem-us-central1", "--region", "us-central1"]


class TheoremSessionShim(BoundedTestCase):
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        real = self.root / "real"
        real.mkdir()
        _ = write_executable(real / "theorem-session", STAND_IN)
        self.env = {"HOME": str(self.home), "PATH": f"{SHIMS}:{real}:/usr/bin:/bin", "TMPDIR": str(self.tmpdir)}

    def argv(self, *args: str, **env: str) -> tuple[list[str], str]:
        result = self.launch(["theorem-session", *args], cwd=self.root, env={**self.env, **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines(), result.stderr

    def test_a_box_session_launch_goes_to_a_microvm_on_central(self) -> None:
        args = ["launch", "--type", "session", "--role", "r", "--", "omp", "--cluster", "x"]
        got, said = self.argv(*args)
        self.assertEqual(got, ["launch", *CENTRAL, "--microvm", *args[1:]])
        self.assertIn("launching on theorem-us-central1", said)

    def test_the_equals_form_of_type_is_read(self) -> None:
        got, _ = self.argv("launch", "--type=session", "--", "omp")
        self.assertEqual(got, ["launch", *CENTRAL, "--microvm", "--type=session", "--", "omp"])

    def test_a_given_microvm_is_not_added_twice(self) -> None:
        got, _ = self.argv("launch", "--microvm", "--type", "session", "--", "omp")
        self.assertEqual(got, ["launch", *CENTRAL, "--microvm", "--type", "session", "--", "omp"])

    def test_every_other_call_passes_through_unchanged(self) -> None:
        cases = {
            "a job": (["launch", "--type", "job", "--", "make"], {}),
            "a schedule": (["launch", "--type", "schedule", "--schedule", "* * * * *", "--", "x"], {}),
            "a named cluster": (["launch", "--type", "session", "--cluster", "dispatch", "--", "omp"], {}),
            "a named region": (["launch", "--type", "session", "--region=us-west1", "--", "omp"], {}),
            "a named project": (["launch", "--type", "session", "--project", "p", "--", "omp"], {}),
            "a test fan": (["launch", "--type", "session", "--test-fan", "pods", "--shutdown-in", "1h"], {}),
            "help": (["launch", "--type", "session", "--help"], {}),
            "another command": (["list", "--all"], {}),
            "a pod": (["launch", "--type", "session", "--", "omp"], {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}),
            "a cluster in the environment": (["launch", "--type", "session", "--", "omp"],
                                             {"THEOREM_SESSION_CLUSTER": "dispatch"}),
            "a region in the environment": (["launch", "--type", "session", "--", "omp"],
                                            {"THEOREM_SESSION_REGION": "us-west1"}),
        }
        for name, (args, env) in cases.items():
            with self.subTest(name):
                got, said = self.argv(*args, **env)
                self.assertEqual(got, args)
                self.assertEqual(said, "")

    def test_a_wrapper_past_the_shim_is_exit_127_not_a_loop(self) -> None:
        wrapped = self.root / "wrapped"
        wrapped.mkdir()
        (wrapped / "theorem-session").symlink_to(SHIMS / "theorem-session")
        result = self.launch(["theorem-session", "list"], cwd=self.root,
                             env={**self.env, "PATH": f"{SHIMS}:{wrapped}:/usr/bin:/bin"})
        self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
        self.assertIn("no theorem-session on PATH", result.stderr)
