#!/usr/bin/env python3
"""What the launchers take from the private overlay, with it and without it.

The private overlay at $DOTFILES_DIR/.secrets/dotfiles (scripts/overlay-env.sh) holds env.sh and the
session hooks agent-session.d/*.sh. scripts/agent-session (every host launcher) and shims/claude
(claude, and codex through its link) source each hook in name order with the agent's argv, so what a
hook exports reaches the agent; a hook that fails is named in one line and the launch goes on.
agent-session also forces OMP_CONTEXT to the overlay's OMP_DEFAULT_CONTEXT and SLACK_POST_SECRET_NAME
to the overlay's value: a caller's slack secret (a Legion pod's token) never survives, and without
the overlay's value the variable is unset. Whatever the overlay lacks is said once per launch, in
the overlay's own sentence. scripts/omp-session-dsn asks whether the session database's proxy unit
is enabled only when OMP_SESSION_SQL_PROXY_UNIT (the caller's, else the overlay's) names it.

Technique: the real launchers, a scratch DOTFILES_DIR whose agent-secrets-session execs its argv and
whose overlay each case writes (or leaves out), and a stand-in agent that prints its argv and the
variables in question. Each case that says nothing about the overlay is checked against one that
must say it, so a quiet stderr means the launcher read the overlay, not that it never looked.
"""

from __future__ import annotations

import getpass
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "agent-session"
SHIMS = DOTFILES / "shims"
DSN = DOTFILES / "scripts" / "omp-session-dsn"
USER = "agent-session-overlay-test-user"
SENTENCE = "comes from the private overlay at"
SHOWN = ("OMP_CONTEXT", "SLACK_POST_SECRET_NAME", "HOOK_ORDER", "HOOK_ARGS", "HOOK_RAN")
REPORT = "\n".join(['printf "ARG=%s\\n" "$@"', *(f'printf "{k}=%s\\n" "${{{k}-<unset>}}"' for k in SHOWN)])


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def parsed(stdout: str) -> tuple[list[str], dict[str, str]]:
    args = [line[4:] for line in stdout.splitlines() if line.startswith("ARG=")]
    values = dict(line.split("=", 1) for line in stdout.splitlines() if not line.startswith("ARG=") and "=" in line)
    return args, values


def overlay_lines(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if SENTENCE in line]


