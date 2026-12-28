"""pytest-shard gives every test file pytest finds to exactly one shard, balanced by seconds, and the shards run them all.

Each case writes a small test directory and lists its test files as a shard job does: pytest's own collection, with the
pytest_collected_ids plugin the pytest-guarded action loads and its --collected-files option. The plan cases run the
script on that list and read the files it prints for each shard. The last cases run each shard as the action does
(pytest on the whole directory, with --only-files set to that shard's files) and hold what the shards found, collected
and reported against `pytest-shard --check` and `pytest-expected-skips --files`, as scripts-tests' last job does: the
shards it gives pass, and the same shards fail with one file dropped from one shard, or with one file's tests
deselected.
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
    "data/test_g.json": "{}\n",
}
TEST_FILES = ["t/sub/deep/f_test.py", "t/sub/test_e.py", "t/test_a.py", "t/test_b.py", "t/test_c.py", "t/test_d.py"]


def write(tmp: Path, files: dict[str, str], weights: object = None) -> None:
    for name, text in files.items():
        (tmp / "t" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "t" / name).write_text(text, encoding="utf-8")
    (tmp / "weights.json").write_text(json.dumps({} if weights is None else weights), encoding="utf-8")


def pytest_run(tmp: Path, *args: str) -> subprocess.CompletedProcess[str]:
    path = os.pathsep.join(filter(None, (str(PLUGINS), os.environ.get("PYTHONPATH"))))
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "pytest_collected_ids",
                           *args], cwd=tmp, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": path})


def discover(tmp: Path) -> list[str]:
    """The test files pytest finds under t, as files.txt, which pytest-shard reads, lists them."""
    (tmp / "files.txt").unlink(missing_ok=True)
    r = pytest_run(tmp, "--collect-only", "--collected-files=files.txt", "t")
    assert r.returncode in (0, 2, 5), r.stdout + r.stderr
    return (tmp / "files.txt").read_text(encoding="utf-8").splitlines()


def shard(tmp: Path, index: int | str, count: int | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), "files.txt", "weights.json", str(index), str(count)], cwd=tmp,
                          capture_output=True, text=True)


def plan(tmp: Path, count: int) -> list[list[str]]:
    shards = []
    for index in range(1, count + 1):
        r = shard(tmp, index, count)
        assert r.returncode == 0, r.stderr
        shards.append(r.stdout.splitlines())
    return shards


def test_the_listed_files_are_those_pytest_collects_a_module_from(tmp_path):
    # A file whose module skips or cannot import is still a test file, and so is a text file pytest's doctest plugin
    # collects (test*.txt); a directory pytest does not walk into (a hidden one) holds none; a link to a directory is
    # walked, as pytest walks it.
    write(tmp_path, {**TREE, "test_skips.py": "import pytest\n\npytest.skip('no', allow_module_level=True)\n",
                     "test_broken.py": "import no_such_module\n", "test_notes.txt": "",
                     ".hidden/test_h.py": TREE["test_a.py"]})
    (tmp_path / "elsewhere").mkdir()
    _ = (tmp_path / "elsewhere" / "test_l.py").write_text("def test_l():\n    pass\n", encoding="utf-8")
    (tmp_path / "t" / "linked").symlink_to("../elsewhere", target_is_directory=True)
    assert discover(tmp_path) == sorted([*TEST_FILES, "t/linked/test_l.py", "t/test_broken.py", "t/test_notes.txt",
                                         "t/test_skips.py"])


# A name that is no file (t/test_gone.py) and files the weights do not name (sub/, f_test.py) are both in the tree.
WEIGHTS = {"t/test_a.py": 10, "t/test_b.py": 6, "t/test_c.py": 5, "t/test_d.py": 1, "t/test_gone.py": 2}


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_every_test_file_lands_in_exactly_one_shard(tmp_path, count):
    write(tmp_path, TREE, WEIGHTS)
    assert discover(tmp_path) == TEST_FILES
    assert sorted(f for s in plan(tmp_path, count) for f in s) == TEST_FILES


def test_the_named_files_go_longest_first_to_the_shard_with_the_fewest_seconds(tmp_path):
    write(tmp_path, {k: v for k, v in TREE.items() if not k.startswith("sub/")}, WEIGHTS)
    _ = discover(tmp_path)
    # a (10) to 1; b (6) to 2; c (5) to 2, 11; gone (2) to 1, 12; d (1) to 2, 12.
    assert plan(tmp_path, 2) == [["t/test_a.py"], ["t/test_b.py", "t/test_c.py", "t/test_d.py"]]


def test_the_files_the_weights_do_not_name_go_in_path_order_to_the_shard_with_the_fewest_seconds(tmp_path):
    write(tmp_path, {"test_a.py": TREE["test_a.py"], "test_b.py": TREE["test_b.py"], "test_new1.py": "",
                     "test_new2.py": ""}, {"t/test_a.py": 10, "t/test_b.py": 4})
    _ = discover(tmp_path)
    # Each counts as the median of the weights, 7: test_new1.py to shard 2 (4 seconds, then 11), then test_new2.py to
    # shard 1 (10).
    assert plan(tmp_path, 2) == [["t/test_a.py", "t/test_new2.py"], ["t/test_b.py", "t/test_new1.py"]]


def test_a_new_or_deleted_file_moves_no_named_file(tmp_path):
    write(tmp_path, TREE, WEIGHTS)
    _ = discover(tmp_path)
    before = {f: i for i, s in enumerate(plan(tmp_path, 3)) for f in s}
    _ = (tmp_path / "t" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    (tmp_path / "t" / "test_b.py").unlink()
    _ = discover(tmp_path)
    after = {f: i for i, s in enumerate(plan(tmp_path, 3)) for f in s}
    assert {f: after[f] for f in WEIGHTS if f in after} == {f: before[f] for f in WEIGHTS if f in after}
    assert "t/test_new.py" in after and "t/test_b.py" not in after


def test_a_shard_with_no_file_fails(tmp_path):
    write(tmp_path, {"test_a.py": TREE["test_a.py"]})
    _ = discover(tmp_path)
    r = shard(tmp_path, 2, 2)
    assert (r.returncode, r.stdout) == (1, "")
    assert "FAIL: shard 2 of 2 has none of the 1 test files files.txt lists" in r.stderr
    assert shard(tmp_path, 1, 2).stdout == "t/test_a.py\n"


def test_a_missing_list_fails(tmp_path):
    write(tmp_path, TREE, WEIGHTS)
    r = shard(tmp_path, 1, 2)
    assert (r.returncode, r.stdout) == (1, "")
    assert r.stderr.startswith("FAIL: [Errno 2] No such file or directory: 'files.txt'")


@pytest.mark.parametrize("index,count", [(0, 2), (3, 2), ("x", 2), (1, 0), (1, "")])
def test_a_shard_that_is_not_one_of_the_shards_is_refused(tmp_path, index, count):
    write(tmp_path, TREE, WEIGHTS)
    _ = discover(tmp_path)
    r = shard(tmp_path, index, count)
    assert (r.returncode, r.stdout) == (2, "")
    assert r.stderr.startswith("Usage:")


@pytest.mark.parametrize("weights", [[1], {"t/test_a.py": -1}, {"t/test_a.py": True}, {"t/test_a.py": "1"}])
def test_weights_that_are_not_seconds_by_file_are_refused(tmp_path, weights):
    write(tmp_path, TREE, weights)
    _ = discover(tmp_path)
    r = shard(tmp_path, 1, 2)
    assert (r.returncode, r.stdout) == (1, "")
    assert "is not a JSON object of seconds (a number, 0 or more) by file" in r.stderr


def test_the_weights_are_each_files_seconds_the_mean_over_the_reports_that_name_it(tmp_path):
    files = {"test_slow.py": "import time\n\n\ndef test_one():\n    time.sleep(0.3)\n\n\ndef test_two():\n"
                             "    time.sleep(0.3)\n",
             "test_fast.py": "def test_fast():\n    pass\n",
             "test_skipped.py": "import pytest\n\npytest.skip('module', allow_module_level=True)\n"}
    write(tmp_path, files)
    # The second report holds test_fast.py alone: test_slow.py's seconds are its one report's, not halved.
    _ = pytest_run(tmp_path, "-o", "junit_family=xunit1", "--junitxml=one.xml", "t")
    _ = pytest_run(tmp_path, "-o", "junit_family=xunit1", "--junitxml=two.xml", "t/test_fast.py")
    r = subprocess.run([sys.executable, str(SCRIPT), "--weights", "one.xml", "two.xml"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    weights = json.loads(r.stdout)
    # A module-level skip's record says no file pytest collected a test from.
    assert sorted(weights) == ["t/test_fast.py", "t/test_slow.py"]
    assert 0.6 <= weights["t/test_slow.py"] < 5
    assert weights["t/test_fast.py"] < weights["t/test_slow.py"]


def run_shards(tmp: Path, count: int, drop: str | None = None, deselect: str | None = None) -> Path:
    """Run COUNT shards of t as the pytest-guarded action does, into tmp/shards: DROP left out of its shard's files,
    and DESELECT's tests deselected after collection."""
    out = tmp / "shards"
    out.mkdir()
    for index in range(1, count + 1):
        found, ran = out / f"found-{index}-of-{count}.txt", out / f"ran-{index}-of-{count}.txt"
        r = pytest_run(tmp, "--collect-only", f"--collected-files={found}", "t")
        assert r.returncode in (0, 2), r.stdout + r.stderr
        r = subprocess.run([sys.executable, str(SCRIPT), str(found), "weights.json", str(index), str(count)], cwd=tmp,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        mine = [f for f in r.stdout.splitlines() if f != drop]
        _ = (tmp / "mine.txt").write_text("".join(f"{f}\n" for f in mine), encoding="utf-8")
        r = pytest_run(tmp, "-o", "junit_family=xunit1", f"--junitxml={out}/pytest-junit-{index}-of-{count}.xml",
                       "--only-files=mine.txt", f"--collected-files={ran}",
                       *([f"--deselect={deselect}::"] if deselect else []), "t")
        assert r.returncode == 0, r.stdout + r.stderr
        assert ran.read_text(encoding="utf-8").splitlines() == sorted(mine)
    return out


def check(out: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), "--check", str(out)], capture_output=True, text=True)


