"""pytest-expected-skips fails a run that ran less than it should, on reports pytest itself writes.

Each case writes a small test directory, runs pytest on it (the interpreter running this file, with the pytest it
imports) to get a real junit report, and runs the script on that report with a skip list. A report written by hand
would show only what its author believed the report holds.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pytest-expected-skips"

SUITE = {
    "test_a.py": "import unittest\n\n\nclass A(unittest.TestCase):\n    def test_runs(self):\n        pass\n\n"
                 "    @unittest.skip('needs a thing')\n    def test_skips(self):\n        pass\n",
    "test_b.py": "import pytest\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_p(n):\n    pytest.skip('needs n')\n\n\n"
                 "def test_runs():\n    pass\n\n\n@pytest.mark.xfail(strict=True)\ndef test_expected_failure():\n"
                 "    assert False\n",
    "sub/test_c.py": "def test_runs():\n    pass\n",
}
LISTED = "# A reason:\nt/test_a.py::A::test_skips\n# Another reason:\nt/test_b.py::test_p\n"


def run(tmp: Path, files: dict[str, str], listed: str, *pytest_args: str) -> subprocess.CompletedProcess[str]:
    for name, text in files.items():
        (tmp / "t" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "t" / name).write_text(text, encoding="utf-8")
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=xunit1",
                    "--junitxml=report.xml", "t", *pytest_args], cwd=tmp, capture_output=True, text=True)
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


@pytest.mark.parametrize("files,args", [
    ({**SUITE, "test_empty.py": "x = 1\n"}, ()),
    (SUITE, ("--ignore=t/sub/test_c.py",)),
    (SUITE, ("-k", "no_test_has_this_name")),
    ({**SUITE, "late_test.py": "import pytest\n\n\ndef test_y():\n    pytest.skip('late')\n"}, ()),
])
def test_a_file_that_ran_no_test_fails(tmp_path, files, args):
    r = run(tmp_path, files, LISTED, *args)
    assert r.returncode == 1
    assert "ran no test: it collected none, or skipped every one" in r.stdout


NEEDS = {"test_needs.py": "import pytest\n\npytestmark = pytest.mark.skip(reason='needs a resource')\n\n\n"
                          "def test_one():\n    pass\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_two(n):\n"
                          "    pass\n"}
WHOLE = "# A resource the run lacks:\nt/test_needs.py\n"


def test_a_file_the_list_names_whole_may_skip_every_test(tmp_path):
    r = run(tmp_path, {**SUITE, **NEEDS}, LISTED + WHOLE)
    assert r.returncode == 0, r.stdout
    assert "    0 ran  t/test_needs.py" in r.stdout.splitlines()
    assert "10 collected, 4 ran, 6 skipped, in 4 files" in r.stdout


RAN_NONE = "ran no test: it collected none, or skipped every one"
ELSEWHERE = "import pytest\n\n\ndef test_y():\n    pytest.skip('elsewhere')\n"
REAL = ("import pytest\n\n\ndef test_ok():\n    pass\n\n\n@pytest.mark.parametrize('q', ['p/test_shadow.py[evil'])\n"
        "def test_x(q):\n    pytest.skip('shadowed')\n")
SHADOW = "# A shadow:\nt/test_real.py::test_x[p/test_shadow.py\n"


# A whole-file entry lets a file run no test only when one of that very file's own tests skipped, and it names no other
# test. Each case is a skip elsewhere that once met such an entry: under a path that only starts with the file's path
# (a directory `test_needs.py[x]` or `test_needs.py::x`); in another file whose test id the entry spells out, with the
# listed file empty or skipping a test of its own; or in a test imported from the listed file into another module, which
# junit files under the listed file. pytest gives the `::` path a class name of its own making, so only the two ends of
# that line are checked. Each case checks the failures that matter, not every line.
@pytest.mark.parametrize("files,listed,args,failures", [
    ({"test_needs.py": "x = 1\n"}, LISTED + WHOLE, (),
     [f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_needs.py": "x = 1\n", "test_needs.py[x]/test_other.py": ELSEWHERE}, LISTED + WHOLE, (),
     ["FAIL: t/test_needs.py[x]/test_other.py::test_y skipped, and the skip list does not name it: elsewhere",
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_needs.py": "x = 1\n", "test_needs.py::x/other_test.py": ELSEWHERE}, LISTED + WHOLE, (),
     [("FAIL: t/test_needs.py::x/other_test.py::", "::test_y skipped, and the skip list does not name it: elsewhere"),
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
    ({"test_real.py": REAL, "test_real.py::test_x[p/test_shadow.py": "x = 1\n"}, LISTED + SHADOW, (),
     [f"FAIL: t/test_real.py::test_x[p/test_shadow.py {RAN_NONE}"]),
    ({"test_real.py": REAL, "test_real.py::test_x[p/test_shadow.py": ELSEWHERE}, LISTED + SHADOW, (),
     ["FAIL: t/test_real.py::test_x[p/test_shadow.py[evil] skipped, and the skip list does not name it: shadowed"]),
    ({**NEEDS, "test_outside.py": "import pytest\nimport test_needs\n\n"
                                  "test_imported = pytest.mark.skip(reason='outside')(test_needs.test_one)\n\n\n"
                                  "def test_runs():\n    pass\n"},
     LISTED + WHOLE, ("--ignore=t/test_needs.py",),
     ["FAIL: t/test_needs.py::t.test_outside::test_imported skipped, and the skip list does not name it: outside",
      f"FAIL: t/test_needs.py {RAN_NONE}", "FAIL: the skip list names t/test_needs.py, which did not skip"]),
])
def test_a_whole_file_entry_needs_a_skip_of_that_very_file(tmp_path, files, listed, args, failures):
    r = run(tmp_path, {**SUITE, **files}, listed, *args)
    assert r.returncode == 1
    fails = [line for line in r.stdout.splitlines() if line.startswith("FAIL")]
    for want in failures:
        assert any(line == want or (isinstance(want, tuple) and line.startswith(want[0]) and line.endswith(want[1]))
                   for line in fails), (want, fails)


def test_an_entry_with_a_parameter_id_names_that_parameter_only(tmp_path):
    files = {**SUITE, "test_p.py": "import pytest\n\n\n@pytest.mark.parametrize('v', ['okay', 'okay]::unlisted'])\n"
                                   "def test_case(v):\n    pytest.skip('param')\n\n\ndef test_runs():\n    pass\n"}
    r = run(tmp_path, files, LISTED + "# One parameter:\nt/test_p.py::test_case[okay]\n")
    assert r.returncode == 1
    assert [line for line in r.stdout.splitlines() if line.startswith("FAIL")] == [
        "FAIL: t/test_p.py::test_case[okay]::unlisted] skipped, and the skip list does not name it: param"]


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