class Overlay:
    """A scratch DOTFILES_DIR and the private overlay inside it."""

    dot: Path
    root: Path

    def __init__(self, root: Path) -> None:
        self.dot = root / "dotfiles"
        executable(self.dot / "scripts" / "agent-secrets-session", 'exec "$@"')
        executable(self.dot / "scripts" / "gh-agent-config", "echo /nonexistent")
        (self.dot / "shims").mkdir()
        self.root = self.dot / ".secrets" / "dotfiles"

    def env_sh(self, text: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _ = (self.root / "env.sh").write_text(text, encoding="utf-8")

    def hook(self, name: str, body: str) -> Path:
        path = self.root / "agent-session.d" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(body, encoding="utf-8")
        return path


ORDERED_HOOKS = {
    "20-second.sh": 'export HOOK_ORDER="${HOOK_ORDER}2"\nexport HOOK_ARGS="$*"\n',
    "10-first.sh": 'export HOOK_ORDER="${HOOK_ORDER:-}1"\n',
    "30-not-a-hook.txt": 'export HOOK_ORDER="${HOOK_ORDER}X"\n',
}
FAILING_HOOKS = {
    "10-unset-then-false.sh": 'printf "%s" "$NO_SUCH_VARIABLE_ANYWHERE" >/dev/null\nfalse\n',
    "20-returns-3.sh": "return 3\n",
    "30-good.sh": "export HOOK_RAN=yes\n",
}


class AgentSessionOverlay(unittest.TestCase):
    root: Path = Path()
    overlay: Overlay  # pyright: ignore[reportUninitializedInstanceVariable]
    agent: Path = Path()
    base: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-overlay-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.overlay = Overlay(self.root)
        nvme = self.root / "nvme" / USER
        nvme.mkdir(parents=True)
        self.agent = self.root / "bin" / "agent"
        executable(self.agent, REPORT)
        self.base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(self.overlay.dot),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(nvme),
            "AGENT_SECRETS_KEY_DIR": str(self.root / "keys"),
        }

    def launch(self, *args: str, **env: str) -> tuple[list[str], dict[str, str], str]:
        result = subprocess.run([str(SCRIPT), str(self.agent), *args], env={**self.base, **env}, cwd=self.root,
                                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        got_args, values = parsed(result.stdout)
        self.assertTrue(values, f"the agent printed nothing, so this case reads nothing: {result.stderr}")
        return got_args, values, result.stderr

    def test_the_overlay_names_the_context_and_the_slack_secret_over_the_callers(self) -> None:
        self.overlay.env_sh('OMP_DEFAULT_CONTEXT=work\nSLACK_POST_SECRET_NAME="EXAMPLE_SLACK_BOT"\n')
        _ = self.overlay.hook("10-noop.sh", ":\n")
        _, values, stderr = self.launch(OMP_CONTEXT="personal", SLACK_POST_SECRET_NAME="LEGION_SLACK_BOT_TOKEN")
        self.assertEqual((values["OMP_CONTEXT"], values["SLACK_POST_SECRET_NAME"]), ("work", "EXAMPLE_SLACK_BOT"))
        self.assertEqual(overlay_lines(stderr), [], stderr)

    def test_without_the_overlay_the_slack_secret_is_unset_the_context_left_and_one_line_says_so(self) -> None:
        _, values, stderr = self.launch(OMP_CONTEXT="personal", SLACK_POST_SECRET_NAME="LEGION_SLACK_BOT_TOKEN")
        self.assertEqual((values["OMP_CONTEXT"], values["SLACK_POST_SECRET_NAME"]), ("personal", "<unset>"))
        lines = overlay_lines(stderr)
        self.assertEqual(len(lines), 1, stderr)
        for named in ("agent-session:", "OMP_DEFAULT_CONTEXT", "SLACK_POST_SECRET_NAME", "agent-session.d",
                      f"{SENTENCE} {self.overlay.root}"):
            self.assertIn(named, lines[0])
        _, values, _ = self.launch()
        self.assertEqual((values["OMP_CONTEXT"], values["SLACK_POST_SECRET_NAME"]), ("<unset>", "<unset>"))

    def test_an_overlay_without_one_value_leaves_that_one_out_and_names_only_it(self) -> None:
        self.overlay.env_sh("OMP_DEFAULT_CONTEXT=work\n")
        _, values, stderr = self.launch(SLACK_POST_SECRET_NAME="LEGION_SLACK_BOT_TOKEN")
        self.assertEqual((values["OMP_CONTEXT"], values["SLACK_POST_SECRET_NAME"]), ("work", "<unset>"))
        lines = overlay_lines(stderr)
        self.assertEqual(len(lines), 1, stderr)
        self.assertIn("SLACK_POST_SECRET_NAME", lines[0])
        self.assertNotIn("OMP_DEFAULT_CONTEXT", lines[0])

    def test_hooks_run_in_name_order_with_the_agents_argv(self) -> None:
        self.overlay.env_sh("OMP_DEFAULT_CONTEXT=work\nSLACK_POST_SECRET_NAME=EXAMPLE_SLACK_BOT\n")
        for name, body in ORDERED_HOOKS.items():
            _ = self.overlay.hook(name, body)
        args, values, stderr = self.launch("--resume", "two words")
        self.assertEqual(values["HOOK_ORDER"], "12")
        self.assertEqual(values["HOOK_ARGS"], f"{self.agent} --resume two words")
        self.assertEqual(args, ["--resume", "two words"], "a hook's arguments leaked into the agent's argv")
        self.assertEqual(overlay_lines(stderr), [], stderr)

    def test_a_failing_hook_is_named_and_the_launch_goes_on(self) -> None:
        self.overlay.env_sh("OMP_DEFAULT_CONTEXT=work\nSLACK_POST_SECRET_NAME=EXAMPLE_SLACK_BOT\n")
        for name, body in FAILING_HOOKS.items():
            _ = self.overlay.hook(name, body)
        args, values, stderr = self.launch("--print", "hi")
        self.assertEqual((args, values["HOOK_RAN"]), (["--print", "hi"], "yes"))
        said = [line for line in stderr.splitlines() if "session hook" in line]
        self.assertEqual(len(said), 2, stderr)
        self.assertIn("10-unset-then-false.sh exited 1", said[0])
        self.assertIn("20-returns-3.sh exited 3", said[1])

    def test_hooks_without_env_sh_still_run_and_the_missing_file_is_said(self) -> None:
        for name, body in ORDERED_HOOKS.items():
            _ = self.overlay.hook(name, body)
        _, values, stderr = self.launch()
        self.assertEqual(values["HOOK_ORDER"], "12")
        self.assertEqual(len(overlay_lines(stderr)), 1, stderr)

    def test_an_overlay_without_hooks_names_only_the_hooks(self) -> None:
        self.overlay.env_sh("OMP_DEFAULT_CONTEXT=work\nSLACK_POST_SECRET_NAME=EXAMPLE_SLACK_BOT\n")
        _, values, stderr = self.launch()
        self.assertEqual(values["OMP_CONTEXT"], "work")
        lines = overlay_lines(stderr)
        self.assertEqual(len(lines), 1, stderr)
        self.assertIn("agent-session.d", lines[0])
        self.assertNotIn("OMP_DEFAULT_CONTEXT", lines[0])


class ShimOverlay(unittest.TestCase):
    """shims/claude, and codex through its link, run the same hooks before the real binary."""

    root: Path = Path()
    overlay: Overlay  # pyright: ignore[reportUninitializedInstanceVariable]
    bin: Path = Path()
    base: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-shim-overlay-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.overlay = Overlay(self.root)
        self.bin = self.root / "bin"
        for name in ("claude", "codex"):
            executable(self.bin / name, REPORT)
        self.base = {"PATH": f"{SHIMS}:{self.bin}:/usr/bin:/bin", "HOME": str(self.root),
                     "DOTFILES_DIR": str(self.overlay.dot), "XDG_CONFIG_HOME": str(self.root / "config")}

    def shim(self, name: str, *args: str) -> tuple[list[str], dict[str, str], str]:
        result = subprocess.run([name, *args], env=self.base, cwd=self.root, capture_output=True, text=True,
                                timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        got_args, values = parsed(result.stdout)
        self.assertTrue(values, f"the stand-in printed nothing, so this case reads nothing: {result.stderr}")
        return got_args, values, result.stderr

    def test_claude_and_codex_run_the_hooks_with_the_real_binarys_argv(self) -> None:
        self.overlay.env_sh("OTHER=1\n")
        for name, body in ORDERED_HOOKS.items():
            _ = self.overlay.hook(name, body)
        for name in ("claude", "codex"):
            with self.subTest(name=name):
                args, values, stderr = self.shim(name, "--version", "two words")
                self.assertEqual(values["HOOK_ORDER"], "12")
                self.assertEqual(values["HOOK_ARGS"], f"{self.bin / name} --version two words")
                self.assertEqual(args, ["--version", "two words"])
                self.assertEqual(overlay_lines(stderr), [], stderr)

    def test_a_failing_hook_is_named_and_claude_still_runs(self) -> None:
        self.overlay.env_sh("OTHER=1\n")
        for name, body in FAILING_HOOKS.items():
            _ = self.overlay.hook(name, body)
        args, values, stderr = self.shim("claude", "-p", "hi")
        self.assertEqual((args, values["HOOK_RAN"]), (["-p", "hi"], "yes"))
        said = [line for line in stderr.splitlines() if "session hook" in line]
        self.assertEqual(len(said), 2, stderr)
        self.assertTrue(said[0].startswith("claude: the session hook "), said)

    def test_without_the_overlay_one_line_says_so_and_claude_runs(self) -> None:
        args, _, stderr = self.shim("claude", "--version")
        self.assertEqual(args, ["--version"])
        lines = overlay_lines(stderr)
        self.assertEqual(len(lines), 1, stderr)
        self.assertTrue(lines[0].startswith("claude: "), lines)
        self.assertIn("agent-session.d", lines[0])

    def test_an_overlay_without_hooks_says_so_and_claude_runs(self) -> None:
        self.overlay.env_sh("OTHER=1\n")
        args, _, stderr = self.shim("claude", "--version")
        self.assertEqual(args, ["--version"])
        lines = overlay_lines(stderr)
        self.assertEqual(len(lines), 1, stderr)
        self.assertTrue(lines[0].startswith("claude: "), lines)
        self.assertIn("agent-session.d", lines[0])


def login_home() -> str:
    return pwd.getpwnam(getpass.getuser()).pw_dir


DSN_SKIP = next((why for test, why in (
    (os.path.exists("/.dockerenv") or bool(os.environ.get("AGENTBOX_BOX")), "omp-session-dsn --ensure stops in a box"),
    (not Path(login_home()).is_dir(), "no login home"),
    ((Path(login_home()) / ".omp" / "session-sql-enabled").exists(),
     "this machine is marked for the session database, so --ensure never asks for the proxy unit"),
) if test), "")


@unittest.skipIf(DSN_SKIP, DSN_SKIP)
class OmpSessionDsnProxyUnit(unittest.TestCase):
    """omp-session-dsn --ensure, on a host with no session-database marker, asks systemd whether the
    proxy unit OMP_SESSION_SQL_PROXY_UNIT names is enabled; with no name it asks nothing and passes,
    and one line names the overlay when its env.sh lacks the name. HOME must be the login home for the
    question to be asked at all."""

    root: Path = Path()
    overlay: Overlay  # pyright: ignore[reportUninitializedInstanceVariable]
    calls: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="omp-session-dsn-overlay-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.overlay = Overlay(self.root)
        self.calls = self.root / "systemctl.calls"
        executable(self.root / "stubs" / "systemctl", f'printf "%s\\n" "$*" >>"{self.calls}"')

    def ensure(self, **env: str) -> subprocess.CompletedProcess[str]:
        base = {"PATH": f"{self.root / 'stubs'}:/usr/bin:/bin", "HOME": login_home(), "DOTFILES_DIR": str(self.overlay.dot),
                "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_RUNTIME_DIR": str(self.root / "runtime"),
                "OMP_SESSION_SQL_PROXY_UNIT": ""}
        return subprocess.run([str(DSN), "--ensure", str(self.root / "elsewhere" / "dsn")], env={**base, **env},
                              capture_output=True, text=True, timeout=60, check=False)

    def asked(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def test_the_overlays_unit_is_asked_about(self) -> None:
        self.overlay.env_sh("OMP_SESSION_SQL_PROXY_UNIT=example-proxy.service\n")
        done = self.ensure()
        self.assertEqual(self.asked(), ["--user is-enabled --quiet example-proxy.service"], done.stderr)
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn("runtime connection file is missing", done.stderr)

    def test_the_callers_unit_wins_over_the_overlays(self) -> None:
        self.overlay.env_sh("OMP_SESSION_SQL_PROXY_UNIT=example-proxy.service\n")
        _ = self.ensure(OMP_SESSION_SQL_PROXY_UNIT="caller-proxy.service")
        self.assertEqual(self.asked(), ["--user is-enabled --quiet caller-proxy.service"])

    def test_without_a_unit_name_nothing_is_asked_and_the_host_is_not_on_sql(self) -> None:
        """With no env.sh the launcher that runs --ensure (agent-session) has said once in this launch
        that the overlay is missing, so --ensure adds no line. An env.sh that lacks the name, or holds
        it empty, is an old overlay copy nobody else names: one line says so. Neither asks systemd."""
        done = self.ensure()
        self.assertEqual((done.returncode, done.stderr, self.asked()), (0, "", []))
        for text in ("OTHER=1\n", "OMP_SESSION_SQL_PROXY_UNIT=\n"):
            with self.subTest(env_sh=text):
                self.overlay.env_sh(text)
                done = self.ensure()
                self.assertEqual((done.returncode, self.asked()), (0, []), done.stderr)
                self.assertEqual(len(done.stderr.splitlines()), 1, done.stderr)
                [line] = overlay_lines(done.stderr)
                self.assertTrue(line.startswith("omp-session-dsn: "), line)
                self.assertIn(f"(OMP_SESSION_SQL_PROXY_UNIT) {SENTENCE} {self.overlay.root}", line)


if __name__ == "__main__":
    _ = unittest.main()
