#!/usr/bin/env python3
"""shims/claude and shims/codex: the model-spend environment (scripts/agent-spend-env.sh), then the real binary.

A claude a script or a session's bash tool starts by name inherits its omp parent's collector,
OTEL_LOGS_EXPORTER=none and any content switch of omp's (which an earlier launch set); through the shim it gets Claude
Code's telemetry and span switches (its spans, with tool details, tool content at Claude Code's own limit and its
machine's host.name, go to the collector, which sends them to Langfuse, dispatch://INFRA-9284), loses omp's switch,
and gets the project the parent session's file names, and no header: the collector's tailnet endpoint takes no token
(dispatch://INFRA-832). It loses a generic, metrics, traces or logs header it inherited, and so does Codex (Codex's
built-in metrics exporter would send a generic or metrics header to OpenAI), which loses every harness's switches.
Claude Code gets host.name, the machine's host name, among its tags (Claude Code before v2.1.326 cannot name it
itself) unless it inherited one, under the setup's rule; Codex keeps a host.name it inherited and gets none of its
own. A caller on a different collector keeps everything. The shim takes the first real binary past its own PATH
entry, then for claude in ~/.local/bin (where Claude Code's installer puts it), never mise's shims dir (which hands
the call back to PATH) or another shims/ copy, and hands it its arguments and PATH unchanged.

Technique: the real shims, run with DOTFILES_DIR at a scratch copy holding scripts/agent-spend-env.sh and a test
person, XDG_CONFIG_HOME holding the endpoint as the company's spend setup writes it; PATH is the shims dir, a
scratch mise shims dir whose claude and codex would loop back to PATH, and a dir of stand-in binaries that print their
argv, PATH and spend environment.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SHIMS = DOTFILES / "shims"
ENDPOINT = "http://100.64.0.1"  # as the spend setup writes it: svc:spend's tailnet address
PARENT = "01a14b36-227b-7141-acdb-b5397251a0b1"
KEYS = (
    "THEOREM_PROJECT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
    "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_LOGS_EXPORTER",
    "OTEL_TRACES_EXPORTER",
    "OTEL_METRICS_EXPORTER",
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
    "OTEL_LOG_TOOL_DETAILS",
    "OTEL_LOG_TOOL_CONTENT",
    "OTEL_RESOURCE_INCLUDE_HOST",
    "CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
)


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AgentSpendShimTest(unittest.TestCase):
    root: Path = Path()
    config: Path = Path()
    path: str = ""
    base: dict[str, str] = {}

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-spend-shims-"))
        self.addCleanup(shutil.rmtree, self.root)
        dotfiles = self.root / "dotfiles"
        (dotfiles / "agent-spend").mkdir(parents=True)
        (dotfiles / "scripts").mkdir()
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        (dotfiles / "agent-spend" / "person").write_text("sami@theorem.dev\n")
        self.config = self.root / "config"
        (self.config / "agent-spend" / "sessions").mkdir(parents=True)
        (self.config / "agent-spend" / "endpoint").write_text(f"{ENDPOINT}\n")
        (self.config / "agent-spend" / "sessions" / PARENT).write_text("oss-verify\n")
        mise = self.root / "mise"
        (mise / "shims").mkdir(parents=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        report = 'printf "%s\\n" "NAME=$(basename "$0")" "ARGS=$*" "PATH=$PATH"' + "".join(
            f' "{k}=${{{k}-<unset>}}"' for k in KEYS
        )
        for name in ("claude", "codex"):
            executable(mise / "shims" / name, f'exec {name} "$@"')
            executable(bin_dir / name, report)
        self.path = f"{SHIMS}:{mise / 'shims'}:{bin_dir}:/usr/bin:/bin"
        self.base = {
            "PATH": self.path,
            "HOME": str(self.root),
            "DOTFILES_DIR": str(dotfiles),
            "XDG_CONFIG_HOME": str(self.config),
            "MISE_DATA_DIR": str(mise),
            "HOSTNAME": "box-7",
        }

    def run_shim(self, name: str, env: dict[str, str], *args: str) -> dict[str, str]:
        result = subprocess.run(
            [name, *args],
            env={**self.base, **env},
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def test_claude_under_an_omp_session_reports_under_its_parents_project(self) -> None:
        out = self.run_shim(
            "claude",
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT,
                "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer t0ken",
                "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "Authorization=Bearer t0ken",
                "OTEL_RESOURCE_ATTRIBUTES": "theorem.project=binary-equivalence,theorem.person=sami@theorem.dev",
                "OTEL_LOGS_EXPORTER": "none",
                "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "true",
                "THEOREM_PROJECT": "binary-equivalence",
                "OMP_SESSION_ID": PARENT,
            },
            "-p",
            "say ok",
        )
        self.assertEqual(out["NAME"], "claude")
        self.assertEqual(out["ARGS"], "-p say ok")
        self.assertEqual(out["PATH"], self.path)
        self.assertEqual(out["CLAUDE_CODE_ENABLE_TELEMETRY"], "1")
        self.assertEqual(out["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"], "1")
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "otlp")
        self.assertEqual(out["OTEL_TRACES_EXPORTER"], "otlp")
        self.assertEqual((out["OTEL_LOG_TOOL_DETAILS"], out["OTEL_LOG_TOOL_CONTENT"]), ("1", "1"))
        self.assertEqual(out["OTEL_RESOURCE_INCLUDE_HOST"], "1")
        # Its own content limit: a raised one made one export request big enough for the collector to refuse.
        self.assertEqual(out["CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH"], "<unset>")
        self.assertEqual(out["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"], "<unset>")
        self.assertEqual(out["OTEL_METRICS_EXPORTER"], "none")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], ENDPOINT)
        self.assertEqual(out["OTEL_EXPORTER_OTLP_HEADERS"], "<unset>")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_TRACES_HEADERS"], "<unset>")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_LOGS_HEADERS"], "<unset>")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_PROTOCOL"], "http/protobuf")
        self.assertEqual(out["THEOREM_PROJECT"], "oss-verify")
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], "theorem.project=oss-verify,theorem.person=sami@theorem.dev,host.name=box-7")

    def test_claude_names_its_machine_once_by_a_name_that_survives_as_a_tag(self) -> None:
        # The setup's shell line gives every shell host.name: Claude Code keeps that one and gets no second.
        out = self.run_shim("claude", {"OTEL_RESOURCE_ATTRIBUTES": "host.name=box-7"})
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], "host.name=box-7,theorem.project=shared,theorem.person=sami@theorem.dev")
        # A name that is not 1 to 255 of A-Z a-z 0-9 . _ @ + - is left out, never cut or escaped.
        out = self.run_shim("claude", {"HOSTNAME": "bôx", "LC_ALL": "C.UTF-8"})
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], "theorem.project=shared,theorem.person=sami@theorem.dev")

    def test_claude_with_no_collector_set_gets_this_machines(self) -> None:
        out = self.run_shim("claude", {})
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], ENDPOINT)
        self.assertEqual(out["CLAUDE_CODE_ENABLE_TELEMETRY"], "1")
        self.assertEqual(out["THEOREM_PROJECT"], "shared")

    def test_a_different_collector_keeps_everything(self) -> None:
        env = {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://lane:4318",
            "OTEL_RESOURCE_ATTRIBUTES": "theorem.project=oss-verify,theorem.lane=a",
            "OTEL_LOGS_EXPORTER": "none",
            "OMP_SESSION_ID": PARENT,
        }
        out = self.run_shim("claude", env)
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://lane:4318")
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], env["OTEL_RESOURCE_ATTRIBUTES"])
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "none")
        self.assertEqual(out["CLAUDE_CODE_ENABLE_TELEMETRY"], "<unset>")

    def test_codex_skips_mises_shims_dir_and_gets_the_tags(self) -> None:
        # Codex keeps the host.name its shell had (the setup's shell line gives one) and gets none of its own.
        out = self.run_shim(
            "codex",
            {"OMP_SESSION_ID": PARENT, "OTEL_LOGS_EXPORTER": "none", "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer x",
             "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "Authorization=Bearer x",
             "OTEL_RESOURCE_ATTRIBUTES": "theorem.project=legion,host.name=box-7",
             "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "true", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
             "OTEL_LOG_TOOL_DETAILS": "1", "OTEL_LOG_TOOL_CONTENT": "1", "OTEL_RESOURCE_INCLUDE_HOST": "1"},
            "exec",
            "hi",
        )
        self.assertEqual((out["NAME"], out["ARGS"]), ("codex", "exec hi"))
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"],
                         "host.name=box-7,theorem.project=oss-verify,theorem.person=sami@theorem.dev")
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "<unset>")
        self.assertEqual(out["CLAUDE_CODE_ENABLE_TELEMETRY"], "<unset>")
        for k in ("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "OTEL_LOG_TOOL_DETAILS", "OTEL_LOG_TOOL_CONTENT",
                  "OTEL_RESOURCE_INCLUDE_HOST", "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"):
            self.assertEqual(out[k], "<unset>", k)
        self.assertEqual((out["OTEL_EXPORTER_OTLP_HEADERS"], out["OTEL_EXPORTER_OTLP_METRICS_HEADERS"]), ("<unset>", "<unset>"))

    def test_no_endpoint_file_runs_claude_untouched(self) -> None:
        (self.config / "agent-spend" / "endpoint").unlink()
        out = self.run_shim("claude", {"OTEL_LOGS_EXPORTER": "none"}, "--version")
        self.assertEqual(out["ARGS"], "--version")
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "none")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], "<unset>")

    def test_no_real_binary_is_exit_127_not_a_loop(self) -> None:
        result = subprocess.run(
            ["claude"],
            env={**self.base, "PATH": f"{SHIMS}:{self.root / 'mise' / 'shims'}:/usr/bin:/bin"},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 127, result.stderr)

    def test_claude_off_path_runs_from_claude_codes_install_dir(self) -> None:
        # Claude Code's installer puts claude in ~/.local/bin, which .bashrc does not put on PATH: on 2026-12-21 the
        # shell of dotfiles-sync's tools step on the laptop lacked it, and every claude that step ran exited 127.
        local_bin = self.root / ".local" / "bin"
        local_bin.mkdir(parents=True)
        _ = shutil.copy(self.root / "bin" / "claude", local_bin / "claude")
        path = f"{SHIMS}:{self.root / 'mise' / 'shims'}:/usr/bin:/bin"
        out = self.run_shim("claude", {"PATH": path}, "--version")
        self.assertEqual((out["NAME"], out["ARGS"], out["PATH"]), ("claude", "--version", path))

    def test_a_wrapper_in_claude_codes_install_dir_is_exit_127_not_a_loop(self) -> None:
        local_bin = self.root / ".local" / "bin"
        local_bin.mkdir(parents=True)
        (local_bin / "claude").symlink_to(SHIMS / "claude")
        result = subprocess.run(
            ["claude"],
            env={**self.base, "PATH": f"{SHIMS}:{self.root / 'mise' / 'shims'}:/usr/bin:/bin"},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn(f"no claude on PATH past this shim or in {local_bin}", result.stderr)

    def test_codex_off_path_is_not_taken_from_claude_codes_install_dir(self) -> None:
        # Codex does not get the ~/.local/bin step: a codex there, off PATH, is not run.
        local_bin = self.root / ".local" / "bin"
        local_bin.mkdir(parents=True)
        _ = shutil.copy(self.root / "bin" / "codex", local_bin / "codex")
        result = subprocess.run(
            ["codex"],
            env={**self.base, "PATH": f"{SHIMS}:{self.root / 'mise' / 'shims'}:/usr/bin:/bin"},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
        self.assertIn("no codex on PATH past this shim other than a wrapper", result.stderr)


class TrackedClaudeSettingsTest(unittest.TestCase):
    """The tracked .claude/settings.json (every machine's CLAUDE_CONFIG_DIR, .bashrc) makes a claude started by its
    path record its spend: telemetry on, logs and spans to the collector's tailnet endpoint (svc:spend's tailnet
    address, http:// and an IPv4 address in 100.64.0.0/10), its spans with tool details, tool content at Claude Code's
    own limit (61440 characters: a raised one made one export request big enough for the collector to refuse, and
    Claude Code exports only the output it kept for the model, which the gateway records) and its machine's host.name
    and host.id (OTEL_RESOURCE_INCLUDE_HOST, Claude Code v2.1.326 and later), which the collector sends to Langfuse
    (dispatch://INFRA-9284), and no prompt or reply text, which the model gateway records, metrics off, the four header
    variables emptied, and no otelHeadersHelper, so the file holds no token and no machine's path. The tailnet endpoint
    takes no token (dispatch://INFRA-832); a machine off the tailnet cannot reach it. The address is svc:spend's,
    bootstrap's output spendCollectorTailnetUrl of the 2026-10-31 06:48Z apply."""

    def test_the_tracked_settings(self) -> None:
        import json

        text = (DOTFILES / ".claude" / "settings.json").read_text()
        settings = json.loads(text)
        env = settings["env"]
        self.assertNotIn("otelHeadersHelper", settings)
        self.assertEqual(env["CLAUDE_CODE_ENABLE_TELEMETRY"], "1")
        self.assertEqual(env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"], "1")
        self.assertEqual((env["OTEL_LOGS_EXPORTER"], env["OTEL_TRACES_EXPORTER"], env["OTEL_METRICS_EXPORTER"]),
                         ("otlp", "otlp", "none"))
        self.assertRegex(env["OTEL_EXPORTER_OTLP_ENDPOINT"],
                         r"^http://100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(\.[0-9]{1,3}){2}$")
        self.assertEqual(env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"], env["OTEL_EXPORTER_OTLP_ENDPOINT"] + "/v1/logs")
        for k in ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
                  "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "OTEL_LOG_RAW_API_BODIES", "BETA_TRACING_ENDPOINT"):
            self.assertEqual(env[k], "", k)
        for k in ("OTEL_LOG_USER_PROMPTS", "OTEL_LOG_ASSISTANT_RESPONSES"):
            self.assertEqual(env[k], "0", k)
        for k in ("OTEL_LOG_TOOL_DETAILS", "OTEL_LOG_TOOL_CONTENT", "OTEL_RESOURCE_INCLUDE_HOST"):
            self.assertEqual(env[k], "1", k)
        self.assertNotIn("CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH", env)
        self.assertNotIn("OTEL_RESOURCE_ATTRIBUTES", env)  # a settings env would override every launcher's tags
        self.assertNotIn("Bearer", text)
        self.assertNotIn("agent-spend", text)
        self.assertNotRegex(text, r"/home/|/Users/|/tmp/")


if __name__ == "__main__":
    unittest.main()