def guard(tmp: Path, out: Path) -> subprocess.CompletedProcess[str]:
    """The guard as scripts-tests' last job runs it: over pytest's own list of test files."""
    return subprocess.run([sys.executable, str(GUARD), "--files", str(sorted(out.glob("found-1-of-*.txt"))[0]),
                           *map(str, sorted(out.glob("pytest-junit-*.xml"))), "t"],
                          cwd=tmp, capture_output=True, text=True, env={**os.environ, "EXPECTED_SKIPS": ""})


# A test file behind a link to a directory outside t (Path.rglob does not follow one), files pytest finds under two paths
# (a link to a directory inside t: pytest collects both), a doctest text file, a file whose path holds `::` (pytest reads
# such a path argument as a node id), and a file a conftest collects (a pytest.File that is no Python module).
JSON_CONFTEST = """import pytest


class JsonFile(pytest.File):
    def collect(self):
        yield JsonItem.from_parent(self, name="case")


class JsonItem(pytest.Item):
    def runtest(self):
        pass


def pytest_collect_file(file_path, parent):
    if file_path.suffix == ".json" and file_path.name.startswith("test_"):
        return JsonFile.from_parent(parent, path=file_path)
"""
CONTROL_TREE = {**TREE, "test_notes.txt": ">>> 1 + 1\n2\n", "a::b/test_colon.py": "def test_colon():\n    pass\n",
                "conftest.py": JSON_CONFTEST}
