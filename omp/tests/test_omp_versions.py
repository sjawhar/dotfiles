"""omp/config.yml and omp/models.yml on both omp versions this repository supports: the omp 18 mise.toml pins and
omp 19. Each test runs the real binaries, named by OMP18_TEST_BINARY and OMP19_TEST_BINARY, in a private HOME. No
model discovery reaches a network: the openai provider is pointed at a closed local port, so a model's window comes
from omp's built-in catalog and these files alone. The omp-versions-test workflow runs them; outside CI, a test whose
binary is not named is skipped."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import cast

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
BINARIES = {"18": "OMP18_TEST_BINARY", "19": "OMP19_TEST_BINARY"}
ASTRA = ("gpt-6.2-astra", "gpt-6.3-astra")


def binary(version: str) -> str:
    path = os.environ.get(BINARIES[version], "")
    if not path:
        if os.environ.get("CI"):
            pytest.fail(f"{BINARIES[version]} names no omp {version} binary")
        pytest.skip(f"{BINARIES[version]} names no omp {version} binary")
    return path


def omp(version: str, home: Path, *args: str) -> str:
    done = subprocess.run([binary(version), *args], capture_output=True, text=True, timeout=300, check=False,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin", "TMPDIR": str(home)})
    assert done.returncode == 0, (version, args, done.stdout[-2000:], done.stderr[-2000:])
    return done.stdout


def yaml(path: Path) -> dict[str, object]:
    yq = shutil.which("yq")
    assert yq, "yq is not on PATH"
    done = subprocess.run([yq, "-o=json", str(path)], capture_output=True, text=True, timeout=60, check=True)
    return cast(dict[str, object], json.loads(done.stdout))


def home(tmp_path: Path, version: str, models: dict[str, object] | None = None) -> Path:
    """A HOME whose agent directory holds this repository's config.yml and MODELS as its models.yml."""
    agent = tmp_path / version / ".omp/agent"
    agent.mkdir(parents=True)
    _ = shutil.copyfile(DOTFILES / "omp/config.yml", agent / "config.yml")
    if models is not None:
        _ = (agent / "models.yml").write_text(json.dumps(models))
    return tmp_path / version


def leaves(value: object, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    if isinstance(value, dict) and value:
        return [leaf for key, item in cast(dict[str, object], value).items() for leaf in leaves(item, (*path, key))]
    return [path]


def test_every_config_key_is_a_setting_of_omp_18_or_omp_19(tmp_path: Path) -> None:
    """omp reads a key it does not know as nothing, silently: `bash.seccompTracking`, which neither 18.18.6 nor 19.9.0
    has, sat in config.yml doing nothing. A key (or the record setting it belongs to) must be a setting of one of
    them."""
    known: set[str] = set()
    for version in BINARIES:
        known |= set(cast(dict[str, object], json.loads(omp(version, home(tmp_path, version), "config", "list", "--json"))))
    unknown = [".".join(path) for path in leaves(yaml(DOTFILES / "omp/config.yml"))
               if not any(".".join(path[:n]) in known for n in range(len(path), 0, -1))]
    assert not unknown, f"omp/config.yml sets keys that neither omp 18 nor omp 19 has: {unknown}"


def test_omp_18_keeps_its_own_stream_timeouts(tmp_path: Path) -> None:
    """At -1 (the default), omp 18 takes a stream's first-event and idle timeouts from PI_STREAM_* and each model's
    own bound, then 300 s. A number in config.yml takes the place of all of them, on both versions."""
    folder = home(tmp_path, "18")
    for key in ("providers.streamIdleTimeoutSeconds", "providers.streamFirstEventTimeoutSeconds"):
        assert omp("18", folder, "config", "get", key).strip() == "-1", key


@pytest.mark.parametrize("version", sorted(BINARIES))
def test_both_astra_windows_are_models_yml_s_on_the_built_in_catalog(tmp_path: Path, version: str) -> None:
    """omp's built-in catalog gives openai's GPT-6.2 Astra and GPT-6.3 Astra a window of its own (1,050,000 on
    18.18.6 and on 19.9.0 with config.yml's extendedContext), which models.yml's modelOverrides replace on both
    versions, with no model discovery."""
    models = yaml(DOTFILES / "omp/models.yml")
    openai = cast(dict[str, object], cast(dict[str, object], models["providers"])["openai"])
    overrides = cast(dict[str, dict[str, object]], openai["modelOverrides"])
    openai |= {"baseUrl": "http://127.0.0.1:9/v1", "apiKey": "no-key"}
    rows = cast(object, json.loads(omp(version, home(tmp_path, version, models), "models", "find", "astra", "--json")))
    rows = cast(list[dict[str, object]], rows if isinstance(rows, list) else cast(dict[str, object], rows).get("models"))
    windows = {row["id"]: row.get("contextWindow") for row in rows if row.get("provider") == "openai" and row.get("id") in ASTRA}
    assert windows == {model: overrides[model]["contextWindow"] for model in ASTRA}, windows
