#!/usr/bin/env python3
"""scripts/agent-session's model-spend tags (dispatch://INFRA-165, dispatch://INFRA-832).

The project is the first of: an explicit THEOREM_PROJECT; the resumed session's own file under
~/.config/agent-spend/sessions; the parent session's file (OMP_SESSION_ID); the inherited
theorem.project, unless it is the machine default every shell gets; agent-spend/projects; the
machine default; `shared`. Old project names become their COS stream. A caller already on this
machine's collector is re-tagged, its inherited tags replaced; a caller on a different collector
keeps everything. The collector is the tailnet endpoint, which takes no token: no harness gets a
header, and an inherited one is dropped; omp gets the machine's lane, and Claude Code its span switches (both
harnesses' spans go to Langfuse through the collector, dispatch://INFRA-9284), which omp loses; no harness gets omp's
content switch, which put each call's whole conversation on omp's chat span; both get the machine's host name
(host.name, unless they inherited one; left out when it is not 1 to 255 of A-Z a-z 0-9 . _ @ + -).

Technique: a scratch DOTFILES_DIR holding the real agent-spend/projects and a test person, and an
agent-secrets-session stub that execs its argv; a scratch XDG_CONFIG_HOME holding the endpoint and
session files (as the company's spend setup writes them); the agent is a script that prints
its environment.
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
SCRIPT = DOTFILES / "scripts" / "agent-session"
ENDPOINT = "http://100.64.0.1"  # as the spend setup writes it: svc:spend's tailnet address
HEADERS = ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
           "OTEL_EXPORTER_OTLP_METRICS_HEADERS")
# The span switches of Claude Code, with the value its launch gives each, which every other launch takes off, and omp's
# content switch, which every launch takes off.
CLAUDE_SWITCHES = {
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
    "OTEL_LOG_TOOL_DETAILS": "1",
    "OTEL_LOG_TOOL_CONTENT": "1",
    "OTEL_RESOURCE_INCLUDE_HOST": "1",
}
OMP_SWITCH = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
SWITCHES = (*CLAUDE_SWITCHES, OMP_SWITCH)
HOST = "box-7"  # the host name each run gets (HOSTNAME, which bash keeps when its environment sets it)
PARENT = "01a13dca-e979-7264-af32-f654ef57a6f5"
CHILD = "01a179b6-0b94-75ec-ac3b-2a5b132018c0"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AgentSessionSpendTest(unittest.TestCase):
    root: Path = Path()
    config: Path = Path()
    token: Path = Path()
    sessions: Path = Path()
    agent: Path = Path()
    cwd: Path = Path()
    base: dict[str, str] = {}

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-spend-"))
        self.addCleanup(shutil.rmtree, self.root)
        dotfiles = self.root / "dotfiles"
        (dotfiles / "agent-spend").mkdir(parents=True)
        (dotfiles / "scripts").mkdir()
        (dotfiles / "shims").mkdir()
        shutil.copy(DOTFILES / "agent-spend" / "projects", dotfiles / "agent-spend" / "projects")
        (dotfiles / "agent-spend" / "person").write_text("sami@theorem.dev\n")
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        # No omp runs any session here. agent-session resumes only on that answer (exit 1): a
        # liveness check that is missing, or exits otherwise, refuses the resume.
        executable(dotfiles / "scripts" / "omp-session-live", "exit 1")
        self.config = self.root / "config"
        (self.config / "agent-spend").mkdir(parents=True)
        (self.config / "agent-spend" / "endpoint").write_text(f"{ENDPOINT}\n")
        self.token = self.config / "agent-spend" / "token"  # what a setup before the tailnet endpoint left; never read
        self.sessions = self.config / "agent-spend" / "sessions"
        self.agent = self.root / "omp"
        executable(
            self.agent,
            'printf "%s\\n" "THEOREM_PROJECT=${THEOREM_PROJECT-}" "THEOREM_SUBPROJECT=${THEOREM_SUBPROJECT-}" '
            '"OTEL_EXPORTER_OTLP_ENDPOINT=${OTEL_EXPORTER_OTLP_ENDPOINT-}" '
            '"OTEL_RESOURCE_ATTRIBUTES=${OTEL_RESOURCE_ATTRIBUTES-}" '
            '"OTEL_LOGS_EXPORTER=${OTEL_LOGS_EXPORTER-<unset>}" "OTEL_TRACES_EXPORTER=${OTEL_TRACES_EXPORTER-<unset>}" '
            '"CLAUDE_CODE_ENABLE_TELEMETRY=${CLAUDE_CODE_ENABLE_TELEMETRY-<unset>}" '
            + "".join(f' "{k}=${{{k}-<unset>}}"' for k in SWITCHES)
            + "".join(f' "{h}=${{{h}-<unset>}}"' for h in HEADERS),
        )
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "DOTFILES_DIR": str(dotfiles),
            "XDG_CONFIG_HOME": str(self.config),
            "HOSTNAME": HOST,
        }

    def session_file(self, session: str, line: str) -> None:
        self.sessions.mkdir(mode=0o700, exist_ok=True)
        (self.sessions / session).write_text(f"{line}\n")

    def run_agent(self, env: dict[str, str], *args: str, cwd: Path | None = None) -> dict[str, str]:
        result = subprocess.run(
            [str(SCRIPT), str(self.agent), *args],
            env={**self.base, **env},
            cwd=cwd or self.cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def test_explicit_project_tags_a_new_session(self) -> None:
        out = self.run_agent({"THEOREM_PROJECT": "rocq-speed"})
        self.assertEqual(out["THEOREM_PROJECT"], "rocq-speed")
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], ENDPOINT)
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"], f"theorem.project=rocq-speed,theorem.person=sami@theorem.dev,host.name={HOST}"
        )

    def test_child_on_this_collector_takes_its_parent_sessions_project(self) -> None:
        self.session_file(PARENT, "agent-process")
        out = self.run_agent(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT,
                "OTEL_RESOURCE_ATTRIBUTES": "service.name=x,theorem.project=binary-equivalence,theorem.person=sami@theorem.dev",
                "OMP_SESSION_ID": PARENT,
            }
        )
        self.assertEqual(out["THEOREM_PROJECT"], "agent-process")
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"],
            f"service.name=x,theorem.project=agent-process,theorem.person=sami@theorem.dev,host.name={HOST}",
        )

    def test_child_with_no_parent_file_maps_the_inherited_old_tag(self) -> None:
        out = self.run_agent(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT,
                "OTEL_RESOURCE_ATTRIBUTES": "theorem.project=binary-equivalence,theorem.subproject=pipe",
                "OMP_SESSION_ID": PARENT,
            }
        )
        self.assertEqual(out["THEOREM_PROJECT"], "task-making")
        self.assertEqual(out["THEOREM_SUBPROJECT"], "pipe")
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"],
            f"theorem.project=task-making,theorem.subproject=pipe,theorem.person=sami@theorem.dev,host.name={HOST}",
        )

    def test_a_different_collector_keeps_its_tags(self) -> None:
        attrs = "theorem.project=oss-verify,theorem.person=lane"
        self.session_file(PARENT, "agent-process")
        out = self.run_agent(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://lane:4318", "OTEL_RESOURCE_ATTRIBUTES": attrs, "OMP_SESSION_ID": PARENT}
        )
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://lane:4318")
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], attrs)
        self.assertEqual(out["THEOREM_PROJECT"], "")

    def test_a_resumed_sessions_own_file_beats_its_parents(self) -> None:
        self.session_file(PARENT, "agent-process")
        self.session_file(CHILD, "verified-grader lane")
        out = self.run_agent({"OMP_SESSION_ID": PARENT}, "--resume", CHILD[:13])
        self.assertEqual((out["THEOREM_PROJECT"], out["THEOREM_SUBPROJECT"]), ("verified-grader", "lane"))

    def test_an_old_name_in_a_session_file_becomes_its_stream(self) -> None:
        self.session_file(CHILD, "linux-verify")
        self.assertEqual(self.run_agent({}, "-r", CHILD)["THEOREM_PROJECT"], "verified-linux")

    def test_an_explicit_project_on_resume_is_recorded_under_its_stream_name(self) -> None:
        self.run_agent({"THEOREM_PROJECT": "agent-infra"}, f"--resume=/s/2026-10-26T19-35-36-084Z_{CHILD}.jsonl")
        self.assertEqual((self.sessions / CHILD).read_text(), "legion\n")
        self.assertEqual((self.sessions / CHILD).stat().st_mode & 0o777, 0o600)

    def test_an_inherited_theorem_project_is_not_explicit(self) -> None:
        self.session_file(CHILD, "verified-grader")
        out = self.run_agent(
            {
                "THEOREM_PROJECT": "agent-process",
                "OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT,
                "OTEL_RESOURCE_ATTRIBUTES": "theorem.project=agent-process",
            },
            "--resume",
            CHILD,
        )
        self.assertEqual(out["THEOREM_PROJECT"], "verified-grader")
        self.assertEqual((self.sessions / CHILD).read_text(), "verified-grader\n")

    def test_an_omp_started_by_claude_code_turns_its_spans_back_on(self) -> None:
        out = self.run_agent(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT,
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_TRACES_EXPORTER": "otlp",
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                **CLAUDE_SWITCHES,
                OMP_SWITCH: "true",
            }
        )
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "none")
        self.assertEqual(out["OTEL_TRACES_EXPORTER"], "<unset>")
        self.assertEqual(out["CLAUDE_CODE_ENABLE_TELEMETRY"], "<unset>")
        for k in SWITCHES:
            self.assertEqual(out[k], "<unset>", k)

    def test_the_working_directory_glob_then_shared(self) -> None:
        task_repo = self.root / "src" / "binary-equivalence-example"
        task_repo.mkdir(parents=True)
        self.assertEqual(self.run_agent({}, cwd=task_repo)["THEOREM_PROJECT"], "task-making")
        self.assertEqual(self.run_agent({})["THEOREM_PROJECT"], "shared")

    def test_tailnet_endpoint_without_token_exports_and_sets_no_header(self) -> None:
        # An endpoint file and no token file: omp gets the endpoint and the tags, and no header and no content switch
        # (with it omp put each call's whole conversation on its chat span, which grew with the session past what the
        # collector takes in one request); an inherited header (an earlier setup's token in omp's traces header, a
        # generic one Codex's metrics exporter would send to OpenAI) and an inherited content switch are dropped;
        # Claude Code gets its logs and traces exporters and its span switches, and no content switch of omp's.
        inherited = {h: "Authorization=Bearer old" for h in HEADERS}
        out = self.run_agent({"THEOREM_PROJECT": "rocq-speed", **inherited, OMP_SWITCH: "true"})
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], ENDPOINT)
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"], f"theorem.project=rocq-speed,theorem.person=sami@theorem.dev,host.name={HOST}"
        )
        self.assertEqual(out["OTEL_LOGS_EXPORTER"], "none")
        self.assertEqual(out[OMP_SWITCH], "<unset>")
        for h in HEADERS:
            self.assertEqual(out[h], "<unset>", h)
        claude = self.root / "claude"
        shutil.copy(self.agent, claude)
        self.agent = claude
        out = self.run_agent({**inherited, OMP_SWITCH: "true"})
        self.assertEqual((out["CLAUDE_CODE_ENABLE_TELEMETRY"], out["OTEL_LOGS_EXPORTER"], out["OTEL_TRACES_EXPORTER"]),
                         ("1", "otlp", "otlp"))
        self.assertEqual({k: out[k] for k in SWITCHES}, {**CLAUDE_SWITCHES, OMP_SWITCH: "<unset>"})
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], f"theorem.project=shared,theorem.person=sami@theorem.dev,host.name={HOST}")
        for h in HEADERS:
            self.assertEqual(out[h], "<unset>", h)

    def test_a_token_file_an_earlier_setup_left_is_never_read(self) -> None:
        self.token.write_text("t0ken\n")
        out = self.run_agent({})
        self.assertEqual(out["OTEL_EXPORTER_OTLP_ENDPOINT"], ENDPOINT)
        self.assertNotIn("t0ken", "".join(out.values()))

    def test_the_machine_default_in_every_shell_is_not_an_inherited_project(self) -> None:
        # The setup's env.sh puts the machine's default project in every shell; the working directory still decides.
        (self.config / "agent-spend" / "default-project").write_text("legion\n")
        task_repo = self.root / "src" / "binary-equivalence-example"
        task_repo.mkdir(parents=True)
        shell = {"OTEL_RESOURCE_ATTRIBUTES": "theorem.project=legion,theorem.person=sami@theorem.dev"}
        self.assertEqual(self.run_agent(shell, cwd=task_repo)["THEOREM_PROJECT"], "task-making")
        self.assertEqual(self.run_agent(shell)["THEOREM_PROJECT"], "legion")
        other = {"OTEL_RESOURCE_ATTRIBUTES": "theorem.project=rocq-speed"}
        self.assertEqual(self.run_agent(other, cwd=task_repo)["THEOREM_PROJECT"], "rocq-speed")

    def test_the_machines_lane_unless_one_is_inherited(self) -> None:
        (self.config / "agent-spend" / "lane").write_text("box-1\n")
        out = self.run_agent({"THEOREM_PROJECT": "rocq-speed"})
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"],
            f"theorem.project=rocq-speed,theorem.person=sami@theorem.dev,theorem.lane=box-1,host.name={HOST}",
        )
        out = self.run_agent({"OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT, "OTEL_RESOURCE_ATTRIBUTES": "theorem.lane=l2,theorem.project=omp"})
        self.assertEqual(
            out["OTEL_RESOURCE_ATTRIBUTES"], f"theorem.lane=l2,theorem.project=omp,theorem.person=sami@theorem.dev,host.name={HOST}"
        )

    def test_omp_names_its_machine_once_by_a_name_that_survives_as_a_tag(self) -> None:
        # The setup's shell line gives every shell host.name: omp keeps that one and adds no second.
        out = self.run_agent(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": ENDPOINT, "OTEL_RESOURCE_ATTRIBUTES": f"theorem.project=rocq-speed,host.name={HOST}"}
        )
        self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], f"host.name={HOST},theorem.project=rocq-speed,theorem.person=sami@theorem.dev")
        # The setup's rule: 1 to 255 of A-Z a-z 0-9 . _ @ + -, else no host.name at all, never one cut or escaped; a
        # UTF-8 locale, in which a letter range can take in other letters, changes nothing.
        for host in ("Box-7.tail_1@x+y", "a" * 255):
            out = self.run_agent({"THEOREM_PROJECT": "rocq-speed", "HOSTNAME": host})
            self.assertTrue(out["OTEL_RESOURCE_ATTRIBUTES"].endswith(f",host.name={host}"), host)
        for host in ("a" * 256, "box 7", "box,7", "box=7", "box%7", "bôx", "ä" * 2):
            out = self.run_agent({"THEOREM_PROJECT": "rocq-speed", "HOSTNAME": host, "LC_ALL": "C.UTF-8"})
            self.assertEqual(out["OTEL_RESOURCE_ATTRIBUTES"], "theorem.project=rocq-speed,theorem.person=sami@theorem.dev", host)


if __name__ == "__main__":
    unittest.main()