CONTROL_FILES = sorted([*TEST_FILES, "t/a::b/test_colon.py", "t/alias/deep/f_test.py", "t/alias/test_e.py",
                        "t/data/test_g.json", "t/linked/test_l.py", "t/test_notes.txt"])


def write_control(tmp: Path) -> None:
    write(tmp, CONTROL_TREE, WEIGHTS)
    (tmp / "elsewhere").mkdir()
    _ = (tmp / "elsewhere" / "test_l.py").write_text("def test_l():\n    pass\n", encoding="utf-8")
    (tmp / "t" / "linked").symlink_to("../elsewhere", target_is_directory=True)
    (tmp / "t" / "alias").symlink_to("sub", target_is_directory=True)


# The control of the checks scripts-tests' last job makes: dropping any one file from one shard must fail them, and so
# must deselecting a file's tests after collection, or their pass says nothing.
@pytest.mark.parametrize("drop", [None, *CONTROL_FILES])
def test_the_shards_it_gives_run_every_file_and_a_dropped_file_fails_the_check(tmp_path, drop):
    write_control(tmp_path)
    assert discover(tmp_path) == CONTROL_FILES
    out = run_shards(tmp_path, 3, drop)
    r = check(out)
    if drop is None:
        assert r.returncode == 0, r.stdout
        assert sorted(f for n in (1, 2, 3) for f in (out / f"ran-{n}-of-3.txt").read_text().split()) == CONTROL_FILES
        assert r.stdout.splitlines() == [
            f"shard {n} of 3 collected {len((out / f'ran-{n}-of-3.txt').read_text().split())} of the 12 test files"
            for n in (1, 2, 3)]
        g = guard(tmp_path, out)
        assert g.returncode == 0, g.stdout
        assert "12 collected, 12 ran, 0 skipped, in 12 files, from 3 reports" in g.stdout
    else:
        assert r.returncode == 1
        assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [
            f"FAIL: {drop} is a test file pytest found, and no shard collected it"]


