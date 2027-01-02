#!/usr/bin/env python3
"""Marketplace pins upgrade, failures are reported, and the working lock is preserved.

Run with: pytest scripts/tests/test_dotfiles_follow_marketplace.py
The shared follower harness supplies throwaway git repositories and fake mise and bun;
only the fake omp of scripts/tests/fake_omp.py handles marketplace commands, with no real omp or
network access.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unittest
import unittest.mock
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from scripts.tests import fake_omp
from scripts.tests.test_dotfiles_follow import (
    FOLLOW,
    REGISTRY_COPY,
    REGISTRY_RECORD,
    REGISTRY_V1,
    TOOLS_PASSED,
    Harness,
    add_registry_render,
    tools_passed_in,
)
from scripts.tests.marketplace_version_cases import CASES, EMPTY_CASES, MISSING, RAW_CASES


class MarketplaceFixture(Harness):
    """The fixture and helpers of the marketplace cases, with fake_omp's fake as its shims/omp. It
    holds no case itself."""

    def setUp(self) -> None:
        super().setUp()
        self.omp_log = self.home.parent / "omp.log"
        os.environ["FAKE_OMP_LOG"] = str(self.omp_log)
        self.fake_state = self.home.parent / "omp-state.json"
        os.environ["FAKE_OMP_STATE"] = str(self.fake_state)
        os.environ["FAKE_OMP_FAIL"] = ""
        os.environ["FAKE_OMP_UPDATE_FAIL"] = ""
        for key in ("FAKE_OMP_INVALID_BYTES", "FAKE_OMP_HANG", "FAKE_OMP_MARKER", "FAKE_OMP_DELAY"):
            os.environ.pop(key, None)
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "example-plugin": "2.0.0", "example-skills": "2.0.0", "other-tools": "2.0.0",
        })
        self.sources = {
            "example-plugin": "example-skills",
            "example-skills": "example-skills",
            "other-tools": "other-tools",
            "slack": "claude-plugins-official",
            "@sjawhar/pi-envoy": "npm",
        }
        self.lock_v1 = json.dumps({
            "plugins": {
                name: {"version": "1.0.0", "enabledFeatures": None, "enabled": True}
                for name in self.sources
            },
            "settings": {},
        }, indent=2) + "\n"
        fake_omp.write(self.upstream / "shims/omp")
        ignored = (self.upstream / ".gitignore").read_text()
        self.commit_upstream(
            "marketplace fixtures",
            **{
                "omp__plugins__omp-plugins.lock.json": self.lock_v1,
                ".gitignore": ignored + "omp/plugins/installed_plugins.json\nomp/plugins/cache/\n",
            },
        )
        self.take_upstream()
        installed = {
            "version": 2,
            "plugins": {
                f"{name}@{source}": [{
                    "scope": "user",
                    "installPath": str(self.repo / "omp/plugins/cache/plugins" / name),
                    "version": "1.0.0",
                    "installedAt": "2026-11-01T00:00:00.000Z",
                    "lastUpdated": "2026-11-01T00:00:00.000Z",
                }]
                for name, source in self.sources.items()
            },
        }
        self.installed_path = self.repo / "omp/plugins/installed_plugins.json"
        self.installed_path.write_text(json.dumps(installed))
        wanted = json.loads(self.lock_v1)
        for name in ("example-plugin", "example-skills", "other-tools"):
            wanted["plugins"][name]["version"] = "2.0.0"
        wanted["plugins"]["@sjawhar/pi-envoy"]["version"] = "99.0.0"
        wanted["plugins"]["compound-engineering"] = {
            "version": "3.32.0", "enabledFeatures": None, "enabled": True,
        }
        self.want_lock = json.dumps(wanted, indent=2) + "\n"
        self.target = self.commit_upstream(
            "bump marketplace pins",
            **{"omp__plugins__omp-plugins.lock.json": self.want_lock},
        )

    def take_upstream(self) -> None:
        self.sh("git", "fetch", "-q", "origin", "main", cwd=self.repo)
        self.sh("git", "merge", "--ff-only", "--quiet", "origin/main", cwd=self.repo)

    def calls(self) -> list[list[str]]:
        return fake_omp.read_args(self.omp_log)

    def data_calls(self) -> list[str]:
        path = Path(os.environ["FAKE_OMP_DATA_LOG"])
        return path.read_text().splitlines() if path.exists() else []

    def version(self, name: str) -> str:
        return json.loads(self.installed_path.read_text())["plugins"][f"{name}@{self.sources[name]}"][0]["version"]

    def assert_clean_lock(self) -> None:
        self.assertEqual((self.repo / "omp/plugins/omp-plugins.lock.json").read_bytes(), self.want_lock.encode())
        self.assertEqual(self.sh("git", "status", "--porcelain", "--", "omp/plugins/omp-plugins.lock.json", cwd=self.repo), "")

    def commit_wanted_lock(self, wanted: dict) -> None:
        self.want_lock = json.dumps(wanted, indent=2) + "\n"
        self.target = self.commit_upstream(
            "change marketplace pin",
            **{"omp__plugins__omp-plugins.lock.json": self.want_lock},
        )
        self.take_upstream()


class MarketplacePlugins(MarketplaceFixture):
    """The marketplace cases of follow's run. The fake registers the fixture's three catalogs. For
    each lock entry below its pin whose plugin has one installed marketplace record, the step
    refreshes that plugin's catalog (`marketplace update`) and upgrades it: example-plugin and
    example-skills of the example-skills catalog, then other-tools. A plugin at or above its lock
    entry gets no command."""

    def setUp(self) -> None:
        super().setUp()
        fake_omp.write_state(self.fake_state, {
            "registrations": [
                ["example-skills", fake_omp.EXAMPLE_SOURCE],
                ["other-tools", "example-org/other-tools"],
                ["claude-plugins-official", "anthropics/claude-plugins-official"],
            ],
            "catalogs": {fake_omp.EXAMPLE_SOURCE: {"name": "example-skills"}},
        })
        os.environ["FAKE_OMP_REWRITE_LOCK"] = "1"

    def test_changed_pins_upgrade_unchanged_and_bun_pins_do_not(self) -> None:
        self.take_upstream()
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertEqual(why, "")
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-skills@example-skills"],
            ["plugin", "marketplace", "update", "other-tools"],
            ["plugin", "upgrade", "other-tools@other-tools"],
        ])
        for name in ("example-plugin", "example-skills", "other-tools"):
            self.assertEqual(self.version(name), "2.0.0")
        self.assertEqual(self.version("slack"), "1.0.0")
        self.assertEqual(self.version("@sjawhar/pi-envoy"), "1.0.0")
        self.assert_clean_lock()
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls()[6:], [], "every plugin is at its pin now")
        self.assert_clean_lock()

    def test_only_home_dotfiles_upgrades_marketplace_plugins(self) -> None:
        other = self.other_checkout()
        other_installed = other / "omp/plugins/installed_plugins.json"
        other_installed.write_text(self.installed_path.read_text())
        upgrades = [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-skills@example-skills"],
            ["plugin", "marketplace", "update", "other-tools"],
            ["plugin", "upgrade", "other-tools@other-tools"],
        ]
        with self.subTest(checkout="another clone"):
            self.assertEqual((other / FOLLOW.MARKETPLACE_LOCK).read_text(), self.want_lock)
            before = other_installed.read_text()
            lines = self.logged_run(1_000_000.0, repo=other)
            self.assertEqual(self.calls(), [])
            self.assertIn(f"plugins: {other} is not ~/.dotfiles; marketplace plugins not upgraded", lines)
            self.assertIn(tools_passed_in(other), lines)
            self.assertEqual(other_installed.read_text(), before)
            self.assertEqual(self.sh("git", "status", "--porcelain", cwd=other), "")
        with self.subTest(checkout="~/.dotfiles"):
            before = len(self.calls())
            lines = self.logged_run(1_000_600.0)
            self.assertEqual(self.head(), self.target)
            self.assertEqual(self.calls()[before:], upgrades)
            self.assertFalse([line for line in lines if "marketplace plugins not upgraded" in line], lines)
            self.assertIn(TOOLS_PASSED, lines)
            for name in ("example-plugin", "example-skills", "other-tools"):
                self.assertEqual(self.version(name), "2.0.0")
            self.assert_clean_lock()

    def test_marketplace_commands_get_the_mise_data_directory(self) -> None:
        self.assertNotIn("MISE_DATA_DIR", os.environ)
        os.environ["FAKE_OMP_DATA_LOG"] = str(self.home.parent / "omp-data.log")
        self.take_upstream()

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")

        records = self.fake_log.read_text().splitlines()
        mise = next(record for record in records if record.startswith("install held "))
        self.assertEqual(mise.rsplit(" ", 1)[1], str(self.home / ".mise"))
        self.assertGreater(len(self.calls()), 0)
        self.assertEqual(self.data_calls(), [mise.rsplit(" ", 1)[1]] * len(self.calls()))

    def test_midway_failures_aggregate_and_do_not_stop_other_plugins(self) -> None:
        self.take_upstream()
        os.environ["FAKE_OMP_FAIL"] = "example-plugin,example-skills"
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("example-plugin@example-skills", why)
        self.assertIn("example-skills@example-skills", why)
        self.assertIn("exited 7", why)
        self.assertIn("upgrade failed midway", why)
        self.assertEqual(self.version("example-plugin"), "partial")
        self.assertEqual(self.version("example-skills"), "partial")
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assertEqual(self.calls()[-1], ["plugin", "upgrade", "other-tools@other-tools"])
        self.assert_clean_lock()

    def test_unregistered_plugin_is_skipped_silently_and_follow_stays_clean(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        del installed["plugins"]["example-plugin@example-skills"]
        self.installed_path.write_text(json.dumps(installed))
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.head(), self.target)
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-skills@example-skills"],
            ["plugin", "marketplace", "update", "other-tools"],
            ["plugin", "upgrade", "other-tools@other-tools"],
        ])
        self.assertNotIn("example-plugin@example-skills", json.loads(self.installed_path.read_text())["plugins"])
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assert_clean_lock()

    def test_ambiguous_marketplace_source_is_reported_and_other_plugins_continue(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-skills@another-source"] = installed["plugins"]["example-skills@example-skills"]
        self.installed_path.write_text(json.dumps(installed))
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("omp marketplace plugin example-skills has no unique installed marketplace", messages[0])
        self.assertIn("source", messages[0])
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assertFalse(any(args[:2] == ["plugin", "upgrade"] and args[2].startswith("example-skills@") for args in self.calls()))
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assert_clean_lock()

    def test_catalog_below_the_entry_is_a_tool_failure(self) -> None:
        self.take_upstream()
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "example-plugin": "1.5.0", "example-skills": "2.0.0", "other-tools": "2.0.0",
        })
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("example-plugin", why)
        self.assertIn("1.5.0", why)
        self.assertIn("2.0.0", why)
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assert_clean_lock()

    def test_installed_above_the_entry_runs_no_omp_command(self) -> None:
        self.take_upstream()
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = "2.1.0"
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertFalse(
            any(
                "example-plugin" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_upgrade_to_a_version_above_the_entry_passes(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["example-plugin"]["version"] = "0.3.1"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = "0.3.0"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "example-plugin": "0.3.2", "example-skills": "2.0.0", "other-tools": "2.0.0",
        })

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "marketplace", "update", "example-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "example-plugin@example-skills"], self.calls())
        self.assertEqual(self.version("example-plugin"), "0.3.2")
        self.assert_clean_lock()

    def test_numeric_components_compare_as_numbers(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["example-plugin"]["version"] = "0.3.9"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = "0.3.10"
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertFalse(
            any(
                "example-plugin" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_a_version_that_is_not_dotted_numbers_needs_equality(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["example-plugin"]["version"] = "0.3.1"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = "0.3.1-beta"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "example-plugin": "0.3.1", "example-skills": "2.0.0", "other-tools": "2.0.0",
        })

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "upgrade", "example-plugin@example-skills"], self.calls())
        self.assertEqual(self.version("example-plugin"), "0.3.1")
        self.assert_clean_lock()

        wanted["plugins"]["example-plugin"]["version"] = "2.0.0"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = "partial"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({"example-plugin": "partial"})
        calls_before = len(self.calls())

        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("example-plugin", why)
        self.assertIn("partial", why)
        self.assertEqual(self.calls()[calls_before:], [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
        ])
        self.assert_clean_lock()

    def test_a_version_that_is_not_a_string_is_upgraded(self) -> None:
        self.take_upstream()
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = None
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "marketplace", "update", "example-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "example-plugin@example-skills"], self.calls())
        self.assertEqual(self.version("example-plugin"), "2.0.0")
        self.assert_clean_lock()

    def test_reordered_non_string_value_needs_no_omp_command(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["example-plugin"]["version"] = {"a": 1, "b": 2}
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = {"b": 2, "a": 1}
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")

        self.assertFalse(
            any(
                "example-plugin" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_unequal_non_string_value_is_reported_after_upgrade(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["example-plugin"]["version"] = {"a": 2}
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"][0]["version"] = {"a": 1}
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "example-plugin": {"a": 1},
            "example-skills": "2.0.0",
            "other-tools": "2.0.0",
        })

        why = FOLLOW.install_tools(self.repo, self.options())

        self.assertIn(["plugin", "marketplace", "update", "example-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "example-plugin@example-skills"], self.calls())
        self.assertIn(
            'example-plugin@example-skills\'s installed record holds {"a": 1}, '
            "which is not a version string.",
            why,
        )
        self.assertNotIn("below", why)
        self.assert_clean_lock()

    def test_version_at_least_table(self) -> None:
        cases = CASES + tuple(
            (have, want, follow_expected)
            for have, want, follow_expected, _installer_expected in EMPTY_CASES
        )
        for have, want, expected in cases:
            with self.subTest(have=have, want=want):
                have = None if have is MISSING else have
                want = None if want is MISSING else want
                self.assertEqual(FOLLOW.version_at_least(have, want), expected)

    def test_version_at_least_raw_json_table(self) -> None:
        for have_json_text, want_json_text, expected in RAW_CASES:
            with self.subTest(have=have_json_text, want=want_json_text):
                self.assertEqual(
                    FOLLOW.version_at_least(json.loads(have_json_text), json.loads(want_json_text)),
                    expected,
                )

    def test_failed_catalog_update_does_not_upgrade_but_keeps_going(self) -> None:
        self.take_upstream()
        os.environ["FAKE_OMP_UPDATE_FAIL"] = "example-skills"
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("catalog refresh failed", why)
        self.assertIn("exited 8", why)
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "marketplace", "update", "other-tools"],
            ["plugin", "upgrade", "other-tools@other-tools"],
        ])
        self.assertEqual(self.version("example-plugin"), "1.0.0")
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assert_clean_lock()

    def test_tools_restore_saved_working_bytes_without_git_checkout(self) -> None:
        self.take_upstream()
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        edited = lock.read_bytes() + b"\n"
        lock.write_bytes(edited)
        with unittest.mock.patch.object(FOLLOW, "git", side_effect=AssertionError("must not restore from Git")):
            why = FOLLOW.install_tools(self.repo, self.options())
        self.assertEqual(why, "")
        self.assertEqual(lock.read_bytes(), edited)

    def test_follower_reports_failure_retries_at_same_head_and_clears(self) -> None:
        os.environ["FAKE_OMP_FAIL"] = "example-plugin"
        messages = self.run_follow()
        self.assertEqual(self.head(), self.target)
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", messages[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("example-plugin@example-skills", messages[0])
        self.assertIn("next run tries again", messages[0])
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assert_clean_lock()
        os.environ["FAKE_OMP_FAIL"] = ""
        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.calls()[6:], [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
        ])
        self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual(len(self.calls()), 8)
        self.assert_clean_lock()

    def add_registry(self) -> None:
        """Commit the real knives registry render and a registry for it, so a run at main renders."""
        add_registry_render(self.upstream)
        self.target = self.commit_upstream("knives registry", **{"knives/repos.toml": REGISTRY_V1})

    def block_registry_render(self) -> Path:
        """Make the next render fail: ~/.config/knives holds no copy, so the render must write one,
        and the directory is read-only. Returns the directory."""
        knives = self.home / REGISTRY_COPY.parent
        knives.mkdir(parents=True, exist_ok=True)
        for path in (REGISTRY_COPY, REGISTRY_RECORD):
            (self.home / path).unlink(missing_ok=True)
        knives.chmod(0o555)
        return knives

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_post_update_report_opens_once_with_on_main_headline(self) -> None:
        self.add_registry()
        knives = self.block_registry_render()
        os.environ["FAKE_OMP_FAIL"] = "example-plugin"
        opened = self.run_follow()
        self.assertEqual(len(opened), 1)
        self.assertIn("is on main, but a post-update step failed", opened[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", opened[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED", opened[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN", opened[0])
        self.assertEqual(self.head(), self.target)
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.run_follow(now=1_007_200.0), [])
        os.environ["FAKE_OMP_FAIL"] = ""
        knives.chmod(0o755)
        cleared = self.run_follow(now=1_008_400.0)
        self.assertEqual(len(cleared), 1)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN cleared", cleared[0])
        self.assertEqual(self.state_data()["last_outcome"], "ok")

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_follow_failure_takes_headline_priority_over_registry_failure_at_main(self) -> None:
        self.add_registry()
        self.assertEqual(self.run_follow(), [])
        self.sh("git", "remote", "set-url", "origin", str(self.home / "missing.git"), cwd=self.repo)
        self.block_registry_render()
        opened = self.run_follow(now=1_000_600.0, fetch_grace=1)
        self.assertEqual(len(opened), 1)
        self.assertIn("DOTFILES NOT FOLLOWING MAIN", opened[0].splitlines()[0])
        self.assertIn("CANNOT FETCH origin/main", opened[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN", opened[0])
        self.assertEqual(self.head(), self.target)

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_existing_follow_failure_keeps_priority_when_only_new_registry_failure_opens(self) -> None:
        self.add_registry()
        self.assertEqual(self.run_follow(), [])
        data = self.state_data()
        data["tools_ok_head"] = None
        self.state.write_text(json.dumps(data))
        self.sh("git", "remote", "set-url", "origin", str(self.home / "missing.git"), cwd=self.repo)
        os.environ["FAKE_MISE_RC"] = "1"
        opened = self.run_follow(now=1_000_600.0, fetch_grace=1)
        self.assertEqual(len(opened), 1)
        self.assertIn("DOTFILES NOT FOLLOWING MAIN", opened[0].splitlines()[0])
        self.assertIn("CANNOT FETCH origin/main", opened[0])
        self.assertIn("TOOLS NOT INSTALLED", opened[0])
        self.assertEqual(self.head(), self.target)
        self.block_registry_render()
        newer = self.run_follow(now=1_001_200.0, fetch_grace=1)
        self.assertEqual(len(newer), 1)
        self.assertIn("DOTFILES NOT FOLLOWING MAIN", newer[0].splitlines()[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN", newer[0])
        self.assertEqual(set(self.state_data()["incidents"]), {"fetch", "tools", "registry"})

    def wait_for_child_write_window(self, marker: Path) -> None:
        child = json.loads(marker.read_text())
        try:
            time.sleep(max(0, child["deadline"] - time.monotonic()) + 0.2)
            self.assert_clean_lock()
            self.assertFalse(marker.with_suffix(".late").exists(), "omp's child survived cleanup")
        finally:
            try:
                os.kill(child["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass

    @contextmanager
    def time_out_only_the_example_plugin_upgrade(self) -> Iterator[None]:
        run_command = FOLLOW.run_command

        def run(
            argv: list[str], cwd: Path, timeout: float, *,
            clear_omp_profiles: bool = False, environment: dict[str, str] | None = None,
        ) -> tuple[int, str, str]:
            if argv[1:] == ["plugin", "upgrade", "example-plugin@example-skills"]:
                timeout = 1.5
            return run_command(argv, cwd, timeout, clear_omp_profiles=clear_omp_profiles, environment=environment)

        with unittest.mock.patch.object(FOLLOW, "run_command", side_effect=run):
            yield

    def test_timeout_kills_delayed_child_before_restoring_lock(self) -> None:
        self.take_upstream()
        marker = self.home.parent / "timeout-child.json"
        os.environ["FAKE_OMP_HANG"] = "example-plugin"
        os.environ["FAKE_OMP_MARKER"] = str(marker)
        with self.time_out_only_the_example_plugin_upgrade():
            why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("timed out", why)
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.wait_for_child_write_window(marker)

    def assert_dirty_lock_preserved(self, content: bytes | None, headline: str, *, staged: bool = False) -> None:
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        if content is None:
            lock.unlink()
        else:
            lock.write_bytes(content)
        if staged:
            self.sh("git", "add", FOLLOW.MARKETPLACE_LOCK, cwd=self.repo)
        before = self.snapshot()
        messages = self.run_follow()
        self.assertIn(headline, "\n".join(messages))
        self.assertIn(FOLLOW.MARKETPLACE_LOCK, "\n".join(messages))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.calls(), [])

    def test_recovery_does_not_restore_an_inflight_lock_write(self) -> None:
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        before = self.head()
        transient = b'{"plugins": {}}\n'
        lock.write_bytes(transient)
        fd = os.open(lock.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            messages = self.run_follow()
            self.assertIn("Cannot lock the Oh My Pi marketplace step", "\n".join(messages))
            self.assertEqual(self.head(), before)
            self.assertEqual(lock.read_bytes(), transient)
            self.assertEqual(self.calls(), [])
        finally:
            os.close(fd)
        lock.write_text(self.lock_v1)
        self.run_follow()
        self.assert_clean_lock()

    def test_partial_lock_is_preserved(self) -> None:
        self.assert_dirty_lock_preserved(b'{"plugins":', "UNCOMMITTED CHANGES")

    def test_valid_lock_edit_blocks_a_fast_forward_that_changes_it(self) -> None:
        self.assert_dirty_lock_preserved(
            self.want_lock.replace("2.0.0", "999.0.0").encode(), "MAIN CHANGES A KEPT FILE",
        )

    def test_garbage_lock_is_preserved(self) -> None:
        self.assert_dirty_lock_preserved(b"\xff\x00not JSON", "UNCOMMITTED CHANGES")

    def test_target_equal_lock_is_preserved_without_discarding_working_edit(self) -> None:
        self.assert_dirty_lock_preserved(self.want_lock.encode(), "MAIN CHANGES A KEPT FILE")

    def test_staged_malformed_lock_is_preserved(self) -> None:
        self.assert_dirty_lock_preserved(b"staged edit", "UNCOMMITTED CHANGES", staged=True)

    def test_deleted_lock_stays_deleted(self) -> None:
        self.assert_dirty_lock_preserved(None, "UNCOMMITTED CHANGES")

    def test_same_head_refuses_malformed_lock_without_discarding_it(self) -> None:
        self.assertEqual(self.run_follow(), [])
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        lock.write_text("local invalid bytes")
        before = self.snapshot()
        self.assertIn("UNCOMMITTED CHANGES", "\n".join(self.run_follow(now=1_000_600.0)))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)

    def test_sigterm_before_tools_complete_does_not_lose_retry_or_local_lock(self) -> None:
        self.take_upstream()
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        edited = lock.read_bytes() + b"\n"
        lock.write_bytes(edited)
        mise = self.home.parent / "bin/mise"
        original_mise = mise.read_text()
        marker = self.home.parent / "mise-recovery.pid"
        mise.write_text(
            "#!/usr/bin/env python3\nimport os, sys, time\nfrom pathlib import Path\n"
            + "if sys.argv[1:] == ['install']:\n"
            + f"    Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            + "    time.sleep(30)\n"
        )
        driver = "from scripts.tests.test_dotfiles_follow import FOLLOW; raise SystemExit(FOLLOW.main())"
        proc = subprocess.Popen([
            sys.executable, "-c", driver,
            "--repo", str(self.repo), "--state", str(self.state),
        ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not marker.exists():
                proc.terminate()
                output, _ = proc.communicate(timeout=10)
                self.fail(f"the recovery run never reached mise install:\n{output}")
            self.assertEqual(lock.read_bytes(), edited)
            self.assertEqual(self.version("example-plugin"), "1.0.0")
            proc.send_signal(signal.SIGTERM)
            output, _ = proc.communicate(timeout=10)
            self.assertNotEqual(proc.returncode, 0, output)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            if marker.exists():
                try:
                    os.killpg(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            mise.write_text(original_mise)

        self.assertFalse(self.state.exists(), "an interrupted first run must not record tools success")
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.version("example-plugin"), "2.0.0")
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-skills@example-skills"],
            ["plugin", "marketplace", "update", "other-tools"],
            ["plugin", "upgrade", "other-tools@other-tools"],
        ])
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(lock.read_bytes(), edited)
        self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual(len(self.calls()), 6)

    def test_lock_recovery_does_not_discard_other_dirty_files(self) -> None:
        local = self.lock_v1 + "\n"
        (self.repo / FOLLOW.MARKETPLACE_LOCK).write_text(local)
        (self.repo / "scripts/tool").write_text("somebody else's edit\n")
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("UNCOMMITTED CHANGES", messages[0])
        self.assertIn(" M scripts/tool", messages[0])
        self.assertNotIn(" M omp/plugins/omp-plugins.lock.json", messages[0])
        self.assertEqual((self.repo / "scripts/tool").read_text(), "somebody else's edit\n")
        self.assertEqual((self.repo / FOLLOW.MARKETPLACE_LOCK).read_text(), local)
        self.assertEqual(self.calls(), [])

    def test_timed_out_upgrade_with_failed_restore_retries_once_lock_is_repaired(self) -> None:
        marker = self.home.parent / "recovery-child.json"
        os.environ["FAKE_OMP_HANG"] = "example-plugin"
        os.environ["FAKE_OMP_MARKER"] = str(marker)
        with (
            self.time_out_only_the_example_plugin_upgrade(),
            unittest.mock.patch.object(Path, "write_bytes", side_effect=OSError("cleanup interrupted")),
        ):
            messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("timed out", messages[0])
        self.assertIn("Cannot restore", messages[0])
        self.assertNotEqual((self.repo / "omp/plugins/omp-plugins.lock.json").read_text(), self.want_lock)
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        failed_calls = self.calls()
        self.assertEqual(failed_calls[:2], [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
        ])
        retry_example_skills = self.version("example-skills") != "2.0.0"
        retry_other_tools = self.version("other-tools") != "2.0.0"
        os.environ["FAKE_OMP_HANG"] = ""
        (self.repo / FOLLOW.MARKETPLACE_LOCK).write_text(self.want_lock)
        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(self.version("example-plugin"), "2.0.0")
        expected = [
            ["plugin", "marketplace", "update", "example-skills"],
            ["plugin", "upgrade", "example-plugin@example-skills"],
        ]
        if retry_example_skills:
            expected.extend([["plugin", "marketplace", "update", "example-skills"], ["plugin", "upgrade", "example-skills@example-skills"]])
        if retry_other_tools:
            expected.extend([["plugin", "marketplace", "update", "other-tools"], ["plugin", "upgrade", "other-tools@other-tools"]])
        self.assertEqual(self.calls()[len(failed_calls):], expected)
        self.assertEqual(self.version("example-skills"), "2.0.0")
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.wait_for_child_write_window(marker)

    def test_invalid_output_bytes_report_failure_and_follow_keeps_going(self) -> None:
        os.environ["FAKE_OMP_INVALID_BYTES"] = "example-plugin"
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("example-plugin@example-skills", messages[0])
        self.assertIn("exited 7", messages[0])
        self.assertIn("\ufffd", messages[0])
        self.assertEqual(self.version("example-plugin"), "2.0.0")
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        self.assert_clean_lock()

    def test_malformed_plugin_record_does_not_stop_later_plugins(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["example-plugin@example-skills"] = [42]
        self.installed_path.write_text(json.dumps(installed))
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("example-plugin", messages[0])
        self.assertEqual(self.version("other-tools"), "2.0.0")
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assert_clean_lock()

    def test_marketplace_budget_stops_launching_commands_and_restores_lock(self) -> None:
        self.take_upstream()
        delay = 10
        os.environ["FAKE_OMP_DELAY"] = str(delay)
        timeout = self.options().mise_timeout
        with unittest.mock.patch.object(FOLLOW, "MARKETPLACE_TIMEOUT", 2.0):
            start = time.monotonic()
            why = FOLLOW.install_marketplace_plugins(self.repo, timeout)
            elapsed = time.monotonic() - start
        self.assertIn("budget", why)
        self.assertLess(elapsed, delay)
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "update", "example-skills"],
        ])
        self.assert_clean_lock()
