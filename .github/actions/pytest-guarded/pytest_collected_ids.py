"""A pytest plugin that writes into the junit report where pytest collected each test, and lists or limits test files.

pytest's junit report files each test under the file that defines it, which for a test imported into another module or
inherited from another module's class is not the file pytest collected it from, and it gives no node id.
scripts/pytest-expected-skips holds the skip list against the node id and the file pytest collected each test under,
so this plugin records both as properties of each test case. The pytest-guarded action loads it with
`-p pytest_collected_ids`.

A test file is one that pytest's collection made a file collector of (pytest.File: a Python module, a doctest text file,
or a file a plugin or conftest collects), whether its tests then run, skip or fail to import: pytest finds it by its own
file patterns and directory walk, symbolic links to directories included. Each is named by its path from the root, one
a line. Two options, for the shards of scripts-tests (scripts/pytest-shard):
- `--only-files=PATH`: pytest collects tests only from the test files PATH lists. It still walks the paths it is given
  as a whole run would, so it finds those files as that run would, whatever their names hold (`::` included); the
  others are left as if they were never found, and are not imported.
- `--collected-files=PATH`: writes to PATH the test files the run collected, after `--only-files`. A test that a later
  step deselects is still collected: scripts/pytest-expected-skips, given this list, holds each file to a test that ran.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest

FILES = pytest.StashKey[set[str]]()
ONLY = pytest.StashKey["set[str] | None"]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--collected-files", metavar="PATH",
                     help="write each file pytest collects tests from, one a line from the root, to PATH")
    parser.addoption("--only-files", metavar="PATH",
                     help="collect tests only from the files PATH lists, one a line from the root")


def pytest_configure(config: pytest.Config) -> None:
    config.stash[FILES] = set()
    only = config.getoption("only_files")
    config.stash[ONLY] = None if only is None else {
        line.strip() for line in Path(only).read_text(encoding="utf-8").splitlines() if line.strip()}


@pytest.hookimpl(wrapper=True)
def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> Generator[None, list[pytest.Collector],
                                                                               list[pytest.Collector]]:
    collectors = yield
    if any(isinstance(collector, pytest.File) for collector in collectors):
        path = os.path.relpath(file_path, parent.config.rootpath).replace(os.sep, "/")
        only = parent.config.stash[ONLY]
        if only is not None and path not in only:
            return []
        parent.config.stash[FILES].add(path)
    return collectors


def pytest_collection_finish(session: pytest.Session) -> None:
    if target := session.config.getoption("collected_files"):
        files = sorted(session.config.stash[FILES])
        _ = Path(target).write_text("".join(f"{path}\n" for path in files), encoding="utf-8")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        item.user_properties.append(("collected-nodeid", item.nodeid))
        path = os.path.relpath(item.path, config.rootpath).replace(os.sep, "/")
        item.user_properties.append(("collected-path", path))