@pytest.mark.parametrize("deselect", CONTROL_FILES)
def test_a_file_whose_tests_a_shard_collects_and_then_deselects_fails_the_guard(tmp_path, deselect):
    write_control(tmp_path)
    out = run_shards(tmp_path, 3, deselect=deselect)
    assert check(out).returncode == 0
    g = guard(tmp_path, out)
    assert g.returncode == 1
    assert [line for line in g.stdout.splitlines() if line.startswith("FAIL")] == [
        f"FAIL: {deselect} ran no test: it collected none, or skipped every one"]


# A test file pytest does not find (a conftest's collect_ignore) is in no shard and fails no check of pytest's list; the
# guard's own walk still expects it, as the serial job's guard did.
def test_a_test_file_pytest_ignores_fails_the_guard(tmp_path):
    write_control(tmp_path)
    _ = (tmp_path / "t" / "test_ignored.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
    with (tmp_path / "t" / "conftest.py").open("a", encoding="utf-8") as conftest:
        _ = conftest.write("\ncollect_ignore = ['test_ignored.py']\n")
    out = run_shards(tmp_path, 3)
    assert check(out).returncode == 0
    g = guard(tmp_path, out)
    assert g.returncode == 1
    assert [line for line in g.stdout.splitlines() if line.startswith("FAIL")] == [
        "FAIL: t/test_ignored.py ran no test: it collected none, or skipped every one"]


def test_a_shard_runs_a_file_whose_path_holds_a_node_id_separator(tmp_path):
    write(tmp_path, {"a::b/test_colon.py": "def test_colon():\n    pass\n"})
    out = run_shards(tmp_path, 1)
    assert (out / "ran-1-of-1.txt").read_text(encoding="utf-8") == "t/a::b/test_colon.py\n"
    assert 'name="test_colon"' in (out / "pytest-junit-1-of-1.xml").read_text(encoding="utf-8")


def shards_of(tmp: Path, files: dict[str, str]) -> Path:
    out = tmp / "shards"
    out.mkdir()
    for name, text in files.items():
        _ = (out / name).write_text(text, encoding="utf-8")
    return out


GOOD = {"found-1-of-2.txt": "t/a.py\nt/b.py\n", "found-2-of-2.txt": "t/a.py\nt/b.py\n", "ran-1-of-2.txt": "t/a.py\n",
        "ran-2-of-2.txt": "t/b.py\n", "pytest-junit-1-of-2.xml": "", "pytest-junit-2-of-2.xml": ""}


@pytest.mark.parametrize("change,fails", [
    ({}, []),
    ({"ran-2-of-2.txt": None}, ["FAIL: shard 2 of 2 left no ran-2-of-2.txt"]),
    ({"pytest-junit-1-of-2.xml": None}, ["FAIL: shard 1 of 2 left no pytest-junit-1-of-2.xml"]),
    ({"found-3-of-2.txt": ""}, ["FAIL: found-3-of-2.txt is of no shard from 1 to 2"]),
    ({"ran-1-of-3.txt": ""}, ["FAIL: cannot tell the shards: the shard files in {out} name 2 shard counts (2, 3)"]),
    ({"found-2-of-2.txt": "t/a.py\n"}, ["FAIL: shard 2 of 2 found other test files than shard 1 did"]),
    ({"ran-2-of-2.txt": "t/a.py\nt/b.py\n"}, ["FAIL: t/a.py was collected in shards 1, 2"]),
    ({"ran-2-of-2.txt": "t/b.py\nt/c.py\n"}, ["FAIL: shard 2 collected t/c.py, which pytest did not find"]),
])
def test_the_check_fails_on_each_fault_of_the_shards_files(tmp_path, change, fails):
    files = {k: v for k, v in {**GOOD, **change}.items() if v is not None}
    out = shards_of(tmp_path, files)
    r = check(out)
    assert r.returncode == (1 if fails else 0)
    assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [f.format(out=out) for f in fails]


def test_the_check_fails_on_no_shard_files(tmp_path):
    r = check(shards_of(tmp_path, {}))
    assert r.returncode == 1
    assert r.stdout.startswith("FAIL: cannot tell the shards:")
    r = check(tmp_path / "missing")
    assert r.returncode == 1
    assert r.stdout.startswith("FAIL: cannot tell the shards:")
