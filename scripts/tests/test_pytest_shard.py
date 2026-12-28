"""pytest-shard gives every test file to exactly one shard, balanced by seconds, and the shards it gives run every file.

The plan cases run the script on a small test directory and read the files it prints for each shard. The last cases run
pytest on each shard's files, with the pytest_collected_ids plugin the pytest-guarded action loads, and hold the
reports against scripts/pytest-expected-skips, as scripts-tests' last job does: the reports of the shards it gives
pass, and the same reports with one file dropped from a shard fail.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
SCRIPT = SCRIPTS / "pytest-shard"
GUARD = SCRIPTS / "pytest-expected-skips"
PLUGINS = Path(__file__).resolve().parents[2] / ".github/actions/pytest-guarded"

TREE = {
    "test_a.py": "def test_a():\n    pass\n",
    "test_b.py": "def test_b():\n    pass\n",
    "test_c.py": "def test_c():\n    pass\n",
    "test_d.py": "def test_d():\n    pass\n",
    "sub/test_e.py": "def test_e():\n    pass\n",
    "sub/deep/f_test.py": "def test_f():\n    pass\n",
    "helper.py": "X = 1\n",
    "data/test_g.txt": "not a test file\n",
}
TEST_FILES = ["t/sub/deep/f_test.py", "t/sub/test_e.py", "t/test_a.py", "t/test_b.py", "t/test_c.py", "t/test_d.py"]


def write(tmp: Path, files: dict[str, str], weights: object) -> None:
    for name, text in files.items():
        (tmp / "t" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "t" / name).write_text(text, encoding="utf-8")
    (tmp / "weights.json").write_text(json.dumps(weights), encoding="utf-8")


def shard(tmp: Path, index: int | str, count: int | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), "t", "weights.json", str(index), str(count)], cwd=tmp,
                          capture_output=True, text=True)


def plan(tmp: Path, count: int) -> list[list[str]]:
    shards = []
    for index in range(1, count + 1):
        r = shard(tmp, index, count)
        assert r.returncode == 0, r.stderr
        shards.append(r.stdout.splitlines())
    return shards


# A name that is no file (t/test_gone.py) and files the weights do not name (sub/, f_test.py) are both in the tree.
WEIGHTS = {"t/test_a.py": 10, "t/test_b.py": 6, "t/test_c.py": 5, "t/test_d.py": 1, "t/test_gone.py": 2}


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_every_test_file_lands_in_exactly_one_shard(tmp_path, count):
    write(tmp_path, TREE, WEIGHTS)
    shards = plan(tmp_path, count)
    assert sorted(f for s in shards for f in s) == TEST_FILES


def test_the_named_files_go_longest_first_to_the_shard_with_the_fewest_seconds(tmp_path):
    write(tmp_path, {k: v for k, v in TREE.items() if not k.startswith("sub/")}, WEIGHTS)
    # a (10) to 1; b (6) to 2; c (5) to 2, 11; gone (2) to 1, 12; d (1) to 2, 12.
    assert plan(tmp_path, 2) == [["t/test_a.py"], ["t/test_b.py", "t/test_c.py", "t/test_d.py"]]


def test_the_files_the_weights_do_not_name_go_in_path_order_to_the_shard_with_the_fewest_seconds(tmp_path):
    write(tmp_path, {"test_a.py": TREE["test_a.py"], "test_b.py": TREE["test_b.py"], "test_new1.py": "",
                     "test_new2.py": ""}, {"t/test_a.py": 10, "t/test_b.py": 4})
    # Each counts as the median of the weights, 7: test_new1.py to shard 2 (4 seconds, then 11), then test_new2.py to
    # shard 1 (10).
    assert plan(tmp_path, 2) == [["t/test_a.py", "t/test_new2.py"], ["t/test_b.py", "t/test_new1.py"]]


def test_a_new_or_deleted_file_moves_no_named_file(tmp_path):
    write(tmp_path, TREE, WEIGHTS)
    before = {f: i for i, s in enumerate(plan(tmp_path, 3)) for f in s}
    (tmp_path / "t" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    (tmp_path / "t" / "test_b.py").unlink()
    after = {f: i for i, s in enumerate(plan(tmp_path, 3)) for f in s}
    assert {f: after[f] for f in WEIGHTS if f in after} == {f: before[f] for f in WEIGHTS if f in after}
    assert "t/test_new.py" in after and "t/test_b.py" not in after


def test_a_shard_with_no_file_fails(tmp_path):
    write(tmp_path, {"test_a.py": TREE["test_a.py"]}, {})
    r = shard(tmp_path, 2, 2)
    assert (r.returncode, r.stdout) == (1, "")
    assert "FAIL: shard 2 of 2 has no test file under t" in r.stderr
    assert shard(tmp_path, 1, 2).stdout == "t/test_a.py\n"


@pytest.mark.parametrize("index,count", [(0, 2), (3, 2), ("x", 2), (1, 0), (1, "")])
def test_a_shard_that_is_not_one_of_the_shards_is_refused(tmp_path, index, count):
    write(tmp_path, TREE, WEIGHTS)
    r = shard(tmp_path, index, count)
    assert (r.returncode, r.stdout) == (2, "")
    assert r.stderr.startswith("Usage:")


@pytest.mark.parametrize("weights", [[1], {"t/test_a.py": -1}, {"t/test_a.py": True}, {"t/test_a.py": "1"}])
def test_weights_that_are_not_seconds_by_file_are_refused(tmp_path, weights):
    write(tmp_path, TREE, weights)
    r = shard(tmp_path, 1, 2)
    assert (r.returncode, r.stdout) == (1, "")
    assert "is not a JSON object of seconds (a number, 0 or more) by file" in r.stderr


def pytest_report(tmp: Path, report: str, paths: list[str]) -> None:
    path = os.pathsep.join(filter(None, (str(PLUGINS), os.environ.get("PYTHONPATH"))))
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "pytest_collected_ids",
                    "-o", "junit_family=xunit1", f"--junitxml={report}", *paths], cwd=tmp, capture_output=True,
                   text=True, env={**os.environ, "PYTHONPATH": path})


def test_the_weights_are_each_files_seconds_the_mean_over_the_reports_that_name_it(tmp_path):
    files = {"test_slow.py": "import time\n\n\ndef test_one():\n    time.sleep(0.3)\n\n\ndef test_two():\n"
                             "    time.sleep(0.3)\n",
             "test_fast.py": "def test_fast():\n    pass\n",
             "test_skipped.py": "import pytest\n\npytest.skip('module', allow_module_level=True)\n"}
    write(tmp_path, files, {})
    # The second report holds test_fast.py alone: test_slow.py's seconds are its one report's, not halved.
    pytest_report(tmp_path, "one.xml", ["t"])
    pytest_report(tmp_path, "two.xml", ["t/test_fast.py"])
    r = subprocess.run([sys.executable, str(SCRIPT), "--weights", "one.xml", "two.xml"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    weights = json.loads(r.stdout)
    # A module-level skip's record says no file pytest collected a test from.
    assert sorted(weights) == ["t/test_fast.py", "t/test_slow.py"]
    assert 0.6 <= weights["t/test_slow.py"] < 5
    assert weights["t/test_fast.py"] < weights["t/test_slow.py"]


def guard(tmp: Path, reports: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(GUARD), *reports, "t"], cwd=tmp, capture_output=True, text=True,
                          env={**os.environ, "EXPECTED_SKIPS": ""})


# The control of the check scripts-tests' last job makes: each shard runs the files pytest-shard gives it, and the
# guard holds every shard's report. Dropping one file from one shard's list must fail it, or its pass says nothing.
@pytest.mark.parametrize("drop", [None, "t/test_c.py"])
def test_the_shards_it_gives_run_every_file_and_a_dropped_file_fails_the_guard(tmp_path, drop):
    write(tmp_path, TREE, WEIGHTS)
    shards = plan(tmp_path, 3)
    assert drop is None or sum(drop in s for s in shards) == 1
    reports = []
    for index, files in enumerate(shards, 1):
        reports.append(f"report-{index}.xml")
        pytest_report(tmp_path, reports[-1], [f for f in files if f != drop])
    r = guard(tmp_path, reports)
    if drop is None:
        assert r.returncode == 0, r.stdout
        assert "6 collected, 6 ran, 0 skipped, in 6 files, from 3 reports" in r.stdout
    else:
        assert r.returncode == 1
        assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [
            f"FAIL: {drop} ran no test: it collected none, or skipped every one"]
