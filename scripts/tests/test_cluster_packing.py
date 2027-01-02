"""cluster-packing reads Kubernetes quantities and shares them out by node class.

The packing reading is half of the build-farm target in the speed log.
The scripts that used to take it lived in /tmp, were lost in the 2026-11-04 18:05:53Z reset and
were in no repository, so three ticks in a row reported the measurement as unmeasured with no
way to restore it. This file exists so the arithmetic that target rests on is checked.

The quantity suffixes are the error-prone part: Ki/Mi/Gi/Ti are powers of 1024 and K/M/G/T are
powers of 1000, a bare number is bytes, and a cpu value ending in `m` is millicores. The default
contexts come from CLUSTER_PACKING_CONTEXTS: the caller's, else an overlay env.sh fixture under a
scratch DOTFILES_DIR.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "cluster-packing"


def load():
    spec = importlib.util.spec_from_loader(
        "cluster_packing",
        importlib.machinery.SourceFileLoader("cluster_packing", str(SCRIPT)),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = load()


@pytest.mark.parametrize("value,cores", [
    ("8", 8.0), ("500m", 0.5), ("1500m", 1.5), ("0", 0.0), (None, 0.0), ("", 0.0),
])
def test_cpu_quantities(value, cores):
    assert mod.cpu(value) == cores


@pytest.mark.parametrize("value,gib", [
    ("1Gi", 1.0),
    ("1024Mi", 1.0),
    ("1048576Ki", 1.0),
    ("1Ti", 1024.0),
    (None, 0.0),
    ("", 0.0),
])
def test_binary_memory_quantities(value, gib):
    assert mod.mem_gib(value) == pytest.approx(gib)


def test_decimal_memory_suffixes_are_powers_of_a_thousand():
    """A node's capacity often comes back as a decimal quantity; 1G is not 1Gi."""
    assert mod.mem_gib("1G") == pytest.approx(1e9 / 1024**3)
    assert mod.mem_gib("1G") < mod.mem_gib("1Gi")


def test_a_bare_memory_number_is_bytes():
    assert mod.mem_gib(str(1024**3)) == pytest.approx(1.0)


def test_share_is_a_percentage_and_never_divides_by_zero():
    assert mod.share(1, 2).strip() == "50.0%"
    assert mod.share(0, 0).strip() == "-"


def test_a_pending_pod_raises_demand_without_raising_capacity(monkeypatch):
    """A pod on no node is counted apart: a full class with pods waiting is not a full class."""
    nodes = {"items": [{
        "metadata": {"name": "n1", "labels": {"node.kubernetes.io/instance-type": "c4d-standard-8"}},
        "status": {"capacity": {"cpu": "8", "memory": "32Gi"}},
    }]}
    pods = {"items": [
        {"spec": {"nodeName": "n1", "containers": [{"resources": {"requests": {"cpu": "2", "memory": "4Gi"}}}]},
         "status": {"phase": "Running"}},
        {"spec": {"containers": [{"resources": {"requests": {"cpu": "6", "memory": "8Gi"}}}]},
         "status": {"phase": "Pending"}},
        {"spec": {"nodeName": "n1", "containers": [{"resources": {"requests": {"cpu": "4"}}}]},
         "status": {"phase": "Succeeded"}},
    ]}
    monkeypatch.setattr(mod, "read", lambda context, kind: nodes if kind == "nodes" else pods)
    reading = mod.measure("ctx")
    row = reading["classes"]["c4d-standard-8"]
    assert (row["nodes"], row["pods"]) == (1, 1)
    assert row["cpu_capacity"] == 8.0
    assert row["cpu_requested"] == 2.0, "a finished pod asks for nothing and a pending one is not here"
    assert reading["pending"] == {"pods": 1, "cpu_requested": 6.0, "mem_requested": 8.0}


CONTEXTS = ("gke_example-project_us-west1_alpha", "gke_example-project_us-central1_beta",
            "gke_example-project_us-west1-b_gamma")


def overlay(monkeypatch, tmp_path, env_sh):
    """DOTFILES_DIR names a scratch checkout whose overlay env.sh is env_sh (none when None), and the
    caller sets no CLUSTER_PACKING_CONTEXTS."""
    if env_sh is not None:
        env = tmp_path / ".secrets" / "dotfiles" / "env.sh"
        env.parent.mkdir(parents=True)
        env.write_text(env_sh, encoding="utf-8")
    monkeypatch.setenv("DOTFILES_DIR", str(tmp_path))
    monkeypatch.delenv("CLUSTER_PACKING_CONTEXTS", raising=False)


def asking(monkeypatch):
    asked = []

    def read(context, kind):
        asked.append((context, kind))
        return {"items": []}

    monkeypatch.setattr(mod, "read", read)
    return asked


def test_with_no_context_it_reads_each_context_the_overlay_names(monkeypatch, capsys, tmp_path):
    overlay(monkeypatch, tmp_path, f'CLUSTER_PACKING_CONTEXTS="{" ".join(CONTEXTS)}"\n')
    asked = asking(monkeypatch)
    assert mod.main([]) == 0
    capsys.readouterr()
    assert asked == [(context, kind) for context in CONTEXTS for kind in ("nodes", "pods")]


def test_the_callers_contexts_win_over_the_overlay_and_a_context_flag_over_both(monkeypatch, capsys, tmp_path):
    overlay(monkeypatch, tmp_path, f'CLUSTER_PACKING_CONTEXTS="{" ".join(CONTEXTS)}"\n')
    monkeypatch.setenv("CLUSTER_PACKING_CONTEXTS", "caller-a caller-b")
    asked = asking(monkeypatch)
    assert mod.main([]) == 0
    assert [context for context, _ in asked] == ["caller-a", "caller-a", "caller-b", "caller-b"]
    asked.clear()
    assert mod.main(["--context", "flag"]) == 0
    capsys.readouterr()
    assert asked == [("flag", "nodes"), ("flag", "pods")]


def test_without_the_overlay_it_reads_nothing_and_names_it(monkeypatch, capfd, tmp_path):
    overlay(monkeypatch, tmp_path, None)
    asked = asking(monkeypatch)
    assert mod.main([]) == 1
    assert asked == []
    err = capfd.readouterr().err
    assert ("cluster-packing: no --context was given, and CLUSTER_PACKING_CONTEXTS, the clusters it reads by default,"
            f" comes from the private overlay at {tmp_path}/.secrets/dotfiles") in err
