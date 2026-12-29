#!/usr/bin/env python3
"""Marketplace pins upgrade, failures are reported, and the working lock is preserved.

Run with: pytest scripts/tests/test_dotfiles_follow_marketplace.py
The shared follower harness supplies throwaway git repositories and fake mise and bun;
only the fake omp of scripts/tests/fake_omp.py handles marketplace commands, with no real omp or
network access.
"""

import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from scripts.tests import fake_omp
from scripts.tests.test_dotfiles_follow import (
    FOLLOW,
    REGISTRY_COPY,
    REGISTRY_RECORD,
    REGISTRY_V1,
    SCRIPT,
    TOOLS_PASSED,
    Harness,
    add_registry_render,
    tools_passed_in,
)
from scripts.tests.marketplace_version_cases import CASES, EMPTY_CASES, MISSING, RAW_CASES


class MarketplaceFixture(Harness):
    """The fixture and helpers of the marketplace cases, with fake_omp's fake as its shims/omp. It
    holds no case itself, so a class with cases of its own on this fixture (TeamCatalogFollow) does
    not run every case again."""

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
            "dev-infra": "2.0.0", "verification-skills": "2.0.0", "core-ops": "2.0.0",
        })
        self.sources = {
            "dev-infra": "verification-skills",
            "verification-skills": "verification-skills",
            "core-ops": "core-ops",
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
        for name in ("dev-infra", "verification-skills", "core-ops"):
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
    """The marketplace cases of follow's run. The fake registers the fixture's three catalogs, and
    the team catalog still has the name it is registered under, verification-skills, so no move is
    under way. Each run's step lists the registrations, fetches that catalog (`marketplace update
    verification-skills`) and upgrades dev-infra, one of its four plugins; follow's loop then
    upgrades verification-skills, a plugin of that catalog outside the four, with no second update,
    and updates and upgrades core-ops. Each plugin is upgraded only when it is below its lock
    entry."""

    def setUp(self) -> None:
        super().setUp()
        fake_omp.write_state(self.fake_state, {
            "registrations": [
                ["verification-skills", fake_omp.TEAM_SOURCE],
                ["core-ops", "theorem-labs/core-ops"],
                ["claude-plugins-official", "anthropics/claude-plugins-official"],
            ],
            "catalogs": {fake_omp.TEAM_SOURCE: {"name": "verification-skills"}},
        })
        os.environ["FAKE_OMP_REWRITE_LOCK"] = "1"

    def test_changed_pins_upgrade_unchanged_and_bun_pins_do_not(self) -> None:
        self.take_upstream()
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertEqual(why, "")
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
            ["plugin", "upgrade", "verification-skills@verification-skills"],
            ["plugin", "marketplace", "update", "core-ops"],
            ["plugin", "upgrade", "core-ops@core-ops"],
        ])
        for name in ("dev-infra", "verification-skills", "core-ops"):
            self.assertEqual(self.version(name), "2.0.0")
        self.assertEqual(self.version("slack"), "1.0.0")
        self.assertEqual(self.version("@sjawhar/pi-envoy"), "1.0.0")
        self.assert_clean_lock()
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls()[6:], [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
        ])
        self.assert_clean_lock()

    def test_only_home_dotfiles_upgrades_marketplace_plugins(self) -> None:
        other = self.other_checkout()
        other_installed = other / "omp/plugins/installed_plugins.json"
        other_installed.write_text(self.installed_path.read_text())
        upgrades = [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
            ["plugin", "upgrade", "verification-skills@verification-skills"],
            ["plugin", "marketplace", "update", "core-ops"],
            ["plugin", "upgrade", "core-ops@core-ops"],
        ]
        with self.subTest(checkout="another clone"):
            self.assertEqual((other / FOLLOW.MARKETPLACE_LOCK).read_text(), self.want_lock)
            before = other_installed.read_text()
            lines = self.logged_run(1_000_000.0, repo=other, provision=other / "devbox/sami-devbox-provision")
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
            for name in ("dev-infra", "verification-skills", "core-ops"):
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
        os.environ["FAKE_OMP_FAIL"] = "dev-infra,verification-skills"
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("dev-infra@verification-skills", why)
        self.assertIn("verification-skills@verification-skills", why)
        self.assertIn("exited 7", why)
        self.assertIn("upgrade failed midway", why)
        self.assertEqual(self.version("dev-infra"), "partial")
        self.assertEqual(self.version("verification-skills"), "partial")
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.assertEqual(self.calls()[-1], ["plugin", "upgrade", "core-ops@core-ops"])
        self.assert_clean_lock()

    def test_unregistered_plugin_is_skipped_silently_and_follow_stays_clean(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        del installed["plugins"]["dev-infra@verification-skills"]
        self.installed_path.write_text(json.dumps(installed))
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.head(), self.target)
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "verification-skills@verification-skills"],
            ["plugin", "marketplace", "update", "core-ops"],
            ["plugin", "upgrade", "core-ops@core-ops"],
        ])
        self.assertNotIn("dev-infra@verification-skills", json.loads(self.installed_path.read_text())["plugins"])
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.assert_clean_lock()

    def test_ambiguous_marketplace_source_is_reported_and_other_plugins_continue(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["verification-skills@another-source"] = installed["plugins"]["verification-skills@verification-skills"]
        self.installed_path.write_text(json.dumps(installed))
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("omp marketplace plugin verification-skills has no unique installed marketplace", messages[0])
        self.assertIn("source", messages[0])
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.assertFalse(any(args[:2] == ["plugin", "upgrade"] and args[2].startswith("verification-skills@") for args in self.calls()))
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assert_clean_lock()

    def test_catalog_below_the_entry_is_a_tool_failure(self) -> None:
        self.take_upstream()
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "dev-infra": "1.5.0", "verification-skills": "2.0.0", "core-ops": "2.0.0",
        })
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("dev-infra", why)
        self.assertIn("1.5.0", why)
        self.assertIn("2.0.0", why)
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.assert_clean_lock()

    def test_installed_above_the_entry_runs_no_omp_command(self) -> None:
        self.take_upstream()
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = "2.1.0"
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertFalse(
            any(
                "dev-infra" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_upgrade_to_a_version_above_the_entry_passes(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["dev-infra"]["version"] = "0.3.1"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = "0.3.0"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "dev-infra": "0.3.2", "verification-skills": "2.0.0", "core-ops": "2.0.0",
        })

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "marketplace", "update", "verification-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "dev-infra@verification-skills"], self.calls())
        self.assertEqual(self.version("dev-infra"), "0.3.2")
        self.assert_clean_lock()

    def test_numeric_components_compare_as_numbers(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["dev-infra"]["version"] = "0.3.9"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = "0.3.10"
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertFalse(
            any(
                "dev-infra" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_a_version_that_is_not_dotted_numbers_needs_equality(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["dev-infra"]["version"] = "0.3.1"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = "0.3.1-beta"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "dev-infra": "0.3.1", "verification-skills": "2.0.0", "core-ops": "2.0.0",
        })

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "upgrade", "dev-infra@verification-skills"], self.calls())
        self.assertEqual(self.version("dev-infra"), "0.3.1")
        self.assert_clean_lock()

        wanted["plugins"]["dev-infra"]["version"] = "2.0.0"
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = "partial"
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({"dev-infra": "partial"})
        calls_before = len(self.calls())

        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("dev-infra", why)
        self.assertIn("partial", why)
        self.assertEqual(self.calls()[calls_before:], [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
        ])
        self.assert_clean_lock()

    def test_a_version_that_is_not_a_string_is_upgraded(self) -> None:
        self.take_upstream()
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = None
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertIn(["plugin", "marketplace", "update", "verification-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "dev-infra@verification-skills"], self.calls())
        self.assertEqual(self.version("dev-infra"), "2.0.0")
        self.assert_clean_lock()

    def test_reordered_non_string_value_needs_no_omp_command(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["dev-infra"]["version"] = {"a": 1, "b": 2}
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = {"b": 2, "a": 1}
        self.installed_path.write_text(json.dumps(installed))

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")

        self.assertFalse(
            any(
                "dev-infra" in argument
                for args in self.calls()
                for argument in args
            )
        )
        self.assert_clean_lock()

    def test_unequal_non_string_value_is_reported_after_upgrade(self) -> None:
        wanted = json.loads(self.want_lock)
        wanted["plugins"]["dev-infra"]["version"] = {"a": 2}
        self.commit_wanted_lock(wanted)
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"][0]["version"] = {"a": 1}
        self.installed_path.write_text(json.dumps(installed))
        os.environ["FAKE_OMP_VERSIONS"] = json.dumps({
            "dev-infra": {"a": 1},
            "verification-skills": "2.0.0",
            "core-ops": "2.0.0",
        })

        why = FOLLOW.install_tools(self.repo, self.options())

        self.assertIn(["plugin", "marketplace", "update", "verification-skills"], self.calls())
        self.assertIn(["plugin", "upgrade", "dev-infra@verification-skills"], self.calls())
        self.assertIn(
            'dev-infra@verification-skills\'s installed record holds {"a": 1}, '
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
        os.environ["FAKE_OMP_UPDATE_FAIL"] = "verification-skills"
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("catalog refresh failed", why)
        self.assertIn("exited 8", why)
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "marketplace", "add", fake_omp.TEAM_SOURCE],
            ["plugin", "marketplace", "update", "core-ops"],
            ["plugin", "upgrade", "core-ops@core-ops"],
        ])
        self.assertEqual(self.version("dev-infra"), "1.0.0")
        self.assertEqual(self.version("core-ops"), "2.0.0")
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
        os.environ["FAKE_OMP_FAIL"] = "dev-infra"
        messages = self.run_follow()
        self.assertEqual(self.head(), self.target)
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", messages[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("dev-infra@verification-skills", messages[0])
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
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
        ])
        self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual(len(self.calls()), 9)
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
        os.environ["FAKE_OMP_FAIL"] = "dev-infra"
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
    def time_out_only_the_dev_infra_upgrade(self) -> Iterator[None]:
        run_command = FOLLOW.run_command

        def run(
            argv: list[str], cwd: Path, timeout: float, *,
            clear_omp_profiles: bool = False, environment: dict[str, str] | None = None,
        ) -> tuple[int, str, str]:
            if argv[1:] == ["plugin", "upgrade", "dev-infra@verification-skills"]:
                timeout = 1.5
            return run_command(argv, cwd, timeout, clear_omp_profiles=clear_omp_profiles, environment=environment)

        with unittest.mock.patch.object(FOLLOW, "run_command", side_effect=run):
            yield

    def test_timeout_kills_delayed_child_before_restoring_lock(self) -> None:
        self.take_upstream()
        marker = self.home.parent / "timeout-child.json"
        os.environ["FAKE_OMP_HANG"] = "dev-infra"
        os.environ["FAKE_OMP_MARKER"] = str(marker)
        with self.time_out_only_the_dev_infra_upgrade():
            why = FOLLOW.install_tools(self.repo, self.options())
        self.assertIn("timed out", why)
        self.assertEqual(self.version("core-ops"), "2.0.0")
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
            self.assertEqual(self.version("dev-infra"), "1.0.0")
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
        self.assertEqual(self.version("dev-infra"), "2.0.0")
        self.assertEqual(self.calls(), [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
            ["plugin", "upgrade", "verification-skills@verification-skills"],
            ["plugin", "marketplace", "update", "core-ops"],
            ["plugin", "upgrade", "core-ops@core-ops"],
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
        os.environ["FAKE_OMP_HANG"] = "dev-infra"
        os.environ["FAKE_OMP_MARKER"] = str(marker)
        with (
            self.time_out_only_the_dev_infra_upgrade(),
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
        self.assertEqual(failed_calls[:3], [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
        ])
        retry_verification = self.version("verification-skills") != "2.0.0"
        retry_core_ops = self.version("core-ops") != "2.0.0"
        os.environ["FAKE_OMP_HANG"] = ""
        (self.repo / FOLLOW.MARKETPLACE_LOCK).write_text(self.want_lock)
        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assertEqual(self.version("dev-infra"), "2.0.0")
        expected = [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
        ]
        if retry_verification:
            expected.append(["plugin", "upgrade", "verification-skills@verification-skills"])
        if retry_core_ops:
            expected.extend([["plugin", "marketplace", "update", "core-ops"], ["plugin", "upgrade", "core-ops@core-ops"]])
        self.assertEqual(self.calls()[len(failed_calls):], expected)
        self.assertEqual(self.version("verification-skills"), "2.0.0")
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.wait_for_child_write_window(marker)

    def test_invalid_output_bytes_report_failure_and_follow_keeps_going(self) -> None:
        os.environ["FAKE_OMP_INVALID_BYTES"] = "dev-infra"
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("dev-infra@verification-skills", messages[0])
        self.assertIn("exited 7", messages[0])
        self.assertIn("\ufffd", messages[0])
        self.assertEqual(self.version("dev-infra"), "2.0.0")
        self.assertEqual(self.version("core-ops"), "2.0.0")
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        self.assert_clean_lock()

    def test_malformed_plugin_record_does_not_stop_later_plugins(self) -> None:
        installed = json.loads(self.installed_path.read_text())
        installed["plugins"]["dev-infra@verification-skills"] = [42]
        self.installed_path.write_text(json.dumps(installed))
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("dev-infra", messages[0])
        self.assertEqual(self.version("core-ops"), "2.0.0")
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
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
        ])
        self.assert_clean_lock()


S = fake_omp.TEAM_SOURCE
A = fake_omp.OLD_NAME
B = fake_omp.NEW_NAME
O = fake_omp.OTHER_NAME
FOUR = fake_omp.TEAM_PLUGINS
FIXTURES = Path(__file__).resolve().with_name("omp-marketplace-list")
MODE_FAILURE = "dotfiles-follow: team catalog: "
GUARD = 120

LIST = ["plugin", "marketplace", "list"]
ADD = ["plugin", "marketplace", "add", S]


def update(name: str) -> list[str]:
    return ["plugin", "marketplace", "update", name]


def remove(name: str) -> list[str]:
    return ["plugin", "marketplace", "remove", name]


def install(ident: str) -> list[str]:
    return ["plugin", "install", ident]


def uninstall(ident: str) -> list[str]:
    return ["plugin", "uninstall", ident]


def upgrade(ident: str) -> list[str]:
    return ["plugin", "upgrade", ident]


def at(name: str, version: str = "0.2.0", plugins: tuple[str, ...] = FOUR) -> dict[str, str]:
    """Installed records: each of PLUGINS as <plugin>@NAME at VERSION."""
    return {ident: version for ident in fake_omp.ids(name, plugins)}


def failure_blocks(text: str, starts) -> list[str]:
    """Each failure in TEXT: a line for which STARTS is true, and the indented lines after it."""
    blocks: list[str] = []
    for line in text.splitlines():
        if starts(line):
            blocks.append(line)
        elif blocks and line[:1].isspace():
            blocks[-1] += "\n" + line
    return blocks


class Run:
    """One run of the step: its exit status, its failures (failure_blocks) and what it printed."""

    def __init__(self, code: int, failures: list[str], out: str, err: str) -> None:
        self.code = code
        self.failures = failures
        self.out = out
        self.err = err

    def context(self) -> str:
        return f"exit {self.code}\nstdout:\n{self.out}\nstderr:\n{self.err}"


class MarketplaceList(unittest.TestCase):
    """marketplace_registrations reads the pin's own output of `omp plugin marketplace list` (P1 to
    P5 of INFRA-5366's plan), and the fake omp prints those bytes for the same registrations."""

    @staticmethod
    def fixture(name: str) -> str:
        return (FIXTURES / name).read_text()

    def test_p1_no_registration(self) -> None:
        self.assertEqual(FOLLOW.marketplace_registrations(self.fixture("none.txt")), [])

    def test_p2_one_registration(self) -> None:
        self.assertEqual(FOLLOW.marketplace_registrations(self.fixture("one.txt")), [(A, S)])

    def test_p3_two_registrations_in_list_order(self) -> None:
        self.assertEqual(FOLLOW.marketplace_registrations(self.fixture("two.txt")), [(A, S), (B, S)])

    def test_p4_two_registrations_in_colour(self) -> None:
        self.assertEqual(FOLLOW.marketplace_registrations(self.fixture("two-color.txt")), [(A, S), (B, S)])

    def test_p5_text_of_no_known_shape_raises(self) -> None:
        for text in (
            "",
            "\n",
            "omp: unknown command\n",
            "No marketplaces configured\n",
            "Configured Marketplaces:\n\n",
            f"Configured Marketplaces:\n\n  {A}\n",
            f"Configured Marketplaces:\n\n  {A}  {S}",
            f"Configured Marketplaces:\n  {A}  {S}\n",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    FOLLOW.marketplace_registrations(text)

    def test_the_fake_lists_the_pins_bytes(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        omp = fake_omp.write(root / "omp")
        for name, registrations in (("none.txt", []), ("one.txt", [[A, S]]), ("two.txt", [[A, S], [B, S]])):
            with self.subTest(fixture=name):
                state = root / f"{name}.json"
                fake_omp.write_state(state, {"registrations": registrations})
                done = subprocess.run(
                    [str(omp), *LIST],
                    env={"PATH": os.environ["PATH"], "FAKE_OMP_STATE": str(state), "FAKE_OMP_LOG": str(root / "calls")},
                    capture_output=True, check=True, timeout=GUARD, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(done.stdout, (FIXTURES / name).read_bytes())


class TeamCatalogStep(unittest.TestCase):
    """The team catalog step of dotfiles-follow: the rows of the state table of INFRA-5366's plan.

    Each run gets a machine of its own: a git repository holding the lock (fake_omp.TEAM_LOCK), with
    the fake omp of fake_omp.py as its shims/omp and as `omp` on PATH, the row's installed records,
    and the fake's state (its registrations and the catalog's current name). A run is the mode as a
    subprocess, `dotfiles-follow --team-catalog --repo <checkout>` (F, the sync's call) or with
    --installer (I, installers/omp.sh's call), or follow's own run, install_marketplace_plugins, in
    this process. A row asserts the exact Oh My Pi calls, the installed records and registrations
    after the run, its failures and exit status, and that the lock holds HEAD's bytes after it."""

    # The version agent-infra's catalog entry and plugin manifest state in with_replacement; None
    # states none, as theorem-labs/agent-infra#21861 publishes them.
    REPLACEMENT_VERSION: str | None = "2.0.0"

    @property
    def replacement_record(self) -> str:
        """The version Oh My Pi records for agent-infra installed from with_replacement's catalog."""
        return self.REPLACEMENT_VERSION or "0.0.0"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fakebin = fake_omp.write(self.root / "bin" / "omp").parent
        self.config = self.root / "config"
        home = self.root / "home"
        home.mkdir()
        self.machines = 0
        self.env = {
            "PATH": os.pathsep.join([str(self.fakebin), str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(self.config),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }

    def git(self, repo: Path, *args: str) -> bytes:
        return subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True, capture_output=True).stdout

    def machine(
        self,
        installed: dict[str, str],
        registrations: list[tuple[str, str]],
        catalog: str,
        versions: dict[str, str] | None = None,
        **state: object,
    ) -> SimpleNamespace:
        """A machine whose Oh My Pi holds INSTALLED ({ID: version}) and REGISTRATIONS, in order,
        while the team catalog is now named CATALOG and gives VERSIONS (0.2.0 for a plugin it does
        not name); STATE is more of the fake's state."""
        self.machines += 1
        root = self.root / f"machine-{self.machines}"
        repo = root / "dotfiles"
        fake_omp.write(repo / "shims" / "omp")
        lock = repo / FOLLOW.MARKETPLACE_LOCK
        lock.parent.mkdir(parents=True)
        lock.write_text(fake_omp.TEAM_LOCK)
        (repo / ".gitignore").write_text("omp/plugins/installed_plugins.json\nomp/plugins/cache/\n")
        self.git(repo, "init", "-q")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "a machine")
        fake_omp.write_installed(lock.parent / "installed_plugins.json", installed)
        state_path = root / "omp-state.json"
        fake_omp.write_state(state_path, {
            "registrations": [list(entry) for entry in registrations],
            "catalogs": {S: {"name": catalog, "versions": versions or {}}},
            **state,
        })
        log = root / "omp-calls.jsonl"
        env = {**self.env, "FAKE_OMP_STATE": str(state_path), "FAKE_OMP_LOG": str(log)}
        return SimpleNamespace(repo=repo, lock=lock, state=state_path, log=log, env=env)

    @staticmethod
    def calls(machine: SimpleNamespace) -> list[list[str]]:
        return fake_omp.read_args(machine.log)

    @staticmethod
    def installed(machine: SimpleNamespace) -> dict[str, object]:
        return fake_omp.read_installed(machine.lock.parent / "installed_plugins.json")

    @staticmethod
    def registrations(machine: SimpleNamespace) -> list[list[str]]:
        return fake_omp.read_registrations(machine.state)

    def assert_lock_at_head(self, machine: SimpleNamespace) -> None:
        self.assertEqual(machine.lock.read_bytes(), self.git(machine.repo, "show", f"HEAD:{FOLLOW.MARKETPLACE_LOCK}"))

    def mode(self, machine: SimpleNamespace, *flags: str, env: dict[str, str] | None = None) -> Run:
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--team-catalog", *flags, "--repo", str(machine.repo)],
            env=env or machine.env, capture_output=True, text=True, timeout=GUARD, stdin=subprocess.DEVNULL,
        )
        return Run(done.returncode, failure_blocks(done.stderr, lambda line: line.startswith(MODE_FAILURE)), done.stdout, done.stderr)

    def follow(self, machine: SimpleNamespace) -> Run:
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, machine.env, clear=True), redirect_stdout(out):
            why = FOLLOW.install_marketplace_plugins(machine.repo, 60.0)
        return Run(1 if why else 0, failure_blocks(why, lambda line: not line[:1].isspace()), out.getvalue(), why)

    def run_as(self, kind: str, machine: SimpleNamespace) -> Run:
        if kind == "F":
            return self.mode(machine)
        if kind == "I":
            return self.mode(machine, "--installer")
        return self.follow(machine)

    def assert_run(
        self,
        machine: SimpleNamespace,
        run: Run,
        calls: list[list[str]],
        installed: Mapping[str, object],
        registrations: list[tuple[str, str]],
        failures: tuple[tuple[str, ...], ...] = (),
    ) -> None:
        """RUN made exactly CALLS and left INSTALLED and REGISTRATIONS; it reported one failure for
        each entry of FAILURES, holding each of the entry's words, and exited 1 when there was one,
        else 0; and the lock holds HEAD's bytes."""
        self.assertEqual(self.calls(machine), calls, run.context())
        self.assertEqual(self.installed(machine), installed, run.context())
        self.assertEqual(self.registrations(machine), [list(entry) for entry in registrations], run.context())
        self.assertEqual(len(run.failures), len(failures), run.context())
        for block, words in zip(run.failures, failures):
            for word in words:
                self.assertIn(word, block, run.context())
        self.assertEqual(run.code, 1 if failures else 0, run.context())
        self.assert_lock_at_head(machine)

    def with_replacement(self, machine: SimpleNamespace, *, retired: bool = True) -> None:
        state = fake_omp.read_state(machine.state)
        team = state["catalogs"][S]
        team["versions"].update(engineering="2.0.0", **{"dev-infra": "2.0.0"})
        if retired:
            team["manifest_only"] = ["engineering", "dev-infra"]
        state["catalogs"]["theorem-labs/agent-infra"] = {
            "name": "agent-infra", "versions": {"agent-infra": self.REPLACEMENT_VERSION},
        }
        fake_omp.write_state(machine.state, state)

    def test_replacement_failure_leaves_legacy_records_untouched(self) -> None:
        ident = "agent-infra@agent-infra"
        for failure, command in (
            ("install", "install"), ("install_noop", "install"),
            ("enable", "enable"), ("enable_noop", "enable"),
        ):
            with self.subTest(failure=failure):
                machine = self.machine(at(B), [(B, S)], B, fail={failure: [ident]})
                self.with_replacement(machine)
                records = machine.lock.parent / "installed_plugins.json"
                before = json.loads(records.read_text())["plugins"]

                run = self.mode(machine)

                self.assertEqual(run.code, 1, run.context())
                self.assertIn(f"plugin {command} {ident}", run.err)
                after = json.loads(records.read_text())["plugins"]
                self.assertEqual({key: rows for key, rows in after.items() if key != ident}, before)
                self.assertEqual(self.calls(machine)[-1], ["plugin", command, ident, "--scope=user"])
                self.assert_lock_at_head(machine)

    def test_refresh_of_populated_catalog_does_not_install_replacement(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine, retired=False)
        self.assert_run(machine, self.mode(machine), [LIST, update(B)], at(B), [(B, S)])

    def test_manifest_only_release_does_not_remove_older_catalog_ids(self) -> None:
        machine = self.machine(at(A), [(A, S)], B)
        self.with_replacement(machine)
        self.assert_run(
            machine, self.mode(machine), [
                LIST, update(A), ADD, LIST, uninstall(f"verification@{A}"),
                uninstall(f"tasks@{A}"), install(f"verification@{B}"), install(f"tasks@{B}"),
            ],
            {**at(A, plugins=("engineering", "dev-infra")), **at(B, plugins=("verification", "tasks"))},
            [(A, S), (B, S)], (("keeping", f"engineering@{A}", f"dev-infra@{A}"),),
        )

    def test_manifest_only_release_upgrades_selected_installs_after_enable(self) -> None:
        producer = "agent-infra@agent-infra"
        unrelated = f"sample@{O}"
        existing = {**at(B), unrelated: "0.1.0"}
        registrations = [(B, S), (O, fake_omp.OTHER_SOURCE)]
        machine = self.machine(existing, registrations, B)
        self.with_replacement(machine)
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        legacy = machine.repo / "legacy"
        skill = legacy / "skills/sample/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("Installed skill from the old release\n")
        manifest = legacy / ".claude-plugin/plugin.json"
        manifest.parent.mkdir()
        manifest.write_text('{"name":"engineering","version":"2.0.0"}')
        project = {"scope": "project", "version": "3.0.0"}
        records["plugins"][f"engineering@{B}"] = [
            project, {"scope": "user", "version": "2.0.0", "installPath": str(legacy), "enabled": False},
        ]
        records_path.write_text(json.dumps(records))
        wanted = {**existing, producer: self.replacement_record, f"engineering@{B}": "3.0.0", f"dev-infra@{B}": "2.0.0"}
        registered = [*registrations, ("agent-infra", "theorem-labs/agent-infra")]

        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), ["plugin", "marketplace", "add", "theorem-labs/agent-infra"],
            LIST, [*install(producer), "--scope=user"], ["plugin", "enable", producer, "--scope=user"],
            [*upgrade(f"engineering@{B}"), "--scope=user"],
            [*upgrade(f"dev-infra@{B}"), "--scope=user"],
        ], wanted, registered)
        project_now, user_now = json.loads(records_path.read_text())["plugins"][f"engineering@{B}"]
        self.assertEqual(project_now, project)
        self.assertEqual(user_now["version"], "2.0.0")
        self.assertFalse(user_now["enabled"])
        self.assertFalse(list(Path(user_now["installPath"]).rglob("SKILL.md")))
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"),
        ], wanted, registered)

    def test_a_manifest_only_legacy_copy_outside_the_cache_is_not_upgraded(self) -> None:
        """A user record of engineering at its manifest-only release whose installPath is an
        absolute directory outside Oh My Pi's cache of copies, holding no skill: it is current, as
        before agent-infra's copies had to be in that cache, and gets no upgrade."""
        producer = "agent-infra@agent-infra"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        legacy = machine.repo / "legacy"
        manifest = legacy / ".claude-plugin/plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"name":"engineering","version":"2.0.0"}')
        records["plugins"][f"engineering@{B}"] = [
            {"scope": "user", "version": "2.0.0", "installPath": str(legacy), "enabled": False},
        ]
        records_path.write_text(json.dumps(records))

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertIn([*install(producer), "--scope=user"], self.calls(machine))
        self.assertNotIn([*upgrade(f"engineering@{B}"), "--scope=user"], self.calls(machine))
        user_now, = json.loads(records_path.read_text())["plugins"][f"engineering@{B}"]
        self.assertEqual(user_now["installPath"], str(legacy))

    def test_a_legacy_record_whose_enabled_is_null_stays_on_after_its_upgrade(self) -> None:
        """A user record of engineering holding "enabled": null, which Oh My Pi 18.18.6's loader
        counts as on: its upgrade drops the key, which is still on, so the step does not report a
        changed enabled state."""
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        records["plugins"][f"engineering@{B}"][0]["enabled"] = None
        records_path.write_text(json.dumps(records))

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertIn([*upgrade(f"engineering@{B}"), "--scope=user"], self.calls(machine))
        user_now, = json.loads(records_path.read_text())["plugins"][f"engineering@{B}"]
        self.assertNotIn("enabled", user_now)

    def test_installer_installs_manifest_only_plugin_in_user_scope(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        path = machine.lock.parent / "installed_plugins.json"
        installed = json.loads(path.read_bytes())
        ident = f"engineering@{B}"
        project = {"scope": "project", "version": "1.0.0"}
        installed["plugins"][ident] = [project]
        path.write_text(json.dumps(installed))

        result = self.mode(machine, "--installer")

        self.assertEqual(result.code, 0, result.context())
        self.assertIn([*install(ident), "--scope=user"], self.calls(machine))
        project_now, user_now = json.loads(path.read_bytes())["plugins"][ident]
        self.assertEqual(project_now, project)
        self.assertEqual((user_now["scope"], user_now["version"]), ("user", "2.0.0"))

    def test_release_with_non_skill_payload_is_not_manifest_only(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["manifest_only"] = ["engineering"]
        fake_omp.write_state(machine.state, state)
        command = machine.lock.parent / "cache/marketplaces" / B / "plugins/engineering/commands/run.md"
        command.parent.mkdir(parents=True)
        command.write_text("Synthetic command\n")

        self.assert_run(machine, self.mode(machine), [LIST, update(B)], at(B), [(B, S)])

    def test_failed_replacement_upgrade_does_not_upgrade_legacy(self) -> None:
        producer = "agent-infra@agent-infra"
        installed = {**at(B), producer: "1.0.0"}
        machine = self.machine(installed, [(B, S), ("agent-infra", "theorem-labs/agent-infra")], B)
        self.with_replacement(machine)
        result = self.mode(machine, env={**machine.env, "FAKE_OMP_FAIL": "agent-infra"})
        self.assertEqual(result.code, 1, result.context())
        self.assertIn(f"plugin upgrade {producer}", result.err)
        self.assertEqual(self.calls(machine)[-1], ["plugin", "upgrade", producer, "--scope=user"])
        self.assertEqual(self.installed(machine), {**installed, producer: "partial"})
        self.assert_lock_at_head(machine)

    def test_replacement_whose_package_changed_at_the_same_version_is_upgraded_once(self) -> None:
        """agent-infra's catalog package changes and its version does not, as at each agent-infra
        commit once the catalog states none: the run upgrades it into a new copy, keeps the old
        one, as Oh My Pi does at an unchanged version, and enables the new record, from which Oh
        My Pi's upgrade dropped `"enabled": true`. The next run, with nothing changed, runs no
        plugin command, since each upgrade at an unchanged version leaves another copy."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        first = self.mode(machine)
        self.assertEqual(first.code, 0, first.context())
        records_path = machine.lock.parent / "installed_plugins.json"
        old = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"])
        state = fake_omp.read_state(machine.state)
        state["catalogs"]["theorem-labs/agent-infra"]["skills"] = {"agent-infra": "Changed skill\n"}
        fake_omp.write_state(machine.state, state)
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
            ["plugin", "enable", producer, "--scope=user"],
        ], wanted, registered)
        record = json.loads(records_path.read_text())["plugins"][producer][0]
        self.assertEqual(Path(record["installPath"], "skills/sample/SKILL.md").read_text(), "Changed skill\n")
        fresh = Path(record["installPath"])
        self.assertNotEqual(fresh, old)
        self.assertEqual((fresh.parent, fresh.name.partition("@")[0]), (old.parent, old.name))
        self.assertEqual((old / "skills/sample/SKILL.md").read_text(), "Synthetic skill\n")
        self.assertIs(record["enabled"], True)
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_warm_replacement_below_the_catalog_takes_its_package_and_then_stays(self) -> None:
        """A box warm at agent-infra 1.0.20, whose copy holds every skill the catalog's package
        holds, gets that package; with no catalog version Oh My Pi then records 0.0.0. A second run
        changes nothing."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine({**at(B), producer: "1.0.20"}, registered, B)
        self.with_replacement(machine)
        warm = machine.lock.parent / "cache/plugins/agent-infra___agent-infra___1.0.20"
        (warm / "skills/sample").mkdir(parents=True)
        (warm / "skills/sample/SKILL.md").write_text("Synthetic skill\n")
        (warm / ".claude-plugin").mkdir()
        (warm / ".claude-plugin/plugin.json").write_text('{"name": "agent-infra", "version": "1.0.20"}\n')
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        records["plugins"][producer] = [{"scope": "user", "version": "1.0.20", "installPath": str(warm), "enabled": True}]
        records_path.write_text(json.dumps(records))
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
            ["plugin", "enable", producer, "--scope=user"],
            [*upgrade(f"engineering@{B}"), "--scope=user"], [*upgrade(f"dev-infra@{B}"), "--scope=user"],
        ], wanted, registered)
        self.assertFalse(warm.exists(), "Oh My Pi removes the copy of the version it replaced")
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_replacement_catalog_version_that_is_empty_is_refused(self) -> None:
        producer = "agent-infra@agent-infra"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        state = fake_omp.read_state(machine.state)
        state["catalogs"]["theorem-labs/agent-infra"]["versions"] = {"agent-infra": ""}
        fake_omp.write_state(machine.state, state)
        records = machine.lock.parent / "installed_plugins.json"
        before = records.read_bytes()

        run = self.mode(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertEqual(len(run.failures), 1, run.context())
        self.assertIn(f'{producer} has an invalid catalog version: ""', run.failures[0])
        self.assertEqual(self.calls(machine)[-1], LIST)
        self.assertEqual(records.read_bytes(), before)
        self.assert_lock_at_head(machine)

    def test_a_local_lock_pin_for_the_replacement_never_upgrades_it(self) -> None:
        """A lock entry for agent-infra that the installed record does not meet, as an uncommitted
        local edit leaves (1.0.20 on a box whose catalog states no version, so Oh My Pi records
        0.0.0; 9.9.9 over this class's catalog version): the generic loop of
        install_marketplace_plugins does not upgrade agent-infra@agent-infra, which the team catalog
        step owns, on this run or any after it. That upgrade exits 1, since no install meets the
        entry, and leaves another copy in Oh My Pi's cache on every run. The run logs the entry and
        exits 0."""
        producer = "agent-infra@agent-infra"
        pin = "1.0.20" if self.REPLACEMENT_VERSION is None else "9.9.9"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        local = json.loads(machine.lock.read_text())
        local["plugins"]["agent-infra"] = {"version": pin, "enabledFeatures": None, "enabled": True}
        edited = (json.dumps(local, indent=2) + "\n").encode()
        machine.lock.write_bytes(edited)
        copies = machine.lock.parent / "cache/plugins"
        before = sorted(path.name for path in copies.iterdir())
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        for run_number in (1, 2):
            with self.subTest(run=run_number):
                machine.log.unlink()
                run = self.follow(machine)
                self.assertEqual(run.code, 0, run.context())
                self.assertEqual(self.calls(machine), [LIST, update(B), update("agent-infra")], run.context())
                self.assertEqual(self.installed(machine), wanted, run.context())
                self.assertEqual(sorted(path.name for path in copies.iterdir()), before, run.context())
                self.assertIn("has an entry for agent-infra", run.out)
                self.assertIn(f'"version": "{pin}"', run.out)
                self.assertEqual(machine.lock.read_bytes(), edited, run.context())

    def test_a_local_lock_pin_is_logged_against_the_user_record_after_a_project_record(self) -> None:
        """agent-infra's records list a project record at 10.0.0 before the user record the team
        catalog step keeps: the pin above the user record is logged, though the project record
        meets it, and nothing is upgraded."""
        producer = "agent-infra@agent-infra"
        pin = "1.0.20" if self.REPLACEMENT_VERSION is None else "9.9.9"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        records["plugins"][producer].insert(0, {"scope": "project", "version": "10.0.0"})
        records_path.write_text(json.dumps(records))
        local = json.loads(machine.lock.read_text())
        local["plugins"]["agent-infra"] = {"version": pin, "enabledFeatures": None, "enabled": True}
        machine.lock.write_text(json.dumps(local, indent=2) + "\n")

        machine.log.unlink()
        run = self.follow(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertEqual(self.calls(machine), [LIST, update(B), update("agent-infra")], run.context())
        self.assertIn("has an entry for agent-infra", run.out)
        self.assertIn(f'"version": "{pin}"', run.out)

    def test_a_catalog_version_the_manifest_contradicts_is_refused_before_any_install(self) -> None:
        """A catalog entry stating 10.0.0 over a plugin.json stating 9.8.7: Oh My Pi installs
        9.8.7, so no install can meet the entry. The step says which two versions disagree and
        runs no plugin command, instead of installing a copy it then refuses on every run."""
        producer = "agent-infra@agent-infra"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        state = fake_omp.read_state(machine.state)
        state["catalogs"]["theorem-labs/agent-infra"]["versions"] = {"agent-infra": "10.0.0"}
        state["catalogs"]["theorem-labs/agent-infra"]["manifest_versions"] = {"agent-infra": "9.8.7"}
        fake_omp.write_state(machine.state, state)
        records = machine.lock.parent / "installed_plugins.json"
        before = records.read_bytes()

        run = self.mode(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertEqual(len(run.failures), 1, run.context())
        self.assertIn(f"{producer}'s catalog entry states version 10.0.0", run.failures[0])
        self.assertIn('plugin.json states "9.8.7"', run.failures[0])
        self.assertEqual(self.calls(machine)[-2:], [["plugin", "marketplace", "add", "theorem-labs/agent-infra"], LIST])
        self.assertEqual(records.read_bytes(), before)
        self.assert_lock_at_head(machine)

    def test_an_installed_copy_that_lost_an_executable_bit_is_not_current(self) -> None:
        """A copy whose script lost every execute bit, or only its owner's (0655, which the owner
        cannot run), holds every byte of the catalog's package and is still stale: Oh My Pi copies
        a package's modes, and a skill that runs a script needs it. The run upgrades it once and
        then stays."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        for mode in (0o644, 0o655):
            with self.subTest(mode=oct(mode)):
                machine = self.machine(at(B), [(B, S)], B)
                self.with_replacement(machine)
                state = fake_omp.read_state(machine.state)
                state["catalogs"]["theorem-labs/agent-infra"]["executables"] = ["agent-infra"]
                fake_omp.write_state(machine.state, state)
                self.assertEqual(self.mode(machine).code, 0)
                records_path = machine.lock.parent / "installed_plugins.json"
                script = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"], "skills/sample/scripts/run.sh")
                self.assertTrue(os.access(script, os.X_OK))
                script.chmod(mode)
                self.assertFalse(os.access(script, os.X_OK))
                wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

                machine.log.unlink()
                self.assert_run(machine, self.mode(machine), [
                    LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
                    ["plugin", "enable", producer, "--scope=user"],
                ], wanted, registered)
                fresh = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"], "skills/sample/scripts/run.sh")
                self.assertTrue(os.access(fresh, os.X_OK))
                machine.log.unlink()
                self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_an_installed_copy_whose_manifest_is_not_a_file_is_not_current(self) -> None:
        """A copy whose .claude-plugin/plugin.json is a named pipe: reading it would block the run.
        The step does not open it, takes the copy as not current, upgrades it once and then stays."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        records_path = machine.lock.parent / "installed_plugins.json"
        manifest = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"], ".claude-plugin/plugin.json")
        manifest.unlink()
        os.mkfifo(manifest)
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
            ["plugin", "enable", producer, "--scope=user"],
        ], wanted, registered)
        fresh = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"], ".claude-plugin/plugin.json")
        self.assertTrue(fresh.is_file())
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_an_installed_copy_holding_a_link_to_the_catalog_is_not_current(self) -> None:
        """A copy whose skill is a symbolic link to the catalog's own file reads the same bytes
        and is not the package: Oh My Pi installs files, and the catalog's checkout is replaced on
        every fetch. The run upgrades it once and then stays."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        records_path = machine.lock.parent / "installed_plugins.json"
        copy = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"])
        skill = copy / "skills/sample/SKILL.md"
        catalog_file = machine.lock.parent / "cache/marketplaces/agent-infra/plugins/agent-infra/skills/sample/SKILL.md"
        self.assertEqual(skill.read_bytes(), catalog_file.read_bytes())
        skill.unlink()
        skill.symlink_to(catalog_file)
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
            ["plugin", "enable", producer, "--scope=user"],
        ], wanted, registered)
        fresh = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"], "skills/sample/SKILL.md")
        self.assertFalse(fresh.is_symlink())
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_a_catalog_package_holding_or_reached_through_a_link_is_refused(self) -> None:
        """The fetched agent-infra package holds a committed symbolic link, which the producer's
        own archive refuses, or the catalog commits the package directory itself as a link: the
        step names the link, after the catalog's fetch runs no plugin command for agent-infra, and
        the installed copy and the legacy records stay as they were."""
        producer = "agent-infra@agent-infra"
        for knob, named in (
            ("links", "holds a link or special file: skills/sample/linked.md"),
            ("linked_sources", "is reached through a link: plugins/agent-infra"),
        ):
            with self.subTest(catalog=knob):
                machine = self.machine(at(B), [(B, S)], B)
                self.with_replacement(machine)
                self.assertEqual(self.mode(machine).code, 0)
                state = fake_omp.read_state(machine.state)
                state["catalogs"]["theorem-labs/agent-infra"][knob] = ["agent-infra"]
                fake_omp.write_state(machine.state, state)
                records = machine.lock.parent / "installed_plugins.json"
                before = records.read_bytes()

                machine.log.unlink()
                run = self.mode(machine)

                self.assertEqual(run.code, 1, run.context())
                self.assertEqual(len(run.failures), 1, run.context())
                self.assertIn(f"{producer}'s package in the fetched catalog {named}", run.failures[0])
                self.assertEqual(self.calls(machine), [LIST, update(B), update("agent-infra")], run.context())
                self.assertEqual(records.read_bytes(), before)
                self.assert_lock_at_head(machine)

    def test_a_record_pointing_at_the_catalog_checkout_is_not_an_installed_copy(self) -> None:
        """A record whose installPath is the fetched catalog's own package, not a copy under Oh My
        Pi's cache of plugins: its files equal the catalog's, and it is still not installed. The
        run upgrades it into a copy of Oh My Pi's own."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        records_path = machine.lock.parent / "installed_plugins.json"
        records = json.loads(records_path.read_text())
        checkout = machine.lock.parent / "cache/marketplaces/agent-infra/plugins/agent-infra"
        records["plugins"][producer][0]["installPath"] = str(checkout)
        records_path.write_text(json.dumps(records))
        wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
            ["plugin", "enable", producer, "--scope=user"],
        ], wanted, registered)
        copy = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"])
        self.assertEqual(copy.parent, machine.lock.parent / "cache/plugins")
        self.assertTrue(checkout.is_dir(), "the fetched catalog's package stays as it is")

    def test_an_upgrade_that_leaves_the_wrong_files_stops_before_the_legacy_upgrades(self) -> None:
        """`omp plugin upgrade` exits 0 and its new copy holds a file the catalog's package does
        not: the step refuses the copy, upgrades no legacy plugin and changes no legacy record."""
        producer = "agent-infra@agent-infra"
        machine = self.machine(at(B), [(B, S)], B, fail={"upgrade_extra": [producer]})
        self.with_replacement(machine)
        self.assertEqual(self.mode(machine).code, 0)
        records_path = machine.lock.parent / "installed_plugins.json"
        state = fake_omp.read_state(machine.state)
        state["catalogs"]["theorem-labs/agent-infra"]["skills"] = {"agent-infra": "Changed skill\n"}
        fake_omp.write_state(machine.state, state)
        before = {key: rows for key, rows in json.loads(records_path.read_text())["plugins"].items() if key != producer}

        machine.log.unlink()
        run = self.mode(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertEqual(len(run.failures), 1, run.context())
        self.assertIn(f"`omp plugin upgrade {producer}` did not install", run.failures[0])
        self.assertIn("the fetched catalog's package", run.failures[0])
        self.assertEqual(self.calls(machine)[-1], [*upgrade(producer), "--scope=user"])
        after = {key: rows for key, rows in json.loads(records_path.read_text())["plugins"].items() if key != producer}
        self.assertEqual(after, before)
        self.assert_lock_at_head(machine)

    def test_a_replacement_record_with_no_install_path_is_reported_and_not_upgraded(self) -> None:
        """A user record of agent-infra with no installPath, or an empty one: Oh My Pi 18.18.6 does
        not load it, and its upgrade, its exact uninstall and a forced reinstall all fail on a
        record with none. The step names the record and runs no plugin command for it. Removing
        the record, as the failure says, lets the next run install it."""
        producer = "agent-infra@agent-infra"
        for case, path in (("missing", None), ("empty", "")):
            with self.subTest(installPath=case):
                machine = self.machine({**at(B), producer: "1.0.20"}, [(B, S)], B)
                self.with_replacement(machine)
                records_path = machine.lock.parent / "installed_plugins.json"
                records = json.loads(records_path.read_text())
                record = {"scope": "user", "version": "1.0.20", "enabled": True}
                if path is not None:
                    record["installPath"] = path
                records["plugins"][producer] = [record]
                records_path.write_text(json.dumps(records))
                before = records_path.read_bytes()

                run = self.mode(machine)

                self.assertEqual(run.code, 1, run.context())
                self.assertEqual(len(run.failures), 1, run.context())
                self.assertIn(f"holds a user record of {producer} whose installPath is {json.dumps(path)}", run.failures[0])
                self.assertIn("Remove the record from that file", run.failures[0])
                self.assertEqual(self.calls(machine)[-2:], [["plugin", "marketplace", "add", "theorem-labs/agent-infra"], LIST])
                self.assertEqual(records_path.read_bytes(), before)
                self.assert_lock_at_head(machine)

                del records["plugins"][producer]
                records_path.write_text(json.dumps(records))
                machine.log.unlink()
                again = self.mode(machine)
                self.assertEqual(again.code, 0, again.context())
                self.assertIn([*install(producer), "--scope=user"], self.calls(machine))
                self.assertEqual(self.installed(machine)[producer], self.replacement_record)

    def test_a_relative_or_linked_install_path_is_upgraded_into_a_copy(self) -> None:
        """A record whose installPath is relative, which Oh My Pi 18.18.6's upgrade rewrites as
        absolute, or names a copy directory that is itself a link to a copy with the same files:
        neither is a copy of Oh My Pi's own, so the run upgrades it once into one, and the next run
        changes nothing."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        for case in ("relative", "linked"):
            with self.subTest(installPath=case):
                machine = self.machine(at(B), [(B, S)], B)
                self.with_replacement(machine)
                self.assertEqual(self.mode(machine).code, 0)
                records_path = machine.lock.parent / "installed_plugins.json"
                records = json.loads(records_path.read_text())
                copy = Path(records["plugins"][producer][0]["installPath"])
                if case == "relative":
                    records["plugins"][producer][0]["installPath"] = str(copy.relative_to(machine.lock.parent))
                else:
                    linked = copy.with_name(f"{copy.name}@link01")
                    linked.symlink_to(copy)
                    records["plugins"][producer][0]["installPath"] = str(linked)
                records_path.write_text(json.dumps(records))
                wanted = {**at(B), producer: self.replacement_record, f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

                machine.log.unlink()
                self.assert_run(machine, self.mode(machine), [
                    LIST, update(B), update("agent-infra"), [*upgrade(producer), "--scope=user"],
                    ["plugin", "enable", producer, "--scope=user"],
                ], wanted, registered)
                fresh = Path(json.loads(records_path.read_text())["plugins"][producer][0]["installPath"])
                self.assertTrue(fresh.is_absolute())
                self.assertFalse(fresh.is_symlink())
                self.assertEqual(fresh.parent, machine.lock.parent / "cache/plugins")
                machine.log.unlink()
                self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_a_catalog_entry_whose_version_is_null_states_none(self) -> None:
        """An entry that holds "version": null, not an entry with no version key: the step takes it
        as stating none, and Oh My Pi records the copy at the plugin.json's version where it has
        one, else 0.0.0."""
        producer = "agent-infra@agent-infra"
        registered = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        state = fake_omp.read_state(machine.state)
        state["catalogs"]["theorem-labs/agent-infra"]["versions"] = {"agent-infra": None}
        state["catalogs"]["theorem-labs/agent-infra"]["explicit_null"] = ["agent-infra"]
        state["catalogs"]["theorem-labs/agent-infra"]["manifest_versions"] = {"agent-infra": "9.8.7"}
        fake_omp.write_state(machine.state, state)
        entry = machine.lock.parent / "cache/marketplaces/agent-infra/marketplace.json"
        wanted = {**at(B), producer: "9.8.7", f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0"}

        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), ["plugin", "marketplace", "add", "theorem-labs/agent-infra"], LIST,
            [*install(producer), "--scope=user"], ["plugin", "enable", producer, "--scope=user"],
            [*upgrade(f"engineering@{B}"), "--scope=user"], [*upgrade(f"dev-infra@{B}"), "--scope=user"],
        ], wanted, registered)
        self.assertIsNone(json.loads(entry.read_text())["plugins"][0]["version"])
        machine.log.unlink()
        self.assert_run(machine, self.mode(machine), [LIST, update(B), update("agent-infra")], wanted, registered)

    def test_replacement_preserves_uncommitted_lock_bytes(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        local = json.loads(machine.lock.read_text())
        local["settings"]["local"] = True
        edited = (json.dumps(local) + "\n").encode()
        machine.lock.write_bytes(edited)

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertIn("agent-infra@agent-infra", self.installed(machine))
        self.assertEqual(machine.lock.read_bytes(), edited)

    def test_catalog_commands_are_refused_while_another_run_locks_plugins(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        fd = os.open(machine.lock.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for kind in ("F", "I", "follow"):
                run = self.run_as(kind, machine)
                self.assertEqual(run.code, 1, run.context())
                self.assertIn("cannot lock", run.err.lower())
            self.assertEqual(self.calls(machine), [])
        finally:
            os.close(fd)
        self.assert_run(machine, self.mode(machine), [LIST, update(B)], at(B), [(B, S)])

    def test_st01_a_change_of_name_moves_the_four_to_the_new_name(self) -> None:
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine(at(A), [(A, S)], B)
                self.assert_run(machine, self.run_as(kind, machine), fake_omp.move_calls(A, B), at(B), [(B, S)])

    def test_st01b_the_pins_exit_1_for_an_install_the_lock_refuses_moves_the_same(self) -> None:
        machine = self.machine(at(A), [(A, S)], B, lock_refusal_exit=1)
        self.assert_run(machine, self.mode(machine), fake_omp.move_calls(A, B), at(B), [(B, S)])

    def test_st02_no_change_of_name_fetches_once_and_changes_nothing(self) -> None:
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine(at(A), [(A, S)], A)
                self.assert_run(machine, self.run_as(kind, machine), [LIST, update(A)], at(A), [(A, S)])

    def test_st03_a_failed_add_uninstalls_nothing_and_removes_no_registration(self) -> None:
        machine = self.machine(at(A), [(A, S)], B, fail={"add": True})
        self.assert_run(machine, self.mode(machine), [LIST, update(A), ADD], at(A), [(A, S)], ((
            f"plugin marketplace update {A}",
            f'Marketplace catalog name changed from "{A}" to "{B}"',
            f"plugin marketplace add {S}",
            f"git clone of {S} failed",
        ),))

    def test_st03b_a_failed_update_and_a_refused_add_uninstall_nothing(self) -> None:
        machine = self.machine(at(A), [(A, S)], A, fail={"update": [A]})
        self.assert_run(machine, self.mode(machine), [LIST, update(A), ADD], at(A), [(A, S)], ((
            f"plugin marketplace update {A}",
            f"git fetch of {S} failed",
            f"plugin marketplace add {S}",
            f'Marketplace "{A}" already exists',
        ),))

    def test_st04_a_failed_install_keeps_the_old_registration_and_the_other_installs_run(self) -> None:
        machine = self.machine(at(A), [(A, S)], B, fail={"install": [f"tasks@{B}"]})
        self.assert_run(
            machine, self.mode(machine), fake_omp.move_calls(A, B)[:-1], at(B, plugins=("verification", "engineering", "dev-infra")),
            [(A, S), (B, S)], ((f"tasks@{B}", f"plugin install tasks@{B}"),),
        )

    def test_st05_the_next_run_ends_the_move_through_the_new_registration(self) -> None:
        machine = self.machine(at(B, plugins=("verification", "engineering", "dev-infra")), [(A, S), (B, S)], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, update(A), update(B), install(f"tasks@{B}"), remove(A)], at(B), [(B, S)],
        )

    def test_st06_no_registration_and_none_of_the_four_fetches_nothing(self) -> None:
        machine = self.machine({}, [], B)
        run = self.mode(machine)
        self.assert_run(machine, run, [LIST], {}, [])
        self.assertIn(S, run.out)
        self.assertIn("nothing fetched", run.out)

    def test_st06i_the_installer_installs_the_four_on_a_machine_with_none(self) -> None:
        machine = self.machine({}, [], B)
        self.assert_run(
            machine, self.mode(machine, "--installer"), [LIST, ADD, LIST, *map(install, fake_omp.ids(B))], at(B), [(B, S)],
        )

    def test_st07_a_plugin_under_an_unregistered_name_is_moved(self) -> None:
        machine = self.machine({f"engineering@{A}": "0.2.0"}, [], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, ADD, LIST, uninstall(f"engineering@{A}"), *map(install, fake_omp.ids(B))],
            at(B), [(B, S)],
        )

    def other_repository_machine(self, catalog: str) -> SimpleNamespace:
        """ST8's start: v, t and e of the team catalog A, and dev-infra of O, a catalog of another
        repository; both registered, A first."""
        installed = {**at(A, plugins=("verification", "tasks", "engineering")), f"dev-infra@{O}": "0.2.0"}
        return self.machine(installed, [(A, S), (O, fake_omp.OTHER_SOURCE)], catalog)

    def test_st08_a_plugin_of_another_repository_is_not_moved(self) -> None:
        machine = self.other_repository_machine(A)
        before = self.installed(machine)
        self.assert_run(machine, self.mode(machine), [LIST, update(A)], before, [(A, S), (O, fake_omp.OTHER_SOURCE)])

    def test_st08i_the_installer_reports_the_install_a_plugin_of_another_repository_blocks(self) -> None:
        machine = self.other_repository_machine(A)
        before = self.installed(machine)
        self.assert_run(
            machine, self.mode(machine, "--installer"), [LIST, update(A), install(f"dev-infra@{A}")], before,
            [(A, S), (O, fake_omp.OTHER_SOURCE)], ((f"dev-infra@{A}", f"plugin install dev-infra@{A}"),),
        )

    def test_st08b_a_move_keeps_a_plugin_of_another_repository_and_the_old_registration(self) -> None:
        machine = self.other_repository_machine(B)
        three = ("verification", "tasks", "engineering")
        self.assert_run(
            machine, self.mode(machine),
            [LIST, update(A), ADD, LIST, *map(uninstall, fake_omp.ids(A, three)), *map(install, fake_omp.ids(B))],
            {**at(B, plugins=three), f"dev-infra@{O}": "0.2.0"}, [(A, S), (O, fake_omp.OTHER_SOURCE), (B, S)],
            ((f"dev-infra@{B}", f"plugin install dev-infra@{B}"),),
        )

    def test_st09_updates_go_in_list_order_until_one_succeeds(self) -> None:
        machine = self.machine({f"verification@{A}": "0.2.0", **at(B, plugins=FOUR[1:])}, [(A, S), (B, S)], B)
        self.assert_run(
            machine, self.mode(machine),
            [LIST, update(A), update(B), uninstall(f"verification@{A}"), install(f"verification@{B}"), remove(A)],
            at(B), [(B, S)],
        )

    def test_st10_a_plugin_whose_old_registration_is_gone_is_moved(self) -> None:
        installed = {f"engineering@{A}": "0.2.0", **at(B, plugins=("verification", "tasks", "dev-infra"))}
        machine = self.machine(installed, [(B, S)], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, update(B), uninstall(f"engineering@{A}"), install(f"engineering@{B}")],
            at(B), [(B, S)],
        )

    def test_st11_a_failed_uninstall_installs_that_plugin_nowhere_and_the_others_go_on(self) -> None:
        machine = self.machine(at(A), [(A, S)], B, fail={"uninstall": [f"tasks@{A}"]})
        self.assert_run(
            machine, self.mode(machine),
            [
                LIST, update(A), ADD, LIST, *map(uninstall, fake_omp.ids(A)),
                *map(install, fake_omp.ids(B, ("verification", "engineering", "dev-infra"))),
            ],
            {f"tasks@{A}": "0.2.0", **at(B, plugins=("verification", "engineering", "dev-infra"))},
            [(A, S), (B, S)], ((f"tasks@{A}", f"plugin uninstall tasks@{A}"),),
        )

    def test_st12_an_install_that_exits_0_and_installs_nothing_is_a_failure(self) -> None:
        machine = self.machine(at(A), [(A, S)], B, fail={"install_noop": [f"tasks@{B}"]})
        self.assert_run(
            machine, self.mode(machine), fake_omp.move_calls(A, B)[:-1], at(B, plugins=("verification", "engineering", "dev-infra")),
            [(A, S), (B, S)], ((f"tasks@{B}", f"plugin install tasks@{B}", "exited 0"),),
        )

    def test_st13_a_moved_plugin_below_the_lock_is_a_failure(self) -> None:
        below = (f"engineering@{B} is 0.0.9, below 0.1.0",)
        move = fake_omp.move_calls(A, B)
        for kind, calls in (("F", move), ("I", [*move, upgrade(f"engineering@{B}")])):
            with self.subTest(run=kind):
                machine = self.machine(at(A), [(A, S)], B, versions={"engineering": "0.0.9"})
                self.assert_run(
                    machine, self.run_as(kind, machine), calls, {**at(B), f"engineering@{B}": "0.0.9"}, [(B, S)], (below,),
                )

    def test_st14_a_plugin_below_the_lock_is_upgraded_by_the_installer_and_follow_only(self) -> None:
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine({**at(A), f"engineering@{A}": "0.0.5"}, [(A, S)], A)
                run = self.run_as(kind, machine)
                if kind == "F":
                    self.assert_run(machine, run, [LIST, update(A)], {**at(A), f"engineering@{A}": "0.0.5"}, [(A, S)])
                else:
                    self.assert_run(machine, run, [LIST, update(A), upgrade(f"engineering@{A}")], at(A), [(A, S)])

    def test_st15_a_second_run_after_the_move_changes_nothing(self) -> None:
        for kind in ("F", "I"):
            with self.subTest(run=kind):
                machine = self.machine(at(B), [(B, S)], B)
                self.assert_run(machine, self.run_as(kind, machine), [LIST, update(B)], at(B), [(B, S)])

    def test_full_tools_preserves_valid_uncommitted_lock_bytes(self) -> None:
        machine = self.machine(at(A), [(A, S)], A)
        original = machine.lock.read_bytes() + b"\n"
        machine.lock.write_bytes(original)
        run = self.follow(machine)
        self.assertEqual((run.code, self.calls(machine)), (0, [LIST, update(A)]), run.context())
        self.assertEqual(machine.lock.read_bytes(), original)

    def test_st16b_the_syncs_call_keeps_an_uncommitted_edit_of_the_lock_when_nothing_moves(self) -> None:
        machine = self.machine(at(A), [(A, S)], A)
        edited = fake_omp.TEAM_LOCK.replace('"settings": {}', '"settings": {"edited": "by a session"}').encode()
        self.assertNotEqual(edited, fake_omp.TEAM_LOCK.encode())
        machine.lock.write_bytes(edited)
        run = self.mode(machine)
        self.assertEqual(self.calls(machine), [LIST, update(A)], run.context())
        self.assertEqual((run.code, run.failures), (0, []), run.context())
        self.assertEqual(self.installed(machine), at(A))
        self.assertEqual(machine.lock.read_bytes(), edited)

    def test_st17_sigterm_kills_the_running_command_and_puts_the_lock_back(self) -> None:
        marker = self.root / "install.pid"
        machine = self.machine(
            at(A), [(A, S)], B, sleep={"args": install(f"tasks@{B}"), "seconds": 3 * GUARD, "marker": str(marker)},
        )
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--team-catalog", "--repo", str(machine.repo)],
            env=machine.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        fake = 0
        try:
            deadline = time.monotonic() + GUARD
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if not marker.exists():
                proc.kill()
                out, err = proc.communicate()
                self.fail(f"the mode never reached the second install (exit {proc.returncode}):\n{out}{err}")
            fake = json.loads(marker.read_text())["pid"]
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=GUARD)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
        try:
            self.assertEqual(proc.returncode, 143, out + err)
            with self.assertRaises(ProcessLookupError, msg="the fake's process group outlived the mode"):
                os.killpg(fake, 0)
        finally:
            try:
                os.killpg(fake, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.assertEqual(self.calls(machine), fake_omp.move_calls(A, B)[:10])
        self.assert_lock_at_head(machine)

    def test_st18_a_registration_spelled_as_a_url_is_the_team_catalog(self) -> None:
        machine = self.machine(at(A), [(A, "https://github.com/theorem-labs/verification-skills.git")], B)
        self.assert_run(machine, self.mode(machine), fake_omp.move_calls(A, B), at(B), [(B, S)])

    def test_st19_a_legion_machine_profile_stops_the_syncs_call_only(self) -> None:
        profile = self.config / "omp" / "profile"
        profile.parent.mkdir(parents=True)
        profile.write_text("legion\n")
        with self.subTest(run="F"):
            machine = self.machine(at(A), [(A, S)], A)
            self.assert_run(machine, self.mode(machine), [], at(A), [(A, S)], (("legion",),))
        with self.subTest(run="I"):
            machine = self.machine(at(A), [(A, S)], A)
            self.assert_run(machine, self.mode(machine, "--installer"), [LIST, update(A)], at(A), [(A, S)])

    def test_st20_the_syncs_call_clears_the_profile_and_the_installers_keeps_it(self) -> None:
        agent = str(self.root / "pbc-agent")
        profile = {"OMP_PROFILE": "pbc", "PI_PROFILE": "pbc", "PI_CODING_AGENT_DIR": agent}
        for kind, flags in (("F", ()), ("I", ("--installer",))):
            with self.subTest(run=kind):
                machine = self.machine(at(A), [(A, S)], A)
                self.assert_run(machine, self.mode(machine, *flags, env={**machine.env, **profile}), [LIST, update(A)], at(A), [(A, S)])
                omp = machine.repo / "shims" / "omp" if kind == "F" else self.fakebin / "omp"
                for record in fake_omp.read_calls(machine.log):
                    self.assertEqual(record["path"], str(omp))
                    self.assertEqual(record["has_omp_profile"], kind == "I")
                    self.assertEqual(record["has_pi_profile"], kind == "I")
                    self.assertEqual(record["agent_dir"], agent if kind == "I" else None)

    def test_st21_a_list_output_of_no_known_shape_is_a_failure(self) -> None:
        for text in ("omp: the registry is busy\n", ""):
            with self.subTest(text=text):
                machine = self.machine(at(A), [(A, S)], A, list_output=text)
                self.assert_run(machine, self.mode(machine), [LIST], at(A), [(A, S)], (("plugin marketplace list",),))

    def test_st22_without_a_lock_the_mode_says_so_and_runs_nothing(self) -> None:
        machine = self.machine(at(A), [(A, S)], B)
        machine.lock.unlink()
        run = self.mode(machine)
        self.assertEqual((run.code, run.failures), (0, []), run.context())
        self.assertEqual(self.calls(machine), [])
        self.assertIn("team catalog:", run.out)
        self.assertFalse(machine.lock.exists())

    def test_st23_a_spent_budget_starts_no_more_commands_and_the_lock_is_put_back(self) -> None:
        marker = self.root / "install.pid"
        machine = self.machine(at(A), [(A, S)], B, sleep={"args": install(f"tasks@{B}"), "seconds": 3 * GUARD, "marker": str(marker)})
        started = time.monotonic()
        with unittest.mock.patch.object(FOLLOW, "MARKETPLACE_TIMEOUT", 10.0):
            run = self.follow(machine)
        self.assertLess(time.monotonic() - started, FOLLOW.MARKETPLACE_COMMAND_TIMEOUT)
        self.assertEqual(self.calls(machine), fake_omp.move_calls(A, B)[:10], run.context())
        self.assertTrue([block for block in run.failures if "budget" in block], run.context())
        self.assertEqual(run.code, 1)
        self.assertEqual(self.installed(machine), at(B, plugins=("verification",)))
        self.assert_lock_at_head(machine)


class TeamCatalogStepWithNoReplacementVersion(TeamCatalogStep):
    """Every row of TeamCatalogStep again, with agent-infra's catalog entry and plugin manifest
    stating no version, as theorem-labs/agent-infra#21861 publishes them. Oh My Pi 18.18.6 records
    such a plugin as 0.0.0."""

    REPLACEMENT_VERSION = None


class StatedVersion(unittest.TestCase):
    """stated_version: the version a catalog entry states, or None when it states none."""

    def test_an_entry_with_no_version_or_null_states_none(self) -> None:
        for entry in ({"name": "agent-infra"}, {"name": "agent-infra", "version": None}):
            with self.subTest(entry=entry):
                self.assertIsNone(FOLLOW.stated_version("agent-infra@agent-infra", entry))
        self.assertEqual(FOLLOW.stated_version("agent-infra@agent-infra", {"version": "1.0.25"}), "1.0.25")

    def test_a_version_that_is_not_a_non_empty_string_is_refused(self) -> None:
        for version in ("", 2, ["1.0.25"], {"major": 1}):
            with self.subTest(version=version):
                with self.assertRaisesRegex(FOLLOW.TeamCatalogStopped, "agent-infra@agent-infra has an invalid catalog version"):
                    FOLLOW.stated_version("agent-infra@agent-infra", {"version": version})


class TeamCatalogFollow(MarketplaceFixture):
    """The team catalog step through follow's run (FI1 to FI5 of INFRA-5366's plan), on the fixture
    of MarketplaceFixture."""

    def installed(self) -> dict[str, object]:
        return fake_omp.read_installed(self.installed_path)

    def team_machine(self, installed: dict[str, str], registrations: list[tuple[str, str]], catalog: str, **state: object) -> None:
        """~/.dotfiles at a new main whose lock holds the four at 0.1.0 and core-ops at 2.0.0; Oh My
        Pi holding INSTALLED and core-ops@core-ops at 2.0.0, with REGISTRATIONS and core-ops's; the
        team catalog now named CATALOG; STATE more of the fake's state."""
        wanted = json.loads(fake_omp.TEAM_LOCK)
        wanted["plugins"]["core-ops"] = {"version": "2.0.0", "enabledFeatures": None, "enabled": True}
        self.commit_wanted_lock(wanted)
        records = {**installed, "core-ops@core-ops": "2.0.0"}
        fake_omp.write_installed(self.installed_path, records)
        fake_omp.write_state(self.fake_state, {
            "registrations": [*map(list, registrations), ["core-ops", "theorem-labs/core-ops"]],
            "catalogs": {S: {"name": catalog}},
            **state,
        })

    def publish_manifest_only(self, *, fail_install: bool = False) -> None:
        state = fake_omp.read_state(self.fake_state)
        state["catalogs"][S] = {
            "name": B, "versions": {"engineering": "2.0.0", "dev-infra": "2.0.0"},
            "manifest_only": ["engineering", "dev-infra"],
        }
        state["catalogs"]["theorem-labs/agent-infra"] = {
            "name": "agent-infra", "versions": {"agent-infra": "1.0.0"},
        }
        if fail_install:
            state["fail"] = {"install": ["agent-infra@agent-infra"]}
        fake_omp.write_state(self.fake_state, state)

    def test_full_follow_refusal_keeps_working_lock_and_catalog_cache(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        registry, cache = self.omp_catalog(url)
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        local = json.loads(lock.read_bytes())
        local["settings"]["uncommitted"] = {"keep": True}
        edited = (json.dumps(local) + "\n\n").encode()
        lock.write_bytes(edited)
        before = self.snapshot()
        saved_registry = registry.read_bytes()
        before_cache = {path.relative_to(cache): path.read_bytes() for path in cache.rglob("*") if path.is_file()}
        self.assertIn(Path(".git/HEAD"), before_cache)
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only(fail_install=True)

        messages = self.run_follow()

        self.assertIn("plugin install agent-infra@agent-infra", "\n".join(messages))
        self.assertEqual(lock.read_bytes(), edited)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(registry.read_bytes(), saved_registry)
        self.assertEqual({path.relative_to(cache): path.read_bytes() for path in cache.rglob("*") if path.is_file()}, before_cache)
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_refusal_restores_registered_producer_download(self) -> None:
        self.team_machine(at(B), [(B, S), ("agent-infra", "theorem-labs/agent-infra")], B)
        _, url = self.published_catalog()
        _, legacy_cache = self.omp_catalog(url)
        producer_cache = legacy_cache.parent / "agent-infra"
        producer_cache.mkdir(parents=True)
        original = b'{"name":"agent-infra","plugins":[]}\n'
        (producer_cache / "marketplace.json").write_bytes(original)
        self.publish_manifest_only(fail_install=True)

        output = "\n".join(self.run_follow())

        self.assertIn("plugin install agent-infra@agent-infra", output)
        self.assertIn(update("agent-infra"), self.calls())
        self.assertEqual((producer_cache / "marketplace.json").read_bytes(), original)

    def test_full_follow_legacy_upgrade_failure_restores_downloads_after_producer_enable(self) -> None:
        producer = "agent-infra@agent-infra"
        self.team_machine(at(B), [(B, S), ("agent-infra", "theorem-labs/agent-infra")], B)
        remote, url = self.published_catalog()
        registry, team_cache = self.omp_catalog(url)
        producer_cache = team_cache.parent / "agent-infra"
        producer_cache.mkdir(parents=True)
        (producer_cache / "marketplace.json").write_bytes(b'{"name":"agent-infra","plugins":[]}\n')
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        local = json.loads(lock.read_bytes())
        local["settings"]["uncommitted"] = {"keep": True}
        edited = (json.dumps(local) + "\n\n").encode()
        lock.write_bytes(edited)
        index = self.sh("git", "ls-files", "-s", cwd=self.repo)
        saved_registry = registry.read_bytes()

        def download(cache: Path) -> dict[Path, bytes]:
            return {path.relative_to(cache): path.read_bytes() for path in cache.rglob("*") if path.is_file()}

        saved_team = download(team_cache)
        saved_producer = download(producer_cache)
        self.assertIn(Path(".git/HEAD"), saved_team)
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        os.environ["FAKE_OMP_FAIL"] = "engineering"

        output = "\n".join(self.run_follow())

        self.assertIn(f"`omp plugin upgrade engineering@{B} --scope=user` exited 7", output)
        calls = self.calls()
        self.assertLess(
            calls.index(["plugin", "enable", producer, "--scope=user"]),
            calls.index(["plugin", "upgrade", f"engineering@{B}", "--scope=user"]),
        )
        producer_row, = json.loads(self.installed_path.read_bytes())["plugins"][producer]
        self.assertTrue(producer_row["enabled"])
        self.assertTrue((Path(producer_row["installPath"]) / "skills/sample/SKILL.md").is_file())
        self.assertEqual(self.installed()[f"engineering@{B}"], "partial")
        self.assertEqual(lock.read_bytes(), edited)
        self.assertEqual(self.sh("git", "ls-files", "-s", cwd=self.repo), index)
        self.assertEqual(registry.read_bytes(), saved_registry)
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())
        with self.subTest(cache=B):
            self.assertEqual(download(team_cache), saved_team)
        with self.subTest(cache="agent-infra"):
            self.assertEqual(download(producer_cache), saved_producer)
        self.assertFalse(list(team_cache.parent.parent.glob(".team-before-*")))

    def test_full_follow_catalog_finalization_failure_restores_downloads(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        _, team_cache = self.omp_catalog(url)
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        saved = self.sh("git", "rev-parse", "HEAD", cwd=team_cache)
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        before = lock.read_bytes()
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        updater = self.upstream / "scripts/claude-plugins-update"
        updater.write_text("#!/bin/sh\nexit 13\n")
        updater.chmod(0o755)
        self.target = self.commit_upstream("seed a failing catalog updater")
        self.take_upstream()

        output = "\n".join(self.run_follow())

        self.assertIn("`scripts/claude-plugins-update` exited 13", output)
        self.assertEqual(self.installed()[f"engineering@{B}"], "2.0.0")
        self.assertEqual(self.installed()[f"dev-infra@{B}"], "2.0.0")
        self.assertEqual(lock.read_bytes(), before)
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=team_cache), saved)
        self.assertFalse((team_cache.parent / "agent-infra").exists())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_interrupted_witness_publication_restores_downloads_and_prior_witness(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        _, team_cache = self.omp_catalog(url)
        self.assertEqual(self.run_follow(), [])
        witness = FOLLOW.catalog_witness(self.repo)
        original = witness.read_bytes()
        saved = self.sh("git", "rev-parse", "HEAD", cwd=team_cache)
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        replace = os.replace

        def interrupt_after_replace(source: Path, target: Path) -> None:
            replace(source, target)
            if target == witness:
                self.assertNotEqual(witness.read_bytes(), original)
                raise SystemExit(143)

        with unittest.mock.patch.object(FOLLOW.os, "replace", side_effect=interrupt_after_replace):
            with self.assertRaises(SystemExit) as exited:
                self.run_follow(now=1_000_600.0)

        self.assertEqual(exited.exception.code, 143)
        self.assertEqual(witness.read_bytes(), original)
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=team_cache), saved)
        self.assertFalse((team_cache.parent / "agent-infra").exists())

    def test_full_follow_legacy_upgrade_sigterm_restores_downloads_and_stops_native_child(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        _, team_cache = self.omp_catalog(url)
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        saved = self.sh("git", "rev-parse", "HEAD", cwd=team_cache)
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        before = lock.read_bytes()
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        state = fake_omp.read_state(self.fake_state)
        marker = self.home.parent / "upgrade.pid"
        state["sleep"] = {"args": upgrade(f"engineering@{B}"), "seconds": 3 * GUARD, "marker": str(marker)}
        fake_omp.write_state(self.fake_state, state)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), "--state", str(self.state)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        native = None
        try:
            deadline = time.monotonic() + GUARD
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "full follow never reached the legacy upgrade")
            native = json.loads(marker.read_bytes())["pid"]
            self.assertNotEqual(lock.read_bytes(), before)
            self.assertNotEqual(self.sh("git", "rev-parse", "HEAD", cwd=team_cache), saved)
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=GUARD)
            self.assertEqual(proc.returncode, 143, out + err)
            with self.assertRaises(ProcessLookupError):
                os.killpg(native, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            if native is not None:
                try:
                    os.killpg(native, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.assertEqual(lock.read_bytes(), before)
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=team_cache), saved)
        self.assertFalse((team_cache.parent / "agent-infra").exists())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_failed_add_path_restores_orphan_without_deleting_foreign_download(self) -> None:
        self.team_machine(at(B), [(A, S)], A)
        remote, url = self.published_catalog()
        _, team_cache = self.omp_catalog(url)
        team_cache.mkdir(parents=True)
        orphan = team_cache / "marketplace.json"
        orphan.write_bytes(b'{"name":"orphan","plugins":[]}\n')
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(A)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        alias = team_cache.parent / A
        saved = self.sh("git", "rev-parse", "HEAD", cwd=alias)
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        os.environ["FAKE_OMP_FAIL"] = "engineering"
        run = FOLLOW.run_command
        foreign = alias.parent / "sample-market"
        pending = alias.parent / ".tmp-clone-previous"
        self.sh("git", "init", "-q", str(pending))
        self.sh("git", "remote", "add", "origin", f"https://github.com/{S}.git", cwd=pending)

        def add_alongside_team(argv, *args, **kwargs):
            result = run(argv, *args, **kwargs)
            if argv[1:] == ["plugin", "marketplace", "add", S]:
                self.sh("git", "init", "-q", str(foreign))
                self.sh("git", "remote", "add", "origin", "https://example.invalid/sample/market.git", cwd=foreign)
                (foreign / "marketplace.json").write_bytes(b'{"name":"sample-market","plugins":[]}\n')
            return result

        with unittest.mock.patch.object(FOLLOW, "run_command", side_effect=add_alongside_team):
            output = "\n".join(self.run_follow())

        self.assertIn(f"`omp plugin upgrade engineering@{B} --scope=user` exited 7", output)
        self.assertIn(["plugin", "marketplace", "add", S], self.calls())
        self.assertEqual(orphan.read_bytes(), b'{"name":"orphan","plugins":[]}\n')
        self.assertEqual(list(team_cache.iterdir()), [orphan])
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=alias), saved)
        self.assertEqual((foreign / "marketplace.json").read_bytes(), b'{"name":"sample-market","plugins":[]}\n')
        self.assertTrue((pending / ".git/config").is_file())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def assert_signal_does_not_interrupt_restore(self, *, during_lock: bool) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        _, cache = self.omp_catalog(url)
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        saved = self.sh("git", "rev-parse", "HEAD", cwd=cache)
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        before = lock.read_bytes()
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        os.environ["FAKE_OMP_FAIL"] = "engineering"
        remove, restore_lock = FOLLOW.shutil.rmtree, FOLLOW.put_back_marketplace_lock

        def stop(_signum, _frame):
            raise SystemExit(143)

        def restore(path, data):
            self.assertNotEqual(path.read_bytes(), data)
            signal.raise_signal(signal.SIGTERM)
            return restore_lock(path, data)

        def remove_then_interrupt(path, *args, **kwargs):
            remove(path, *args, **kwargs)
            if Path(path) == cache:
                signal.raise_signal(signal.SIGTERM)

        old = signal.signal(signal.SIGTERM, stop)
        try:
            patch = (
                unittest.mock.patch.object(FOLLOW, "put_back_marketplace_lock", side_effect=restore)
                if during_lock else unittest.mock.patch.object(FOLLOW.shutil, "rmtree", side_effect=remove_then_interrupt)
            )
            with patch, self.assertRaises(SystemExit) as exited:
                self.run_follow()
        finally:
            signal.signal(signal.SIGTERM, old)

        self.assertEqual(exited.exception.code, 143)
        self.assertEqual(lock.read_bytes(), before)
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=cache), saved)
        self.assertFalse((cache.parent / "agent-infra").exists())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_delivers_sigterm_after_restoring_lock(self) -> None:
        self.assert_signal_does_not_interrupt_restore(during_lock=True)

    def test_full_follow_delivers_sigterm_after_restoring_downloads(self) -> None:
        self.assert_signal_does_not_interrupt_restore(during_lock=False)

    def test_full_follow_delivers_sigterm_after_discovering_promoted_download(self) -> None:
        self.team_machine(at(B), [(A, S)], A)
        remote, url = self.published_catalog()
        _, cache = self.omp_catalog(url)
        self.assertFalse(cache.exists())
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        run, git = FOLLOW.run_command, FOLLOW.git

        def fail_after_clone_promotion(argv, *args, **kwargs):
            code, out, err = run(argv, *args, **kwargs)
            if argv[1:] == ["plugin", "marketplace", "add", S]:
                self.assertEqual(code, 0, out + err)
                self.sh("git", "remote", "add", "origin", f"https://github.com/{S}.git", cwd=cache)
                return 7, "", "registration failed after clone promotion"
            return code, out, err

        def interrupt_during_origin_read(repo, *args, **kwargs):
            done = git(repo, *args, **kwargs)
            if repo == cache and args == ("config", "--local", "--get", "remote.origin.url"):
                self.assertEqual(done.returncode, 0, done.stderr)
                signal.raise_signal(signal.SIGTERM)
            return done

        def stop(_signum, _frame):
            raise SystemExit(143)

        old = signal.signal(signal.SIGTERM, stop)
        try:
            with (
                unittest.mock.patch.object(FOLLOW, "run_command", side_effect=fail_after_clone_promotion),
                unittest.mock.patch.object(FOLLOW, "git", side_effect=interrupt_during_origin_read),
                self.assertRaises(SystemExit) as exited,
            ):
                self.run_follow()
        finally:
            signal.signal(signal.SIGTERM, old)

        self.assertEqual(exited.exception.code, 143)
        self.assertFalse(cache.exists())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_keeps_backup_when_promoted_download_origin_is_unknown(self) -> None:
        self.team_machine(at(B), [(A, S)], A)
        remote, url = self.published_catalog()
        _, cache = self.omp_catalog(url)
        cache.mkdir(parents=True)
        (cache / "marketplace.json").write_bytes(b'{"name":"orphan","plugins":[]}\n')
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        run, git = FOLLOW.run_command, FOLLOW.git

        def fail_after_clone_promotion(argv, *args, **kwargs):
            if argv[1:] == ["plugin", "marketplace", "add", S]:
                cache.rename(self.home.parent / "old-native-download")
                code, out, err = run(argv, *args, **kwargs)
                self.assertEqual(code, 0, out + err)
                return 7, "", "registration failed after clone promotion"
            return run(argv, *args, **kwargs)

        def time_out_origin_read(repo, *args, **kwargs):
            if repo == cache and args == ("config", "--local", "--get", "remote.origin.url"):
                return subprocess.CompletedProcess(args, 124, "", "timed out")
            return git(repo, *args, **kwargs)

        with (
            unittest.mock.patch.object(FOLLOW, "run_command", side_effect=fail_after_clone_promotion),
            unittest.mock.patch.object(FOLLOW, "git", side_effect=time_out_origin_read),
        ):
            output = "\n".join(self.run_follow())

        self.assertIn("registration failed after clone promotion", output)
        self.assertIn("cannot identify marketplace download", output)
        backup, = cache.parent.parent.glob(".team-before-*")
        self.assertEqual((backup / "marketplaces" / B / "marketplace.json").read_bytes(), b'{"name":"orphan","plugins":[]}\n')
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def catalog_probe(self) -> int:
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--catalog-needs-tools", "--repo", str(self.repo)],
            capture_output=True, timeout=15,
        )
        return done.returncode

    def published_catalog(self) -> tuple[Path, str]:
        remote = self.home.parent / "catalog-source"
        self.sh("git", "init", "-q", str(remote))
        self.sh("git", "commit", "-qm", "populated catalog", "--allow-empty", cwd=remote)
        url = f"https://github.com/{S}.git"
        self.sh("git", "config", "--global", f"url.{remote.as_uri()}.insteadOf", url)
        return remote, url

    def omp_catalog(self, url: str) -> tuple[Path, Path]:
        os.environ["FAKE_OMP_TEAM_REMOTE"] = url
        registry = self.home / ".omp" / "marketplaces.json"
        registry.parent.mkdir()
        cache = self.repo / "omp/plugins/cache/marketplaces" / B
        registry.write_text(json.dumps({"marketplaces": [{
            "name": B, "sourceUri": S,
            "catalogPath": str(cache / "marketplace.json"),
        }]}))
        return registry, cache

    def test_follow_detects_new_published_catalog_after_tools_pass_at_same_head(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        remote, url = self.published_catalog()
        self.omp_catalog(url)

        self.assertEqual(self.catalog_probe(), 0)
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.catalog_probe(), 1)
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        previous = self.head()
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        code, out = FOLLOW.run_step([str(self.repo / "shims/omp"), *update(B)], self.repo, 15, clear_omp_profiles=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.catalog_probe(), 0, "an outside refresh must not certify a migration")

        self.assertEqual(self.run_follow(now=1_000_600.0), [])

        self.assertEqual(self.head(), previous)
        self.assertEqual(self.installed().get("agent-infra@agent-infra"), "1.0.0")
        self.assertEqual(self.installed()[f"engineering@{B}"], "2.0.0")
        self.assertEqual(self.installed()[f"dev-infra@{B}"], "2.0.0")
        self.assertEqual(self.catalog_probe(), 1)
        witness = FOLLOW.catalog_witness(self.repo)
        saved = witness.read_bytes()
        remote.rename(remote.with_name("offline-catalog"))
        self.assertEqual(self.catalog_probe(), 2)
        self.assertIn("UNKNOWN", "\n".join(self.run_follow(now=1_001_200.0)))
        self.assertEqual(witness.read_bytes(), saved)
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)

    def test_catalog_probe_refuses_a_malformed_omp_registry(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        _, url = self.published_catalog()
        registry, _ = self.omp_catalog(url)
        registry.write_text('{"marketplaces": {}}\n')
        self.assertEqual(self.catalog_probe(), 2)

    def test_catalog_probe_refuses_malformed_installed_rows(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        _, url = self.published_catalog()
        self.omp_catalog(url)
        installed = json.loads(self.installed_path.read_bytes())
        self.assertEqual(self.catalog_probe(), 0)
        for rows in ({}, "", [{"version": "1.0.0"}]):
            for plugin in ("engineering", "dev-infra"):
                with self.subTest(plugin=plugin, rows=rows):
                    malformed = {**installed["plugins"], f"{plugin}@{B}": rows}
                    self.installed_path.write_text(json.dumps({**installed, "plugins": malformed}))
                    self.assertEqual(self.catalog_probe(), 2)

    def test_claude_only_requires_success_and_actual_fetched_head(self) -> None:
        self.team_machine({}, [], B)
        remote, url = self.published_catalog()
        plugins = self.repo / ".claude/plugins"
        clone = plugins / "marketplaces" / B
        clone.parent.mkdir(parents=True)
        self.sh("git", "clone", "-q", url, str(clone))
        (plugins / "known_marketplaces.json").write_text(json.dumps({
            B: {"source": {"source": "github", "repo": S}, "installLocation": str(clone)},
        }))
        (plugins / "installed_plugins.json").write_text(json.dumps({
            "plugins": {f"engineering@{B}": [{"scope": "user", "version": "1.0.0"}]},
        }))
        updater = self.repo / "scripts/claude-plugins-update"
        updater.write_text(
            '#!/bin/sh\n[ "${CLAUDE_TEST_MODE:-}" != refuse ] || exit 7\n'
            '[ "${CLAUDE_TEST_MODE:-}" != no-fetch ] || exit 0\n'
            f'git -C "{clone}" fetch -q origin HEAD && git -C "{clone}" update-ref HEAD FETCH_HEAD'
            f' && test -n "$DOTFILES_TEAM_CATALOG_REVISION"'
            f' && test "$(git -C "{clone}" rev-parse HEAD)" = "$DOTFILES_TEAM_CATALOG_REVISION"\n'
        )
        updater.chmod(0o755)
        with (self.repo / ".gitignore").open("a") as ignore:
            ignore.write(".claude/plugins/\n")
        self.sh("git", "add", ".gitignore", "scripts/claude-plugins-update", cwd=self.repo)
        self.sh("git", "commit", "-qm", "claude fixture", cwd=self.repo)
        self.sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.repo)

        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.catalog_probe(), 1)
        witness = FOLLOW.catalog_witness(self.repo)
        before = witness.read_bytes()
        self.sh("git", "commit", "-qm", "next catalog", "--allow-empty", cwd=remote)
        with unittest.mock.patch.dict(os.environ, CLAUDE_TEST_MODE="no-fetch"):
            output = "\n".join(self.run_follow(now=1_000_600.0))
        self.assertIn("is not at the published catalog commit", output)
        self.assertEqual(witness.read_bytes(), before)
        self.sh("git", "fetch", "-q", "origin", "HEAD", cwd=clone)
        self.sh("git", "update-ref", "HEAD", "FETCH_HEAD", cwd=clone)
        with unittest.mock.patch.dict(os.environ, CLAUDE_TEST_MODE="refuse"):
            self.run_follow(now=1_001_200.0)
        self.assertEqual(self.catalog_probe(), 0)
        self.assertEqual(witness.read_bytes(), before)
        self.assertIn("TOOLS NOT INSTALLED cleared", "\n".join(self.run_follow(now=1_001_800.0)))
        self.assertEqual(self.catalog_probe(), 1)

    def test_fi1_follow_moves_the_four_and_its_tools_condition_clears(self) -> None:
        self.team_machine(at(A), [(A, S)], B, fail={"add": True})
        opened = self.run_follow()
        self.assertEqual(len(opened), 1, opened)
        self.assertIn("TOOLS NOT INSTALLED", opened[0])
        self.assertIn(f"plugin marketplace add {S}", opened[0])
        self.assertEqual(self.calls(), [LIST, update(A), ADD])
        self.assertEqual(self.installed(), {**at(A), "core-ops@core-ops": "2.0.0"})
        state = fake_omp.read_state(self.fake_state)
        del state["fail"]
        fake_omp.write_state(self.fake_state, state)

        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.calls()[3:], fake_omp.move_calls(A, B))
        self.assertEqual(self.installed(), {**at(B), "core-ops@core-ops": "2.0.0"})
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assert_clean_lock()

    def test_fi2_follow_fetches_the_catalog_once_with_no_change_of_name(self) -> None:
        self.team_machine(at(A), [(A, S)], A)
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.calls(), [LIST, update(A)])
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assert_clean_lock()

    def test_fi3_a_plugin_of_the_team_catalog_outside_the_four_gets_no_second_update(self) -> None:
        self.take_upstream()
        fake_omp.write_state(self.fake_state, {"registrations": [
            ["verification-skills", S],
            ["core-ops", "theorem-labs/core-ops"],
            ["claude-plugins-official", "anthropics/claude-plugins-official"],
        ]})
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls(), [
            LIST,
            update("verification-skills"),
            upgrade("dev-infra@verification-skills"),
            upgrade("verification-skills@verification-skills"),
            update("core-ops"),
            upgrade("core-ops@core-ops"),
        ])
        for name in ("dev-infra", "verification-skills", "core-ops"):
            self.assertEqual(self.version(name), "2.0.0")
        self.assert_clean_lock()

    def test_fi4_a_failed_install_is_follows_tools_condition(self) -> None:
        self.team_machine(at(A), [(A, S)], B, fail={"install": [f"tasks@{B}"]})
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn(f"`omp plugin install tasks@{B}`", messages[0])
        self.assertEqual(self.calls(), fake_omp.move_calls(A, B)[:-1])
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        self.assert_clean_lock()

    def test_fi5_a_plugin_of_another_repository_gets_its_catalogs_update_and_upgrade(self) -> None:
        installed = {**at(A, plugins=("verification", "tasks", "engineering")), f"dev-infra@{O}": "0.0.5"}
        self.team_machine(installed, [(A, S), (O, fake_omp.OTHER_SOURCE)], A)
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls(), [LIST, update(A), update(O), upgrade(f"dev-infra@{O}")])
        self.assertEqual(self.installed()[f"dev-infra@{O}"], "2.0.0")
        self.assert_clean_lock()


if __name__ == "__main__":
    unittest.main()
