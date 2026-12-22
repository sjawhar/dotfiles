"""A pytest plugin that writes into the junit report where pytest collected each test.

pytest's junit report files each test under the file that defines it, which for a test imported into another module or
inherited from another module's class is not the file pytest collected it from, and it gives no node id.
scripts/pytest-expected-skips holds the skip list against the node id and the file pytest collected each test under,
so this plugin records both as properties of each test case. The pytest-guarded action loads it with
`-p pytest_collected_ids`.
"""

from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        item.user_properties.append(("collected-nodeid", item.nodeid))
        path = os.path.relpath(item.path, config.rootpath).replace(os.sep, "/")
        item.user_properties.append(("collected-path", path))
