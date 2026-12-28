"""pytest-expected-skips fails a run that ran less than it should, on reports pytest itself writes.

Each case writes a small test directory, runs pytest on it (the interpreter running this file, with the pytest it
imports, and the pytest_collected_ids plugin the pytest-guarded action loads) to get a real junit report, and runs the
script on that report with a skip list. A report written by hand would show only what its author believed the report
holds.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pytest-expected-skips"
PLUGINS = Path(__file__).resolve().parents[2] / ".github/actions/pytest-guarded"

SUITE = {
    "test_a.py": "import unittest\n\n\nclass A(unittest.TestCase):\n    def test_runs(self):\n        pass\n\n"
                 "    @unittest.skip('needs a thing')\n    def test_skips(self):\n        pass\n",
    "test_b.py": "import pytest\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_p(n):\n    pytest.skip('needs n')\n\n\n"
                 "def test_runs():\n    pass\n\n\n@pytest.mark.xfail(strict=True)\ndef test_expected_failure():\n"
                 "    assert False\n",
    "sub/test_c.py": "def test_runs():\n    pass\n",
}
LISTED = "# A reason:\nt/test_a.py::A::test_skips\n# Another reason:\nt/test_b.py::test_p\n"


def run(tmp: Path, files: dict[str, str], listed: str, *pytest_args: str,
        ids: bool = True) -> subprocess.CompletedProcess[str]:
    for name, text in files.items():
        (tmp / "t" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "t" / name).write_text(text, encoding="utf-8")
    plugin = ("-p", "pytest_collected_ids") if ids else ()
    path = os.pathsep.join(filter(None, (str(PLUGINS), os.environ.get("PYTHONPATH"))))
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *plugin, "-o", "junit_family=xunit1",
                    "--junitxml=report.xml", "t", *pytest_args], cwd=tmp, capture_output=True, text=True,
                   env={**os.environ, "PYTHONPATH": path})
    return subprocess.run([sys.executable, str(SCRIPT), "report.xml", "t"], cwd=tmp, capture_output=True, text=True,
                          env={**os.environ, "EXPECTED_SKIPS": listed})


def test_a_run_that_ran_what_it_should_passes(tmp_path):
    r = run(tmp_path, SUITE, LISTED)
    assert r.returncode == 0, r.stdout
    assert "    1 ran  t/sub/test_c.py" in r.stdout.splitlines()
    assert "    2 ran  t/test_b.py" in r.stdout.splitlines()  # test_runs, and the expected failure
    assert "7 collected, 4 ran, 3 skipped, in 3 files" in r.stdout


def test_a_skip_the_list_does_not_name_fails(tmp_path):
    r = run(tmp_path, SUITE, "# A reason:\nt/test_a.py::A::test_skips\n")
    assert r.returncode == 1
    assert "FAIL: t/test_b.py::test_p[1] skipped, and the skip list does not name it: needs n" in r.stdout


def test_a_listed_test_that_ran_fails(tmp_path):
    r = run(tmp_path, SUITE, LISTED + "t/test_a.py::A\n")
    assert r.returncode == 1
    assert "FAIL: t/test_a.py::A::test_runs ran, and the skip list names it (t/test_a.py::A)" in r.stdout


def test_an_entry_that_names_no_skip_fails(tmp_path):
    r = run(tmp_path, SUITE, LISTED + "t/test_a.py::A::test_renamed\n")
    assert r.returncode == 1
    assert "FAIL: the skip list names t/test_a.py::A::test_renamed, which did not skip" in r.stdout


@pytest.mark.parametrize("files,args,named", [
    ({**SUITE, "test_empty.py": "x = 1\n"}, (), "t/test_empty.py"),
    (SUITE, ("--ignore=t/sub/test_c.py",), "t/sub/test_c.py"),
    (SUITE, ("-k", "no_test_has_this_name"), "t/test_a.py"),
    ({**SUITE, "late_test.py": "import pytest\n\n\ndef test_y():\n    pytest.skip('late')\n"}, (), "t/late_test.py"),
    # A file pytest could not collect: its record stands for the file, and no test of it ran. The run stops there, so
    # every other file is reported too.
    ({**SUITE, "test_broken.py": "import no_such_module\n\n\ndef test_x():\n    pass\n"}, (), "t/test_broken.py"),
])
def test_a_file_that_ran_no_test_fails(tmp_path, files, args, named):
    r = run(tmp_path, files, LISTED, *args)
    assert r.returncode == 1
    assert f"    0 ran  {named}" in r.stdout.splitlines(), r.stdout
    assert f"FAIL: {named} ran no test: it collected none, or skipped every one" in r.stdout


NEEDS = {"test_needs.py": "import pytest\n\npytestmark = pytest.mark.skip(reason='needs a resource')\n\n\n"
                          "def test_one():\n    pass\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_two(n):\n"
                          "    pass\n"}
WHOLE = "# A resource the run lacks:\nt/test_needs.py\n"


MODULE_SKIP = "import pytest\n\npytest.skip('needs a resource', allow_module_level=True)\n\n\ndef test_one():\n    pass\n"


@pytest.mark.parametrize("needs,listed,ran_none,counts", [
    (NEEDS, WHOLE, "t/test_needs.py", "10 collected, 4 ran, 6 skipped, in 4 files"),
    # A module-level skip: pytest collects no test from the file, and its report holds the module's own record, which
    # carries no node id. The second case gives that record a file whose path holds `::`, which pytest's class name
    # for it leaves out.
    ({"test_needs.py": MODULE_SKIP}, WHOLE, "t/test_needs.py", "8 collected, 4 ran, 4 skipped, in 4 files"),
    ({"d::x/test_needs.py": MODULE_SKIP}, "# A resource the run lacks:\nt/d::x/test_needs.py\n", "t/d::x/test_needs.py",
     "8 collected, 4 ran, 4 skipped, in 4 files"),
])
def test_a_file_the_list_names_whole_may_skip_every_test(tmp_path, needs, listed, ran_none, counts):
    r = run(tmp_path, {**SUITE, **needs}, LISTED + listed)
    assert r.returncode == 0, r.stdout
    assert f"    0 ran  {ran_none}" in r.stdout.splitlines()
    assert counts in r.stdout


RAN_NONE = "ran no test: it collected none, or skipped every one"


def test_a_listed_file_that_could_not_be_collected_ran_nothing(tmp_path):
    # The record pytest writes for the file names no test, so nothing the list names ran.
    files = {**SUITE, "test_needs.py": "import no_such_module\n\n\ndef test_x():\n    pass\n"}
    r = run(tmp_path, files, LISTED + WHOLE)
    assert r.returncode == 1
    assert "    0 ran  t/test_needs.py" in r.stdout.splitlines(), r.stdout
    assert f"FAIL: t/test_needs.py {RAN_NONE}" in r.stdout
    assert "FAIL: the skip list names t/test_needs.py, which did not skip" in r.stdout
    assert "ran, and the skip list names it" not in r.stdout


# pytest writes a record for the class itself, which carries no test: the class's entry names it, with any class
# around it, and the file's own tests count as they ran.
@pytest.mark.parametrize("classes,entry", [
    ("class TestA:\n    def test_one(self):\n        pass\n", "t/test_gen.py::TestA"),
    ("class TestOuter:\n    class TestInner:\n        def test_one(self):\n            pass\n",
     "t/test_gen.py::TestOuter::TestInner"),
    ("class TestOuter:\n    class TestMiddle:\n        class TestInner:\n            def test_one(self):\n"
     "                pass\n", "t/test_gen.py::TestOuter::TestMiddle::TestInner"),
])
def test_a_class_whose_collection_a_hook_skipped_is_named_by_its_entry(tmp_path, classes, entry):
    files = {**SUITE, "test_gen.py": "import pytest\n\n\ndef pytest_generate_tests(metafunc):\n"
                                     "    if metafunc.cls is not None:\n        pytest.skip('generated')\n\n\n"
                                     + classes + "\n\ndef test_runs():\n    pass\n"}
    r = run(tmp_path, files, LISTED + f"# A hook skips the class:\n{entry}\n")
    assert r.returncode == 0, r.stdout
    assert "    1 ran  t/test_gen.py" in r.stdout.splitlines(), r.stdout


ELSEWHERE = "import pytest\n\n\ndef test_y():\n    pytest.skip('elsewhere')\n"
REAL = ("import pytest\n\n\ndef test_ok():\n    pass\n\n\n@pytest.mark.parametrize('q', ['p/test_shadow.py[evil'])\n"
        "def test_x(q):\n    pytest.skip('shadowed')\n")
SHADOW = "# A shadow:\nt/test_real.py::test_x[p/test_shadow.py\n"


# A whole-file entry lets a file run no test only when the report gives that very file a skip, and it names no other
# test. Each case is a skip elsewhere that once met such an entry: under a path that only starts with the file's
# path (a directory `test_needs.py[x]` or `test_needs.py::x`); in another file whose test id the entry spells out, with
# the listed file empty or skipping a test of its own; or in a test imported from the listed file into another module,
# which junit files under the listed file. Each case checks the failures that matter, not every line.
@pytest.mark.parametrize("files,listed,args,failures", [
    ({"test_needs.py": "x = 1\n"}, LISTED + WHOLE, (),
     [f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_needs.py": "x = 1\n", "test_needs.py[x]/test_other.py": ELSEWHERE}, LISTED + WHOLE, (),
     ["FAIL: t/test_needs.py[x]/test_other.py::test_y skipped, and the skip list does not name it: elsewhere",
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_needs.py": "x = 1\n", "test_needs.py::x/other_test.py": ELSEWHERE}, LISTED + WHOLE, (),
     ["FAIL: t/test_needs.py::x/other_test.py::test_y skipped, and the skip list does not name it: elsewhere",
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_real.py": REAL, "test_real.py::test_x[p/test_shadow.py": "x = 1\n"}, LISTED + SHADOW, (),
     [f"FAIL: t/test_real.py::test_x[p/test_shadow.py {RAN_NONE}"]),
    ({"test_real.py": REAL, "test_real.py::test_x[p/test_shadow.py": ELSEWHERE}, LISTED + SHADOW, (),
     ["FAIL: t/test_real.py::test_x[p/test_shadow.py[evil] skipped, and the skip list does not name it: shadowed"]),
    ({**NEEDS, "test_outside.py": "import pytest\nimport test_needs\n\n"
                                  "test_imported = pytest.mark.skip(reason='outside')(test_needs.test_one)\n\n\n"
                                  "def test_runs():\n    pass\n"},
     LISTED + WHOLE, ("--ignore=t/test_needs.py",),
     ["FAIL: t/test_outside.py::test_imported skipped, and the skip list does not name it: outside",
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
])
def test_a_whole_file_entry_needs_a_skip_of_that_very_file(tmp_path, files, listed, args, failures):
    r = run(tmp_path, {**SUITE, **files}, listed, *args)
    assert r.returncode == 1
    fails = [line for line in r.stdout.splitlines() if line.startswith("FAIL")]
    assert set(failures) <= set(fails), fails


def test_a_test_counts_for_the_file_pytest_collected_it_from(tmp_path):
    files = {**SUITE, "test_base.py": "class Mixin:\n    def test_m(self):\n        pass\n",
             "test_child.py": "import unittest\n\nfrom test_base import Mixin\n\n\nclass C(Mixin, unittest.TestCase):\n"
                              "    pass\n"}
    r = run(tmp_path, files, LISTED)
    assert r.returncode == 1
    assert {"    0 ran  t/test_base.py", "    1 ran  t/test_child.py"} <= set(r.stdout.splitlines()), r.stdout
    assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [f"FAIL: t/test_base.py {RAN_NONE}"]


# Without the plugin no record says where pytest collected its test, whatever the run holds: a skip of a test, which
# junit gives the message of a module's own skip but a `type` of its own, or an error raised setting a test up.
@pytest.mark.parametrize("files,listed", [
    (SUITE, LISTED),
    ({"test_needs.py": "import pytest\n\n\ndef test_one():\n    pytest.skip('collection skipped')\n"}, WHOLE),
    ({"test_needs.py": "import pytest\n\n\n@pytest.fixture\ndef broken():\n    raise RuntimeError('setup')\n\n\n"
                       "def test_one(broken):\n    pass\n"}, WHOLE),
])
def test_a_report_that_does_not_say_where_tests_were_collected_is_no_pass(tmp_path, files, listed):
    r = run(tmp_path, files, listed, ids=False)
    assert r.returncode == 1
    assert r.stdout.startswith("FAIL: cannot tell where pytest collected t."), r.stdout
    assert r.stdout.strip().endswith(": the report has no collected-path for it (run pytest with -p pytest_collected_ids)")


def test_an_entry_with_a_parameter_id_names_that_parameter_only(tmp_path):
    files = {**SUITE, "test_p.py": "import pytest\n\n\n@pytest.mark.parametrize('v', ['okay', 'okay]::unlisted'])\n"
                                   "def test_case(v):\n    pytest.skip('param')\n\n\ndef test_runs():\n    pass\n"}
    r = run(tmp_path, files, LISTED + "# One parameter:\nt/test_p.py::test_case[okay]\n")
    assert r.returncode == 1
    assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [
        "FAIL: t/test_p.py::test_case[okay]::unlisted] skipped, and the skip list does not name it: param"]


def test_a_bracket_in_a_files_own_path_is_part_of_its_name(tmp_path):
    files = {**SUITE, "v[2]/test_q.py": "import pytest\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_case(n):\n"
                                        "    pytest.skip('both')\n\n\ndef test_runs():\n    pass\n"}
    r = run(tmp_path, files, LISTED + "# Both parameters:\nt/v[2]/test_q.py::test_case\n")
    assert r.returncode == 0, r.stdout
    assert "    1 ran  t/v[2]/test_q.py" in r.stdout.splitlines()


# The control: another file that skips every test still fails beside the whole-file entry. Listed test by test, its
# skip passes every check but the file's own, so the file's check is the one that must catch it.
@pytest.mark.parametrize("listed,failures", [
    (LISTED + WHOLE, ["FAIL: t/sub/test_c.py::test_runs skipped, and the skip list does not name it: planted",
                      "FAIL: t/sub/test_c.py ran no test: it collected none, or skipped every one"]),
    (LISTED + WHOLE + "# Planted:\nt/sub/test_c.py::test_runs\n",
     ["FAIL: t/sub/test_c.py ran no test: it collected none, or skipped every one"]),
])
def test_only_a_whole_file_entry_lets_a_file_skip_every_test(tmp_path, listed, failures):
    planted = {**SUITE, **NEEDS, "sub/test_c.py": "import pytest\n\n\ndef test_runs():\n    pytest.skip('planted')\n"}
    r = run(tmp_path, planted, listed)
    assert r.returncode == 1
    assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == failures


def test_no_report_is_no_pass(tmp_path):
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    r = subprocess.run([sys.executable, str(SCRIPT), "report.xml", "t"], cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, "EXPECTED_SKIPS": LISTED})
    assert r.returncode == 1
    assert "FAIL: cannot tell what ran: 1 test files under t, and the report report.xml is missing" in r.stdout


def test_an_entry_under_no_reason_is_refused(tmp_path):
    r = run(tmp_path, SUITE, "t/test_a.py::A::test_skips\n")
    assert (r.returncode, r.stdout.strip()) == (1, "FAIL: the skip list names t/test_a.py::A::test_skips under no reason")


# Shards: each runs some of the files into a report of its own, and the guard holds the reports together as one run's.
def run_shards(tmp: Path, files: dict[str, str], listed: str, shards: list[list[str]],
               missing: int | None = None) -> subprocess.CompletedProcess[str]:
    for name, text in files.items():
        (tmp / "t" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "t" / name).write_text(text, encoding="utf-8")
    path = os.pathsep.join(filter(None, (str(PLUGINS), os.environ.get("PYTHONPATH"))))
    reports = [f"report-{i}.xml" for i in range(1, len(shards) + 1)]
    for report, shard in zip(reports, shards):
        if report != f"report-{missing}.xml":
            subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "pytest_collected_ids",
                            "-o", "junit_family=xunit1", f"--junitxml={report}", *shard], cwd=tmp, capture_output=True,
                           text=True, env={**os.environ, "PYTHONPATH": path})
    return subprocess.run([sys.executable, str(SCRIPT), *reports, "t"], cwd=tmp, capture_output=True, text=True,
                          env={**os.environ, "EXPECTED_SKIPS": listed})


def fails(r: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in r.stdout.splitlines() if line.startswith("FAIL")]


def test_the_shards_that_ran_every_file_once_pass_together(tmp_path):
    # Each shard's report holds a listed skip of its own, and neither holds the other's file.
    r = run_shards(tmp_path, SUITE, LISTED, [["t/test_a.py"], ["t/test_b.py", "t/sub/test_c.py"]])
    assert r.returncode == 0, r.stdout
    assert "7 collected, 4 ran, 3 skipped, in 3 files, from 2 reports" in r.stdout


def test_a_file_no_shard_ran_fails(tmp_path):
    r = run_shards(tmp_path, SUITE, LISTED, [["t/test_a.py"], ["t/test_b.py"]])
    assert r.returncode == 1
    assert fails(r) == [f"FAIL: t/sub/test_c.py {RAN_NONE}"]


def test_a_test_two_shards_ran_fails(tmp_path):
    r = run_shards(tmp_path, SUITE, LISTED, [["t/test_a.py", "t/sub/test_c.py"], ["t/test_b.py", "t/sub/test_c.py"]])
    assert r.returncode == 1
    assert fails(r) == ["FAIL: t/sub/test_c.py::test_runs is in 2 reports: the shards that wrote them overlap"]


def test_a_missing_shard_report_is_no_pass(tmp_path):
    r = run_shards(tmp_path, SUITE, LISTED, [["t/test_a.py"], ["t/test_b.py", "t/sub/test_c.py"]], missing=2)
    assert r.returncode == 1
    assert fails(r) == ["FAIL: cannot tell what ran: 3 test files under t, and the report report-1.xml is there, "
                        "the report report-2.xml is missing"]


# With --files, the guard also expects to run the files the list names (pytest's own list, in scripts-tests): a doctest
# text file it names is held to a test that ran like any other, and a .py file of its walk that pytest left out is still
# expected.
def guard_files(tmp: Path, names: list[str] | None, listed: str = LISTED) -> subprocess.CompletedProcess[str]:
    if names is not None:
        _ = (tmp / "files.txt").write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), "--files", "files.txt", "report.xml", "t"], cwd=tmp,
                          capture_output=True, text=True, env={**os.environ, "EXPECTED_SKIPS": listed})


NOTES = {**SUITE, "test_notes.txt": ">>> 1 + 1\n2\n"}
FOUND = ["t/sub/test_c.py", "t/test_a.py", "t/test_b.py", "t/test_notes.txt"]


def test_the_files_a_list_names_are_the_files_it_expects_to_run(tmp_path):
    assert run(tmp_path, NOTES, LISTED).returncode == 0
    r = guard_files(tmp_path, FOUND)
    assert r.returncode == 0, r.stdout
    assert "    1 ran  t/test_notes.txt" in r.stdout.splitlines()
    assert "8 collected, 5 ran, 3 skipped, in 4 files" in r.stdout


def test_a_file_the_list_names_that_ran_no_test_fails(tmp_path):
    assert run(tmp_path, NOTES, LISTED, "--deselect=t/test_notes.txt::").returncode == 0
    r = guard_files(tmp_path, FOUND)
    assert r.returncode == 1
    assert fails(r) == [f"FAIL: t/test_notes.txt {RAN_NONE}"]


@pytest.mark.parametrize("files,args", [
    ({**NOTES, "conftest.py": "collect_ignore = ['sub/test_c.py']\n"}, ()),
    (NOTES, ("--ignore=t/sub/test_c.py",)),
])
def test_a_file_the_walk_finds_and_pytest_left_out_is_still_expected(tmp_path, files, args):
    assert run(tmp_path, files, LISTED, *args).returncode == 1
    r = guard_files(tmp_path, [f for f in FOUND if f != "t/sub/test_c.py"])
    assert r.returncode == 1
    assert fails(r) == [f"FAIL: t/sub/test_c.py {RAN_NONE}"]


@pytest.mark.parametrize("names", [None, []])
def test_a_list_that_cannot_be_read_or_names_no_file_is_no_pass(tmp_path, names):
    assert run(tmp_path, NOTES, LISTED).returncode == 0
    r = guard_files(tmp_path, names)
    assert r.returncode == 1
    assert fails(r) == ["FAIL: cannot tell what ran: 0 test files under t and listed in files.txt, and the report "
                        + "report.xml is there"]


def collected_files(tmp: Path) -> list[str]:
    """pytest's own list of the test files under t, written to files.txt as scripts-tests' shards write it."""
    path = os.pathsep.join(filter(None, (str(PLUGINS), os.environ.get("PYTHONPATH"))))
    _ = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "pytest_collected_ids",
                        "--collect-only", "--collected-files=files.txt", "t"], cwd=tmp, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": path})
    return (tmp / "files.txt").read_text(encoding="utf-8").splitlines()


# The guard's own scan does not go through a link to a directory (Path.rglob). pytest's list holds the files pytest
# collects through one, and only those: pytest does not walk a link named for a directory it skips (norecursedirs).
@pytest.mark.parametrize("name,collected", [("linked", True), ("build", False)])
def test_a_file_behind_a_link_is_expected_where_pytest_collects_it(tmp_path, name, collected):
    (tmp_path / "elsewhere").mkdir()
    _ = (tmp_path / "elsewhere" / "test_l.py").write_text("def test_l():\n    pass\n", encoding="utf-8")
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / name).symlink_to("../elsewhere", target_is_directory=True)
    assert run(tmp_path, SUITE, LISTED, f"--deselect=t/{name}/test_l.py::").returncode == 0
    assert (f"t/{name}/test_l.py" in collected_files(tmp_path)) == collected
    r = guard_files(tmp_path, None)
    if collected:
        assert r.returncode == 1
        assert fails(r) == [f"FAIL: t/{name}/test_l.py {RAN_NONE}"]
    else:
        assert r.returncode == 0, r.stdout
        assert "7 collected, 4 ran, 3 skipped, in 3 files" in r.stdout
