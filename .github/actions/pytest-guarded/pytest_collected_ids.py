"""A pytest plugin that writes into the junit report where pytest collected each test, and can list the test files.

pytest's junit report files each test under the file that defines it, which for a test imported into another module or
inherited from another module's class is not the file pytest collected it from, and it gives no node id.
scripts/pytest-expected-skips holds the skip list against the node id and the file pytest collected each test under,
so this plugin records both as properties of each test case. The pytest-guarded action loads it with
`-p pytest_collected_ids`.

With `--collected-files=PATH` it also writes to PATH, one a line from the root, each file pytest's collection made a
test module of, whether its tests then ran, skipped or failed to import: the test files pytest itself finds, by its own
file patterns and directory walk (symbolic links to directories included), for scripts/pytest-shard to split.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest

FILES = pytest.StashKey[set[str]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--collected-files", metavar="PATH",
                     help="write each file pytest collects a test module from, one a line from the root, to PATH")


def pytest_configure(config: pytest.Config) -> None:
    config.stash[FILES] = set()


@pytest.hookimpl(wrapper=True)
def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> Generator[None, list[pytest.Collector],
                                                                               list[pytest.Collector]]:
    collectors = yield
    if any(isinstance(collector, pytest.Module) for collector in collectors):
        path = os.path.relpath(file_path, parent.config.rootpath).replace(os.sep, "/")
        parent.config.stash[FILES].add(path)
    return collectors


def pytest_collection_finish(session: pytest.Session) -> None:
    if target := session.config.getoption("collected_files"):
        files = sorted(session.config.stash[FILES])
        Path(target).write_text("".join(f"{path}\n" for path in files), encoding="utf-8")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        item.user_properties.append(("collected-nodeid", item.nodeid))
        path = os.path.relpath(item.path, config.rootpath).replace(os.sep, "/")
        item.user_properties.append(("collected-path", path))
