#!/usr/bin/env python3
"""Tests for sami-devbox's omp routes to the model gateway (dispatch://INFRA-9284).

devbox/sami-devbox-check's omp_routes_check FAILs each provider, model or override of models.yml
whose address is not the script's fixed GATEWAY, each provider or model that names no address (omp
then calls the vendor's own), each provider with models of any kind that omp offers but that is no
provider of models.yml at the gateway, as omp's built-in google-vertex is when it finds a Google
login, and an offer with no chat model at the gateway; a provider of OFF_GATEWAY_PROVIDERS
(openai-codex, web, local) is a note. The function runs from the real script, with an `omp` on PATH
that prints a fixture's `omp models --json` and logs that it ran; `--routes` runs the whole script.

devbox/sami-devbox-model-routes removes the google-vertex provider from models.local.yml, gives
the google provider gemini-3.1-pro-preview-customtools, moves each google-vertex name of
config.local.yml to google or removes it, removes a list that held google-vertex names alone, keeps
an empty list and each chain keyed by a google-vertex model, adds the chain keys that move a saved
session from the old entry's two models, and prints each change. It runs with a `hostname` that says
sami-devbox and an omp-models-build that copies models.local.yml to the agent directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override

DOTFILES = Path(__file__).resolve().parents[2]
CHECK = DOTFILES / "devbox" / "sami-devbox-check"
ROUTES = DOTFILES / "devbox" / "sami-devbox-model-routes"
GATEWAY = "https://model-gateway.internal.theorem.dev"
KEY = "!/home/sami/.dotfiles/scripts/gateway-token"
VERTEX = "https://aiplatform.googleapis.com/v1/projects/theorem-agent-infra/locations/global/endpoints/openapi"
FAKE_OMP = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/omp.calls"
cat "$FAKE_DIR/omp.out"
exit "$(cat "$FAKE_DIR/omp.rc")"
"""

Row = dict[str, object]


def provider(url: str | None = GATEWAY, models: list[Row] | None = None, **other: str) -> Row:
    entry: Row = {"apiKey": KEY, **other}
    if url is not None:
        entry["baseUrl"] = url
    if models is not None:
        entry["models"] = models
    return entry


GATEWAY_ONLY: dict[str, Row] = {
    "anthropic": provider(GATEWAY, api="anthropic-messages"),
    "openai": provider(GATEWAY + "/v1", [{"id": "gpt-6.1-sol-flex", "baseUrl": GATEWAY + "/v1"}]),
    "google": provider(GATEWAY + "/v1", [{"id": "gemini-4-argon", "api": "openai-completions", "baseUrl": GATEWAY + "/v1"}]),
}
WITH_VERTEX: dict[str, Row] = {**GATEWAY_ONLY, "google-vertex": provider(
    VERTEX, [{"id": "google/gemini-4-argon"}], apiKey="!/opt/sami/dotfiles/scripts/gcloud-token-fast")}


def offer(extra: list[Row] | None = None, **counts: int) -> Row:
    """omp's `models --json --kind all`: one web engine, one local model, COUNTS chat models of each
    provider (an underscore for a dash), and EXTRA rows."""
    rows: list[Row] = [{"provider": "web", "id": "brave", "kind": "search"}, {"provider": "local", "id": "kokoro", "kind": "tts"}]
    for name, n in counts.items():
        rows += [cast(Row, {"provider": name.replace("_", "-"), "id": f"m{i}", "kind": "chat"}) for i in range(n)]
    return {"models": rows + (extra or [])}


def rows(provider_name: str, kind: str, n: int) -> list[Row]:
    return [{"provider": provider_name, "id": f"{kind}{i}", "kind": kind} for i in range(n)]


def at(value: object, *path: str | int) -> object:
    """The value at PATH in parsed JSON: a str step is an object's key, an int a list's index."""
    for step in path:
        value = cast(list[object], value)[step] if isinstance(step, int) else cast(Row, value)[step]
    return value


