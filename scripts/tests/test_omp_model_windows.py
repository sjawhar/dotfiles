"""omp gives the OpenAI models sami-devbox routes through the gateway no window above the one the gateway advertises.

The gateway advertises 915000 tokens for these models, and OpenAI refused a GPT-6 request at 922000.
sami-devbox-model-routes wrote its four rows at 922000, so a box keeps such rows until it runs the script again.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
GATEWAY_WINDOW = 915000
ROUTED = ("gpt-6.1-sol-flex", "gpt-6.1-sol-flex-only", "gpt-6.2-sol-daybreak", "gpt-6.3-astra-daybreak")
BINARY = os.environ.get("OMP_TEST_BINARY")


def windows(root: Path, binary: str, pins: bool) -> dict[str, int]:
    dot, home, agent = root / "dotfiles", root / "home", root / "agent"
    for directory in (dot / "omp", dot / "scripts", home, agent):
        directory.mkdir(parents=True)
    shutil.copy2(DOTFILES / "omp" / "models.yml", dot / "omp" / "models.yml")
    if not pins:
        subprocess.run(["yq", "-i", "del(.providers.openai.modelOverrides)", str(dot / "omp" / "models.yml")], check=True)
    rows = [{"id": i, "name": i, "api": "openai-responses", "baseUrl": "http://127.0.0.1:9/v1", "reasoning": True,
             "input": ["text"], "contextWindow": 922000, "maxTokens": 128000,
             "cost": {"input": 2, "output": 10, "cacheRead": 0.1, "cacheWrite": 2.5}} for i in ROUTED]
    local = {"providers": {"openai": {"baseUrl": "http://127.0.0.1:9/v1", "apiKey": "offline", "models": rows}}}
    (dot / "omp" / "models.local.yml").write_text(json.dumps(local))
    for name in ("omp-models-build", "omp-models-check"):
        shutil.copy2(DOTFILES / "scripts" / name, dot / "scripts" / name)
    subprocess.run([str(dot / "scripts" / "omp-models-build"), str(agent / "models.yml")], check=True,
                   env={**os.environ, "DOTFILES_DIR": str(dot)})
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "dumb", "PI_CODING_AGENT_DIR": str(agent)}
    try:
        result = subprocess.run([binary, "models", "--json", "--kind", "all"], cwd=home, env=env,
                                capture_output=True, text=True, timeout=240)
    finally:  # omp may leave a daemon behind for this HOME
        for pid in (int(p) for p in os.listdir("/proc") if p.isdigit()):
            try:
                if f"HOME={home}".encode() in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                    os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    assert result.returncode == 0, result.stderr
    return {m["id"]: m["contextWindow"] for m in json.loads(result.stdout)["models"]
            if m["provider"] == "openai" and m["id"] in ROUTED}


@pytest.mark.skipif(not BINARY, reason="pinned omp required (OMP_TEST_BINARY)")
def test_a_routed_row_at_922000_runs_at_the_gateway_window(tmp_path: Path) -> None:
    assert BINARY
    unpinned = windows(tmp_path / "unpinned", BINARY, pins=False)
    assert unpinned == dict.fromkeys(ROUTED, 922000), f"control: {unpinned}"
    assert windows(tmp_path / "pinned", BINARY, pins=True) == dict.fromkeys(ROUTED, GATEWAY_WINDOW)