@final
class OmpRoutesCheckTest(unittest.TestCase):
    dir: Path = Path()
    home: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        _ = (bin_dir / "omp").write_text(FAKE_OMP)
        (bin_dir / "omp").chmod(0o755)
        self.home = self.dir / "home"
        (self.home / ".omp" / "agent").mkdir(parents=True)
        dot = self.dir / "dotfiles"
        (dot / "omp").mkdir(parents=True)
        _ = (dot / "omp" / "models.local.yml").write_text(json.dumps({"providers": {"anthropic": provider(GATEWAY)}}))
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_DIR=str(self.dir),
                        HOME=str(self.home), DOTFILES_DIR=str(dot))

    def write_case(self, providers: dict[str, Row], offered: Row | str, rc: int = 0) -> None:
        _ = (self.home / ".omp" / "agent" / "models.yml").write_text(json.dumps({"providers": providers}))
        _ = (self.dir / "omp.out").write_text(offered if isinstance(offered, str) else json.dumps(offered))
        _ = (self.dir / "omp.rc").write_text(str(rc))

    def run_case(self, providers: dict[str, Row], offered: Row | str, rc: int = 0, models: str = "") -> tuple[int, str]:
        self.write_case(providers, offered, rc)
        return self.sourced(f"omp_routes_check {models}; (( fails == 0 ))")

    def sourced(self, commands: str) -> tuple[int, str]:
        """COMMANDS run after the script's functions and settings, without its top-level `case`."""
        body = f"source <(sed '/^case \"${{1:-}}\" in/,$d' {CHECK}); {commands}"
        out = subprocess.run(["bash", "-c", body], env=self.env, capture_output=True, text=True, timeout=60)
        return out.returncode, out.stdout

    def omp_ran(self) -> bool:
        return (self.dir / "omp.calls").exists()

    def test_routes_at_the_gateway_pass_and_the_providers_off_it_by_design_are_notes(self) -> None:
        offered = offer(rows("openai", "embedding", 3) + rows("openai-codex", "image", 1),
                        anthropic=79, openai=81, google=1, openai_codex=10)
        rc, out = self.run_case(GATEWAY_ONLY, offered)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"ok   omp routes: each of the 3 providers of {self.home}/.omp/agent/models.yml, with each model and override, calls the model gateway at {GATEWAY}", out)
        self.assertIn("ok   omp routes: omp offers the models of the gateway providers anthropic (chat 79); google (chat 1); openai (chat 81, embedding 3)", out)
        self.assertIn("note omp routes: omp offers models of openai-codex (chat 10, image 1): the ChatGPT subscription login", out)
        self.assertIn("note omp routes: omp offers models of web (search 1): the engines of omp's web search tool", out)
        self.assertIn("note omp routes: omp offers models of local (tts 1): models that run on this machine", out)
        self.assertNotIn("FAIL", out)

    def test_the_google_vertex_provider_fails_for_its_address_and_its_offer(self) -> None:
        rc, out = self.run_case(WITH_VERTEX, offer(anthropic=79, openai=81, google=1, google_vertex=47))
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"the google-vertex provider calls {VERTEX}, not the model gateway at {GATEWAY}", out)
        self.assertIn("FAIL omp routes: omp offers models of google-vertex (chat 47), which is no provider of models.yml at the model gateway", out)

    def test_google_vertex_offered_from_the_environment_alone_fails(self) -> None:
        """omp's built-in google-vertex, with no entry in models.yml: an ADC file and a project and location."""
        rc, out = self.run_case(GATEWAY_ONLY, offer(anthropic=79, openai=81, google=1, google_vertex=45))
        self.assertNotEqual(rc, 0, out)
        self.assertIn("ok   omp routes: each of the 3 providers", out)
        self.assertIn("FAIL omp routes: omp offers models of google-vertex (chat 45), which is no provider", out)

    def test_a_provider_off_the_gateway_with_no_chat_model_fails(self) -> None:
        offered = offer(rows("elevenlabs", "tts", 2) + rows("elevenlabs", "stt", 1), anthropic=1, openai=1, google=1)
        rc, out = self.run_case(GATEWAY_ONLY, offered)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL omp routes: omp offers models of elevenlabs (stt 1, tts 2), which is no provider", out)

    def test_the_gateway_address_is_the_scripts_whatever_the_files_say(self) -> None:
        """The address is no longer read from models.local.yml: files that name another host fail."""
        direct = "https://api.anthropic.com"
        _ = (Path(self.env["DOTFILES_DIR"]) / "omp" / "models.local.yml").write_text(
            json.dumps({"providers": {"anthropic": provider(direct)}}))
        providers = {"anthropic": provider(direct), "openai": provider(direct, [{"id": "gpt-6.1-sol-flex", "baseUrl": direct}])}
        rc, out = self.run_case(providers, offer(anthropic=1, openai=1))
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"the anthropic provider calls {direct}, not the model gateway at {GATEWAY}", out)
        self.assertIn(f"FAIL omp routes: omp offers no chat model of a provider at the model gateway ({GATEWAY})", out)

    def test_a_model_or_override_with_an_address_of_its_own_off_the_gateway_fails(self) -> None:
        direct = "https://generativelanguage.googleapis.com/v1beta"
        google_model: Row = {"id": "gemini-4-argon", "baseUrl": direct}
        providers = {**GATEWAY_ONLY, "google": provider(GATEWAY + "/v1", [google_model]),
                     "openai": {**GATEWAY_ONLY["openai"], "modelOverrides": {"gpt-6.1-sol": {"baseUrl": "https://api.openai.com/v1"}}}}
        rc, out = self.run_case(providers, offer(anthropic=1, openai=1, google=1))
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"the google provider calls {direct}, not the model gateway", out)
        self.assertIn("the openai provider calls https://api.openai.com/v1, not the model gateway", out)

    def test_a_host_that_only_begins_with_the_gateways_fails(self) -> None:
        providers = {**GATEWAY_ONLY, "google": provider(GATEWAY + ".example.com/v1")}
        rc, out = self.run_case(providers, offer(anthropic=1, openai=1))
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"the google provider calls {GATEWAY}.example.com/v1, not the model gateway", out)

    def test_a_provider_or_model_with_no_address_fails(self) -> None:
        providers = {**GATEWAY_ONLY, "anthropic": provider(None), "google": provider(None, [{"id": "gemini-4-argon"}])}
        rc, out = self.run_case(providers, offer(openai=1))
        self.assertNotEqual(rc, 0, out)
        self.assertIn("the anthropic provider names no address, so omp calls the vendor's own", out)
        self.assertIn("the google provider and its model gemini-4-argon name no address", out)

    def test_a_models_yml_with_no_provider_fails(self) -> None:
        rc, out = self.run_case({}, offer(anthropic=1))
        self.assertNotEqual(rc, 0, out)
        self.assertIn("it names no provider, so nothing in it can be judged", out)

    def test_no_chat_model_at_the_gateway_fails(self) -> None:
        for offered in (offer(openai_codex=10), offer(rows("openai", "embedding", 3), openai_codex=10)):
            rc, out = self.run_case(GATEWAY_ONLY, offered)
            self.assertNotEqual(rc, 0, out)
            self.assertIn(f"FAIL omp routes: omp offers no chat model of a provider at the model gateway ({GATEWAY})", out)

    def test_an_omp_that_fails_or_prints_no_list_fails(self) -> None:
        rc, out = self.run_case(GATEWAY_ONLY, "", rc=1)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL omp routes: omp models --json --kind all exited 1", out)
        rc, out = self.run_case(GATEWAY_ONLY, "Warning: models.yml validation failed\n")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL omp routes: omp models --json --kind all printed no model list", out)

    def test_a_named_copy_is_judged_in_place_of_omps_file_with_no_omp_run(self) -> None:
        backup = self.dir / "models.yml.before"
        _ = backup.write_text(json.dumps({"providers": WITH_VERTEX}))
        rc, out = self.run_case(GATEWAY_ONLY, offer(anthropic=1), models=str(backup))
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"FAIL omp routes: {backup}: the google-vertex provider calls {VERTEX}", out)
        self.assertIn("note omp routes: omp's own offer is read for the models.yml omp reads", out)
        self.assertFalse(self.omp_ran(), out)
        _ = backup.write_text(json.dumps({"providers": GATEWAY_ONLY}))
        rc, out = self.run_case(WITH_VERTEX, offer(google_vertex=47), models=str(backup))
        self.assertEqual(rc, 0, out)

    def test_the_routes_option_runs_the_check_alone(self) -> None:
        self.write_case(GATEWAY_ONLY, offer(anthropic=1, openai=1, google=1))
        out = subprocess.run(["bash", str(CHECK), "--routes"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("ok   omp routes: omp offers the models of the gateway providers", out.stdout)
        self.assertTrue(self.omp_ran(), out.stdout)
        self.write_case(GATEWAY_ONLY, offer(anthropic=1, google_vertex=45))
        out = subprocess.run(["bash", str(CHECK), "--routes"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("FAIL omp routes: omp offers models of google-vertex (chat 45)", out.stdout)
        backup = self.dir / "models.yml.before"
        _ = backup.write_text(json.dumps({"providers": WITH_VERTEX}))
        out = subprocess.run(["bash", str(CHECK), "--routes", str(backup)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn(f"FAIL omp routes: {backup}: the google-vertex provider calls {VERTEX}", out.stdout)

    def test_both_halves_of_a_full_run_judge_omps_routes_and_the_host_allows_no_google_vertex(self) -> None:
        for half in ("host", "in_box"):
            rc, body = self.sourced(f"declare -f {half}")
            self.assertEqual(rc, 0, body)
            self.assertRegex(body, r"(?m)^\s*omp_routes_check;?$", half)
        _, body = self.sourced("declare -f host")
        self.assertNotIn("google-vertex", body)
        self.assertIn('select(. != "anthropic" and . != "openai" and . != "google")', body)


LOCAL_MODELS: Row = {"providers": {
    "openai": {"baseUrl": GATEWAY + "/v1", "apiKey": KEY, "models": []},
    "google-vertex": {"baseUrl": VERTEX, "api": "openai-completions", "apiKey": "!/opt/sami/dotfiles/scripts/gcloud-token-fast",
                      "models": [{"id": "google/gemini-3.1-pro-preview"}, {"id": "google/gemini-4-argon"}]},
    "anthropic": {"baseUrl": GATEWAY, "apiKey": KEY},
    "google": {"baseUrl": GATEWAY + "/v1", "apiKey": KEY,
               "models": [{"id": "gemini-4-neon", "baseUrl": GATEWAY + "/v1"}, {"id": "gemini-4-argon", "baseUrl": GATEWAY + "/v1"}]},
}}
LOCAL_CONFIG = """# the machine's own settings
modelRoles:
  default: anthropic/claude-opus-5-6
  vision: google-vertex/google/gemini-4-argon:medium
  plan: google-vertex/google/gemini-3.1-pro-preview
  smol: google-vertex/claude-haiku-5-5@default
  critic: [google-vertex/claude-opus-5-6@default]
  quick: [google-vertex/gemini-3.1-pro-preview, anthropic/claude-sonnet-5-6]
task:
  agentModelOverrides:
    explorer: [google-vertex/claude-sonnet-5-6@default]
    ux-designer: google-vertex/gemini-4-neon:medium
    reviewer: [google-vertex/claude-opus-5-6@default, anthropic/claude-opus-5-6]
retry:
  fallbackChains:
    # Fable falls back to nothing here
    anthropic/claude-fable-5-1: []
    vertex/google/gemini-3.1-pro-preview:
      - google-vertex/google/gemini-3.1-pro-preview:high
    google-vertex/google/gemini-4-argon:
      - google/gemini-4-argon
    vertex/claude-x:
      - google-vertex/claude-x
    google-vertex/claude-y:
      - google-vertex/claude-z
    anthropic/claude-opus-5-6:
      - google-vertex/claude-opus-5-6@default
      - anthropic/claude-sonnet-5-6
"""
CUSTOMTOOLS = "google/gemini-3.1-pro-preview-customtools"
FAKE_BUILD = """#!/bin/sh
mkdir -p "$OMP_AGENT_DIR"
cp "$DOTFILES_DIR/omp/models.local.yml" "$OMP_AGENT_DIR/models.yml"
"""


@final
class ModelRoutesTest(unittest.TestCase):
    dir: Path = Path()
    models: Path = Path()
    config: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        _ = (bin_dir / "hostname").write_text("#!/bin/sh\necho sami-devbox\n")
        (bin_dir / "hostname").chmod(0o755)
        dot = self.dir / "dotfiles"
        (dot / "omp").mkdir(parents=True)
        (dot / "scripts").mkdir()
        _ = (dot / "scripts" / "omp-models-build").write_text(FAKE_BUILD)
        (dot / "scripts" / "omp-models-build").chmod(0o755)
        self.models = dot / "omp" / "models.local.yml"
        self.config = dot / "omp" / "config.local.yml"
        _ = self.models.write_text(json.dumps(LOCAL_MODELS))
        _ = self.config.write_text(LOCAL_CONFIG)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", DOTFILES_DIR=str(dot),
                        OMP_AGENT_DIR=str(self.dir / "agent"))

    def run_routes(self) -> str:
        out = subprocess.run(["bash", str(ROUTES)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout

    def yq(self, path: Path) -> object:
        out = subprocess.run(["yq", "-o=json", ".", str(path)], capture_output=True, text=True, check=True)
        return cast(object, json.loads(out.stdout))

    def strings(self, value: object) -> list[str]:
        """Each string value in parsed JSON, not its keys."""
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [s for item in cast(list[object], value) for s in self.strings(item)]
        if isinstance(value, dict):
            return [s for item in cast(Row, value).values() for s in self.strings(item)]
        return []

    def test_google_vertex_goes_and_gemini_is_offered_through_the_gateway(self) -> None:
        out = self.run_routes()
        providers = cast(Row, at(self.yq(self.models), "providers"))
        self.assertNotIn("google-vertex", providers)
        google = {cast(str, m["id"]): m for m in cast(list[Row], at(providers, "google", "models"))}
        self.assertEqual(sorted(google), ["gemini-3.1-pro-preview-customtools", "gemini-4-argon", "gemini-4-neon"])
        row = google["gemini-3.1-pro-preview-customtools"]
        self.assertEqual((row["baseUrl"], row["api"], row["contextWindow"], row["maxTokens"]),
                         (GATEWAY + "/v1", "openai-completions", 1048576, 65536))
        self.assertEqual(row["cost"], {"input": 2, "output": 12, "cacheRead": 0.2, "cacheWrite": 0})
        self.assertIn("sami-devbox-model-routes: models.local.yml providers > google-vertex (2 models): removed\n", out)
        self.assertIn("sami-devbox-model-routes: models.local.yml providers > google > models > gemini-3.1-pro-preview-customtools: added\n", out)
        self.assertIn("google-vertex providers in", out)
        self.assertIn("(want none): 0 and 0", out)

    def test_each_google_vertex_name_of_the_config_moves_to_google_or_goes(self) -> None:
        _ = self.run_routes()
        config = self.yq(self.config)
        self.assertEqual(at(config, "modelRoles"), {"default": "anthropic/claude-opus-5-6",
                                                    "vision": "google/gemini-4-argon:medium",
                                                    "plan": CUSTOMTOOLS,
                                                    "quick": [CUSTOMTOOLS, "anthropic/claude-sonnet-5-6"]})
        self.assertEqual(at(config, "task", "agentModelOverrides"), {"ux-designer": "google/gemini-4-neon:medium",
                                                                     "reviewer": ["anthropic/claude-opus-5-6"]})
        self.assertEqual(at(config, "retry", "fallbackChains"), {
            "anthropic/claude-fable-5-1": [],
            "vertex/google/gemini-3.1-pro-preview": [CUSTOMTOOLS + ":high"],
            "google-vertex/google/gemini-4-argon": ["google/gemini-4-argon"],
            "anthropic/claude-opus-5-6": ["anthropic/claude-sonnet-5-6"],
            "google-vertex/google/gemini-3.1-pro-preview": [CUSTOMTOOLS],
            "openai/gpt-6.1-sol-flex": ["openai/gpt-6.2-sol-daybreak", "openai-codex/gpt-6.2-sol", "openai/gpt-6.2-sol"],
        })
        self.assertEqual([s for s in self.strings(config) if s.startswith("google-vertex/")], [])
        text = self.config.read_text()
        self.assertTrue(text.startswith("# the machine's own settings\n"))
        self.assertIn("# Fable falls back to nothing here\n    anthropic/claude-fable-5-1: []\n", text)

    def test_the_run_prints_each_entry_it_changes_old_to_new(self) -> None:
        out = self.run_routes()
        for line in (
            'config.local.yml modelRoles > smol: "google-vertex/claude-haiku-5-5@default" -> removed',
            'config.local.yml modelRoles > critic: ["google-vertex/claude-opus-5-6@default"] -> removed',
            f'config.local.yml modelRoles > quick: ["google-vertex/gemini-3.1-pro-preview","anthropic/claude-sonnet-5-6"] -> ["{CUSTOMTOOLS}","anthropic/claude-sonnet-5-6"]',
            'config.local.yml task > agentModelOverrides > ux-designer: "google-vertex/gemini-4-neon:medium" -> "google/gemini-4-neon:medium"',
            'config.local.yml retry > fallbackChains > google-vertex/claude-y: ["google-vertex/claude-z"] -> removed',
            f'config.local.yml retry > fallbackChains > google-vertex/google/gemini-3.1-pro-preview: added ["{CUSTOMTOOLS}"]',
        ):
            self.assertIn(f"sami-devbox-model-routes: {line}\n", out)
        self.assertNotIn("fallbackChains > google-vertex/google/gemini-4-argon: added", out)
        again = self.run_routes()
        changes = [line for line in again.splitlines()
                   if line.startswith(("sami-devbox-model-routes: config.local.yml", "sami-devbox-model-routes: models.local.yml"))]
        self.assertEqual(changes, [], again)

    def test_a_second_run_changes_nothing(self) -> None:
        _ = self.run_routes()
        models, config = self.models.read_bytes(), self.config.read_bytes()
        _ = self.run_routes()
        self.assertEqual((self.models.read_bytes(), self.config.read_bytes()), (models, config))


if __name__ == "__main__":
    _ = unittest.main()
