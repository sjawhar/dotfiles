#!/usr/bin/env python3
"""Marketplace pins upgrade, failures are reported, and the working lock is preserved.

Run with: pytest scripts/tests/test_dotfiles_follow_marketplace.py
The shared follower harness supplies throwaway git repositories and fake mise and bun;
only the fake omp of scripts/tests/fake_omp.py handles marketplace commands, with no real omp or
network access.
"""

import errno
import fcntl
import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from types import SimpleNamespace

from scripts.tests import fake_omp
from scripts.tests.test_dotfiles_follow import (
    FAKE_SYSTEMD_RUN,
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
        # A lock entry for a Bun dependency must not be treated as a marketplace pin.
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
    """Follow refreshes a registered team catalog once before upgrading packages below their pins."""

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
        # The fake rewrites the lock on every call, so a clean lock after a run shows that follow
        # put it back, whichever commands ran.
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
        # Retrying tools at this HEAD fetches the team catalog again, and must not re-upgrade
        # anything already at its pin.
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls()[6:], [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
        ])
        self.assert_clean_lock()

    def test_only_home_dotfiles_upgrades_marketplace_plugins(self) -> None:
        # Main's code ran shims/omp plugin marketplace update and plugin upgrade for any --repo, and
        # ~/.omp/plugins links to ~/.dotfiles/omp/plugins (installers/omp.sh), so an upgrade from
        # another checkout could write this machine's plugins. Both rows hold the lock entries of
        # the target commit (2.0.0) above the same installed records (1.0.0). A run of another clone
        # makes no omp call and logs why; its control, a run of ~/.dotfiles, upgrades as before.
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
        # A plugin outside the team catalog's four, installed under a second ID. One of the four
        # under a catalog that no registration holds is a plugin the team catalog step moves.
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
        # The step's update fails, so it tries `marketplace add`, which Oh My Pi refuses while the
        # name is registered. With that catalog not fetched, no plugin of it is upgraded, and
        # follow's loop goes on to core-ops.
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
        # Not reported again while it holds, even two hours later.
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
        lock = self.repo / FOLLOW.MARKETPLACE_LOCK
        saved = self.want_lock.encode()
        write_whole = FOLLOW.write_whole

        def fail_lock_restore(path, data):
            if path == lock and data == saved:
                raise OSError("cleanup interrupted")
            write_whole(path, data)

        with (
            self.time_out_only_the_dev_infra_upgrade(),
            unittest.mock.patch.object(FOLLOW, "write_whole", side_effect=fail_lock_restore),
        ):
            messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("timed out", messages[0])
        self.assertIn("Cannot restore", messages[0])
        self.assertNotEqual((self.repo / "omp/plugins/omp-plugins.lock.json").read_text(), self.want_lock)
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        # The retry should act only on versions not brought to their pins.
        failed_calls = self.calls()
        self.assertEqual(failed_calls[:3], [
            ["plugin", "marketplace", "list"],
            ["plugin", "marketplace", "update", "verification-skills"],
            ["plugin", "upgrade", "dev-infra@verification-skills"],
        ])
        retry_verification = self.version("verification-skills") != "2.0.0"
        retry_core_ops = self.version("core-ops") != "2.0.0"
        os.environ["FAKE_OMP_HANG"] = ""
        # Restore the known input explicitly; the follower cannot identify who owns the edit.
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
        # The fake needs time to start before the delayed update exhausts the step budget.
        delay = 30
        os.environ["FAKE_OMP_DELAY"] = str(delay)
        timeout = self.options().mise_timeout
        with unittest.mock.patch.object(FOLLOW, "MARKETPLACE_TIMEOUT", 10.0):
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


# ------------------------------------------------------------------------------- the team catalog

# The synthetic team catalog can use its old or current name. O belongs to another repository.
S = fake_omp.TEAM_SOURCE
A = fake_omp.OLD_NAME
B = fake_omp.NEW_NAME
O = fake_omp.OTHER_NAME
FOUR = (*fake_omp.TEAM_PLUGINS, "engineering", "dev-infra")
# Oh My Pi 18.18.6's stdout of `omp plugin marketplace list`: no registration, one, two, and two in
# colour. They were captured from the build mise.toml pins, v18.18.6-sami.20261119-162325, with
# these commands, run in scripts/tests/omp-marketplace-list/:
#
#   COPY=$(mktemp -d)/cat && git clone -q https://github.com/theorem-labs/verification-skills "$COPY"   # main of the catalog, named agent-skills
#   H=$(mktemp -d) && git config -f "$H/.gitconfig" url."file://$COPY".insteadOf https://github.com/theorem-labs/verification-skills.git
#   E="env -u OMP_PROFILE -u PI_PROFILE -u PI_CODING_AGENT_DIR -u XDG_DATA_HOME -u PI_CONFIG_DIR -u PI_CONFIG_FILES -u FORCE_COLOR HOME=$H XDG_CONFIG_HOME=$H/.config XDG_CACHE_HOME=$H/.cache XDG_STATE_HOME=$H/.local/state"
#   $E omp plugin marketplace list > none.txt                       # no registration
#   $E omp plugin marketplace add theorem-labs/verification-skills && $E omp plugin marketplace list > one.txt
#   # INFRA-4807's rename in the copy: the name, and each @agent-skills dependency, in .claude-plugin/marketplace.json,
#   # plugins/tasks/.claude-plugin/plugin.json and plugins/verification/.claude-plugin/plugin.json
#   sed -i 's/"agent-skills"/"theorem-skills"/; s/@agent-skills/@theorem-skills/g' "$COPY"/.claude-plugin/marketplace.json "$COPY"/plugins/tasks/.claude-plugin/plugin.json "$COPY"/plugins/verification/.claude-plugin/plugin.json
#   git -C "$COPY" -c user.name=t -c user.email=t@t commit -qam rename
#   $E omp plugin marketplace add theorem-labs/verification-skills && $E omp plugin marketplace list > two.txt
#   $E FORCE_COLOR=1 omp plugin marketplace list > two-color.txt
FIXTURES = Path(__file__).resolve().with_name("omp-marketplace-list")
# The mode prints each failure on stderr as one line that starts so, with its details indented
# under it.
MODE_FAILURE = "dotfiles-follow: team catalog: "
# The limit on one run of the mode or of a fake: it only stops a stuck run.
GUARD = 120
CUTOVER_GUARD = 360

LIST = ["plugin", "marketplace", "list"]
ADD = ["plugin", "marketplace", "add", S]
# Files of the download Oh My Pi keeps for a registration of theorem-labs/agent-infra itself: its
# catalog file and a clone of the whole repository.
OLD_CLONE = ("marketplace.json", ".claude-plugin/marketplace.json", ".git/HEAD", "envoy/connect-session.sh")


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


def retained_at(name: str, version: str = "0.2.0") -> dict[str, str]:
    return at(name, version=version, plugins=fake_omp.TEAM_PLUGINS)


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
        # An output the step cannot read is never read as "no registration".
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


def test_retirement_worker_does_not_unlink_an_owner_swapped_at_the_public_path(tmp_path: Path) -> None:
    payload = FOLLOW.owned_retirement(tmp_path / "queue", "retired")
    (payload / "retired").write_bytes(b"owned payload\n")
    owner = payload.parent / "owner"
    sentinel = tmp_path / "unrelated"
    sentinel.write_bytes(b"unrelated bytes\n")
    unlink = os.unlink
    intervened = False

    def swap_at_unlink(path: str, *, dir_fd: int | None = None) -> None:
        nonlocal intervened
        moved = FOLLOW.RETIREMENT_REMOVAL.fullmatch(path)
        if dir_fd is not None and moved and moved["role"] == "marker":
            owner.parent.mkdir(exist_ok=True)
            sentinel.replace(owner)
            intervened = True
        unlink(path, dir_fd=dir_fd)

    with unittest.mock.patch.object(FOLLOW.os, "unlink", swap_at_unlink):
        assert FOLLOW.delete_owned_retirement(payload.parent) == 0
    assert intervened, "cleanup never reached the final marker unlink"
    assert owner.read_bytes() == b"unrelated bytes\n"
    assert not payload.exists()


def check_retirement_refuses_substituted_basename(tmp_path: Path, *, directory: bool) -> None:
    payload = FOLLOW.owned_retirement(tmp_path / "queue", "retired")
    entry = payload.parent
    claimed = FOLLOW.retirement_staging(entry.parent) / entry.name
    target = payload / "target"
    replacement = tmp_path / "replacement"
    if directory:
        target.mkdir()
        replacement.mkdir()
    else:
        target.write_bytes(b"retired bytes")
        replacement.write_bytes(b"unrelated bytes")
    replacement_inode = replacement.stat().st_ino
    original = tmp_path / "original"
    rename = FOLLOW.rename_noreplace
    swapped = False

    def swap_before_rename(name: str, pending: str, from_fd: int, to_fd: int) -> None:
        nonlocal swapped
        if name == target.name and from_fd == to_fd and not swapped:
            current = claimed / "data" / name
            current.rename(original)
            replacement.rename(current)
            swapped = True
        rename(name, pending, from_fd, to_fd)

    with unittest.mock.patch.object(FOLLOW, "rename_noreplace", swap_before_rename):
        status = FOLLOW.delete_owned_retirement(entry)

    assert swapped and original.exists(), "the worker did not reach the basename rename"
    kept = claimed / "data" / target.name
    assert status == 1 and kept.exists(), (status, kept.exists())
    assert kept.stat().st_ino == replacement_inode
    assert (claimed.parent / (FOLLOW.RETIREMENT_REFUSAL_PREFIX + entry.name)).is_file()
    if not directory:
        assert kept.read_bytes() == b"unrelated bytes"

    exits, notes = retry_retirement(entry.parent)

    assert exits == [1], (exits, notes)
    assert kept.stat().st_ino == replacement_inode
    if not directory:
        assert kept.read_bytes() == b"unrelated bytes"


def test_retirement_refuses_a_file_substituted_after_the_basename_check(tmp_path: Path) -> None:
    check_retirement_refuses_substituted_basename(tmp_path, directory=False)


def test_retirement_refuses_a_directory_substituted_after_the_basename_check(tmp_path: Path) -> None:
    check_retirement_refuses_substituted_basename(tmp_path, directory=True)


def test_retirement_accepts_an_ordinary_file_named_like_a_removal(tmp_path: Path) -> None:
    payload = FOLLOW.owned_retirement(tmp_path / "queue", "retired")
    (payload / (".removing-" + "0" * 32 + "-0-0")).write_bytes(b"ordinary retired bytes")
    other_claim = FOLLOW.retirement_claim_token("different-claim")
    (payload / (f".removing-{other_claim}-" + "0" * 32 + "-0-0")).mkdir()

    assert FOLLOW.delete_owned_retirement(payload.parent) == 0
    assert not list(FOLLOW.retirement_staging(payload.parent.parent).iterdir())


def test_retirement_refuses_to_retry_a_refilled_original_basename(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, "retired")
    owned = payload / "child"
    owned.write_bytes(b"owned bytes")
    inode = owned.stat().st_ino
    claimed = FOLLOW.retirement_staging(queue) / payload.parent.name
    refilled = claimed / "data/child"
    unlink = os.unlink
    reached = False

    def refill_original(name: str, *, dir_fd: int | None = None) -> None:
        nonlocal reached
        owns_child = dir_fd is not None and os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino == inode
        unlink(name, dir_fd=dir_fd)
        if owns_child:
            refilled.write_bytes(b"unrelated refill")
            reached = True

    with unittest.mock.patch.object(FOLLOW.os, "unlink", refill_original):
        assert FOLLOW.delete_owned_retirement(payload.parent) == 1
    assert reached and refilled.read_bytes() == b"unrelated refill"

    exits, notes = retry_retirement(queue)

    assert exits == [1], (exits, notes)
    assert refilled.read_bytes() == b"unrelated refill"


def test_retirement_refuses_to_retry_a_directory_refilled_after_walking(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, "retired")
    (payload / "owned").write_bytes(b"owned bytes")
    refill = FOLLOW.retirement_staging(queue) / payload.parent.name / "data/refill"
    rename = FOLLOW.rename_noreplace
    reached = False

    def refill_before_data_rename(name: str, pending: str, from_fd: int, to_fd: int) -> None:
        nonlocal reached
        if name == "data" and from_fd == to_fd:
            assert not (refill.parent / "owned").exists(), "the directory has not finished walking"
            refill.write_bytes(b"late refill")
            reached = True
        rename(name, pending, from_fd, to_fd)

    with unittest.mock.patch.object(FOLLOW, "rename_noreplace", refill_before_data_rename):
        assert FOLLOW.delete_owned_retirement(payload.parent) == 1
    assert reached and refill.read_bytes() == b"late refill"

    exits, notes = retry_retirement(queue)

    assert exits == [1], (exits, notes)
    assert refill.read_bytes() == b"late refill"


def test_retirement_cleans_a_189_byte_claim_basename(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, "r" * 180)
    (payload / "owned").write_bytes(b"owned bytes")
    assert len(os.fsencode(payload.parent.name)) == 189
    assert FOLLOW.delete_owned_retirement(payload.parent) == 0
    assert not list(FOLLOW.retirement_staging(queue).iterdir())


def test_retirement_reports_a_retained_claim_after_an_ancestor_moves(tmp_path: Path) -> None:
    queue = tmp_path / "cache/queue"
    payload = FOLLOW.owned_retirement(queue, "retired")
    (payload / "old").write_bytes(b"retired bytes")
    moved = tmp_path / "moved-cache"
    old_staging = FOLLOW.retirement_staging(queue)
    kept = moved / old_staging.name / payload.parent.name / "data/old"
    occupied = moved / queue.name / payload.parent.name

    def refuse_after_move(_fd: int, _mount_id: int, _retirement: object) -> None:
        queue.parent.rename(moved)
        occupied.write_bytes(b"unrelated replacement")
        raise OSError("fixture blocked deletion")

    error = io.StringIO()
    with unittest.mock.patch.object(FOLLOW, "require_unmounted_retirement", refuse_after_move), redirect_stderr(error):
        assert FOLLOW.delete_owned_retirement(payload.parent) == 1

    assert kept.read_bytes() == b"retired bytes"
    assert occupied.read_bytes() == b"unrelated replacement"
    assert not old_staging.exists()
    assert f"left the claim in the opened staging directory as {payload.parent.name!r}" in error.getvalue()


RETIREMENT_MOUNT_PROBE = r"""
import errno
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

script, scratch, outer_namespace, mode = sys.argv[1:]
root = Path(scratch)
assert os.readlink("/proc/self/ns/mnt") != outer_namespace
follow = runpy.run_path(script)
foreign = root / "foreign"
foreign.mkdir()
sentinel = foreign / "sentinel"
unrelated = b"unrelated bytes\n"
sentinel.write_bytes(unrelated)
mount_args = ["/usr/bin/mount", "--bind", str(foreign)]
unmount = ["/usr/bin/umount"]
queue = root / "cache/queue"
payload = follow["owned_retirement"](queue, "retired")
public = payload.parent
claimed = follow["retirement_staging"](queue) / public.name
target = payload / "target"
target.mkdir()
(payload / "owned").write_bytes(b"owned bytes\n")
(target / "link").symlink_to(foreign, target_is_directory=True)
flags = os.O_RDONLY | os.O_DIRECTORY

def identity(path):
    fd = os.open(path, flags)
    try:
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        return os.fstat(fd).st_dev, int(next(line.split()[1] for line in lines if line.startswith("mnt_id:")))
    finally:
        os.close(fd)

ordinary = identity(target)
assert ordinary == identity(payload) == identity(foreign)
control = subprocess.run([*mount_args, str(target)], capture_output=True, text=True)
if control.returncode:
    print(f"private bind mount unavailable: {control.stderr.strip()}")
    raise SystemExit(77)
try:
    control_identity = identity(target)
    assert control_identity[0] == ordinary[0] and control_identity[1] != ordinary[1]
    assert (target / "sentinel").read_bytes() == unrelated
finally:
    subprocess.run([*unmount, str(target)], check=True)
assert identity(target) == ordinary

held = os.open(public, flags) if mode == "preopened" else None
measured = {"ordinary_identity": ordinary, "control_bind_identity": control_identity}
if held is not None:
    staging = claimed.parent
    staging.mkdir(mode=0o700)
    subprocess.run(["/usr/bin/mount", "--bind", str(staging), str(staging)], check=True)
    try:
        assert identity(staging)[0] == ordinary[0] and identity(staging)[1] != ordinary[1]
        queue_fd, stage_fd = os.open(queue, flags), os.open(staging, flags)
        try:
            follow["rename_noreplace"](public.name, public.name, queue_fd, stage_fd)
        except OSError as error:
            assert error.errno == errno.EXDEV, error
            measured["staging_rename_errno"] = "EXDEV"
        else:
            raise AssertionError("rename into a separate staging bind mount succeeded")
        finally:
            os.close(stage_fd)
            os.close(queue_fd)
    finally:
        subprocess.run([*unmount, str(staging)], check=True)

worker = follow["delete_owned_retirement"]
verify = worker.__globals__["require_unmounted_retirement"]
reached = False
mounted = None
moved = root / "moved-cache"
fdinfo = None

def bind(via, actual):
    global mounted
    attempt = subprocess.run([*mount_args, str(via)], capture_output=True, text=True)
    measured["bind_exit"] = attempt.returncode
    if mode == "old-public-path":
        assert attempt.returncode != 0, attempt
        return
    assert attempt.returncode == 0, attempt
    mounted = actual
    mounted_identity = identity(actual)
    assert mounted_identity[0] == ordinary[0] and mounted_identity[1] != ordinary[1]
    assert (actual / "sentinel").read_bytes() == unrelated
    measured["attack_bind_identity"] = mounted_identity

def bind_at_scan(*args):
    global reached, fdinfo
    if reached:
        return verify(*args)
    reached = True
    assert claimed.is_dir() and not public.exists(), "worker did not claim before checking"
    actual = claimed / "data/target"
    if mode == "ancestor":
        queue.parent.rename(moved)
        assert not queue.parent.exists()
        relocated = moved / actual.relative_to(queue.parent)
        bind(relocated, relocated)
        return verify(*args)
    verify(*args)
    if mode == "public-symlink":
        public.symlink_to(claimed, target_is_directory=True)
        bind(target, actual)
    elif mode == "old-public-path":
        bind(target, actual)
    elif mode == "spoofed-fdinfo":
        bind(actual, actual)
        fake = root / "fake-fdinfo"
        fake.mkdir()
        for number in range(128):
            (fake / str(number)).write_text(f"mnt_id:\t{ordinary[1]}\n")
        proc = f"/proc/{os.getpid()}/fdinfo"
        subprocess.run(["/usr/bin/mount", "--bind", str(fake), proc], check=True)
        fdinfo = proc
        witness = os.open(actual, flags)
        try:
            assert Path(f"/proc/self/fdinfo/{witness}").read_text() == f"mnt_id:\t{ordinary[1]}\n"
            measured["spoofed_read"] = True
        finally:
            os.close(witness)
    elif held is not None:
        assert claimed.parent.stat().st_mode & 0o777 == 0o700
        os.rename("owner", "moved-owner", src_dir_fd=held, dst_dir_fd=held)
        try:
            assert (claimed / "moved-owner").is_file()
            measured["held_handle_can_rename"] = True
        finally:
            os.rename("moved-owner", "owner", src_dir_fd=held, dst_dir_fd=held)
        bind(f"/proc/{os.getpid()}/fd/{held}/data/target", actual)

worker.__globals__["require_unmounted_retirement"] = bind_at_scan
try:
    status = worker(public)
    assert reached, "worker did not reach the mount check"
    measured.update(worker=status, preserved=sentinel.is_file() and sentinel.read_bytes() == unrelated)
    measured["claim_removed"] = not claimed.exists()
    if mode == "ancestor":
        restored = moved / public.relative_to(queue.parent)
        old_claim = moved / claimed.relative_to(queue.parent)
        measured["restored_owned_bytes"] = (
            (restored / "data/owned").is_file() and (restored / "data/owned").read_bytes() == b"owned bytes\n"
        )
        measured["moved_claim_removed"] = not old_claim.exists()
        if measured["moved_claim_removed"]:
            mounted = restored / "data/target"
    print(json.dumps(measured))
finally:
    if fdinfo is not None:
        subprocess.run([*unmount, fdinfo], check=True)
    if held is not None:
        os.close(held)
    if mounted is not None:
        subprocess.run([*unmount, str(mounted)], check=True)
"""


def run_retirement_mount_probe(root: Path, mode: str) -> dict[str, object]:
    proc = ["--pid", "--fork", "--mount-proc"] if mode == "spoofed-fdinfo" else []
    try:
        result = subprocess.run(
            ["/usr/bin/unshare", "--user", "--map-root-user", "--mount", "--propagation", "private", *proc,
             sys.executable, "-B", "-c", RETIREMENT_MOUNT_PROBE, str(SCRIPT), str(root),
             os.readlink("/proc/self/ns/mnt"), mode],
            env={"HOME": str(root), "TMPDIR": str(root), "PATH": os.defpath},
            capture_output=True, text=True, timeout=GUARD,
        )
    except FileNotFoundError as error:
        raise unittest.SkipTest(f"private mount probe needs unshare: {error}") from error
    if result.returncode == 77 or (result.returncode == 1 and result.stderr.startswith("unshare: ")):
        raise unittest.SkipTest(result.stdout.strip() or result.stderr.strip())
    assert result.returncode == 0, result.stdout + result.stderr
    print(f"{mode}: {result.stdout.strip()}")
    return json.loads(result.stdout)

def test_retirement_rejects_a_late_bind_when_proc_fdinfo_is_spoofed(tmp_path: Path) -> None:
    result = run_retirement_mount_probe(tmp_path, "spoofed-fdinfo")
    assert result["spoofed_read"] and result["bind_exit"] == 0, result
    assert result["worker"] == 1 and result["preserved"], result



def test_retirement_worker_never_traverses_a_bind_mount_added_at_the_public_path(tmp_path: Path) -> None:
    result = run_retirement_mount_probe(tmp_path, "old-public-path")
    assert result["preserved"], result
    assert result["bind_exit"] != 0, result
    assert result["worker"] == 0, result


def test_retirement_worker_cleans_an_ordinary_same_mount_tree(tmp_path: Path) -> None:
    result = run_retirement_mount_probe(tmp_path, "ordinary")
    assert result["worker"] == 0 and result["claim_removed"] and result["preserved"], result


def test_retirement_worker_refuses_late_bind_through_recreated_public_symlink(tmp_path: Path) -> None:
    result = run_retirement_mount_probe(tmp_path, "public-symlink")
    assert result["bind_exit"] == 0 and result["preserved"], result
    assert result["worker"] == 1 and not result["claim_removed"], result


def test_retirement_worker_detects_bind_after_claimed_ancestor_moves(tmp_path: Path) -> None:
    result = run_retirement_mount_probe(tmp_path, "ancestor")
    assert result["bind_exit"] == 0 and result["preserved"], result
    assert result["worker"] == 1 and result["restored_owned_bytes"] and result["moved_claim_removed"], result



def test_retirement_preopened_same_user_handle_survives_the_claim(tmp_path: Path) -> None:
    """A staging rename does not revoke a held descriptor. A separate bind mount gives EXDEV."""
    result = run_retirement_mount_probe(tmp_path, "preopened")
    assert result["held_handle_can_rename"] and result["staging_rename_errno"] == "EXDEV", result
    assert result["bind_exit"] == 0 and result["preserved"], result
    assert result["worker"] == 1 and not result["claim_removed"], result


def test_retirement_worker_keeps_payload_replaced_after_ownership_check(tmp_path: Path) -> None:
    payload = FOLLOW.owned_retirement(tmp_path / "queue", "retired")
    original = tmp_path / "original-payload"
    (payload / "old").write_bytes(b"retired data\n")
    sentinel = payload / "keep"
    assert FOLLOW.owns_retirement(payload.parent)
    rename = FOLLOW.rename_noreplace
    intervened = False

    def replace_payload_before_claim(source: str, target: str, from_fd: int, to_fd: int) -> None:
        nonlocal intervened
        if not intervened:
            payload.rename(original)
            payload.mkdir()
            sentinel.write_bytes(b"personal backup\n")
            intervened = True
        rename(source, target, from_fd, to_fd)

    # A scheduler's successful preflight does not authorize what the worker claims.
    with unittest.mock.patch.object(FOLLOW, "rename_noreplace", replace_payload_before_claim):
        result = FOLLOW.delete_owned_retirement(payload.parent)

    assert original.is_dir(), "the fixture did not move the verified payload"
    assert sentinel.is_file(), f"worker deleted the unrelated replacement at {sentinel}"
    assert sentinel.read_bytes() == b"personal backup\n"
    assert (payload.parent / "owner").is_file()
    assert (original / "old").read_bytes() == b"retired data\n"
    assert result == 1


def test_retirement_worker_keeps_queue_replaced_after_ownership_check(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, "retired")
    entry = payload.parent
    (payload / "old").write_bytes(b"retired data\n")
    original = tmp_path / "original-queue"
    assert FOLLOW.owns_retirement(entry)
    verify = FOLLOW.require_unmounted_retirement

    def replace_queue_after_check(*args) -> None:
        verify(*args)
        queue.rename(original)
        assert not (original / entry.name).exists(), "the worker did not claim the entry before deletion"
        entry.mkdir(parents=True)
        (entry / "keep").write_bytes(b"unrelated bytes\n")

    with unittest.mock.patch.object(FOLLOW, "require_unmounted_retirement", replace_queue_after_check):
        result = FOLLOW.delete_owned_retirement(entry)

    assert original.is_dir(), "the fixture did not move the verified queue"
    assert (entry / "keep").read_bytes() == b"unrelated bytes\n"
    assert not (original / entry.name).exists()
    assert not (FOLLOW.retirement_staging(queue) / entry.name).exists()
    assert result == 0


def test_retirement_returns_an_unexpected_symlink_without_following_it(tmp_path: Path) -> None:
    payload = FOLLOW.owned_retirement(tmp_path / "queue", "retired")
    entry = payload.parent
    assert FOLLOW.owns_retirement(entry)
    entry.rename(tmp_path / "old-owned-entry")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "keep"
    sentinel.write_bytes(b"unrelated bytes\n")
    entry.symlink_to(unrelated, target_is_directory=True)

    assert FOLLOW.delete_owned_retirement(entry) == 1

    assert entry.is_symlink() and entry.readlink() == unrelated
    assert not list(FOLLOW.retirement_staging(entry.parent).iterdir())
    assert sentinel.read_bytes() == b"unrelated bytes\n"


def retry_retirement(queue: Path, *, clone: Path | None = None) -> tuple[list[int], list[str]]:
    exits: list[int] = []

    def run_worker(args: list[str]) -> None:
        exits.append(FOLLOW.delete_owned_retirement(Path(args[-1])))

    with unittest.mock.patch.object(FOLLOW, "run_cleanup_unit", run_worker):
        if clone is None:
            return exits, FOLLOW.delete_retired(queue)
        with unittest.TestCase().assertRaises((FOLLOW.TeamCatalogStopped, OSError)):
            FOLLOW.discard_staged_clone(clone)
        return exits, []


def check_claim_survives_replaced_queue(tmp_path: Path, *, symlink: bool, staged: bool = False) -> None:
    clone = tmp_path / "agent-infra-catalog"
    root = FOLLOW.clone_staging_root(clone)
    queue = root / "retired" if staged else tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, "retired")
    (payload / "old").write_bytes(b"retired bytes\n")
    owned_inode = (payload / "old").stat().st_ino
    claimed = FOLLOW.retirement_staging(queue) / payload.parent.name
    unlink = os.unlink

    def refuse_owned_unlink(name: str, *, dir_fd: int | None = None) -> None:
        if dir_fd is not None and os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino == owned_inode:
            raise OSError(errno.EACCES, "fixture refuses payload unlink")
        unlink(name, dir_fd=dir_fd)

    with unittest.mock.patch.object(FOLLOW.os, "unlink", refuse_owned_unlink):
        assert FOLLOW.delete_owned_retirement(payload.parent) == 1
    assert (claimed / "data/old").read_bytes() == b"retired bytes\n"
    queue.rmdir()
    if symlink:
        outside = tmp_path / "outside"
        outside.mkdir()
        keep = outside / "keep"
        queue.symlink_to(outside, target_is_directory=True)
    else:
        keep = queue
    keep.write_bytes(b"unrelated bytes\n")

    if staged:
        checkout = root / "checkout"
        checkout.mkdir()
        (checkout / "keep").write_bytes(b"checkout awaiting retirement\n")
        (root / "owner").write_bytes(FOLLOW.clone_staging_identity(root) + FOLLOW.clone_staging_identity(checkout))
        exits, notes = retry_retirement(queue, clone=clone)
        assert (checkout / "keep").read_bytes() == b"checkout awaiting retirement\n"
    else:
        exits, notes = retry_retirement(queue)

    assert exits == [0], (exits, notes)
    assert not claimed.exists()
    assert queue.is_symlink() == symlink
    assert keep.read_bytes() == b"unrelated bytes\n"


def test_retirement_resumes_a_claim_when_the_public_queue_is_a_symlink(tmp_path: Path) -> None:
    check_claim_survives_replaced_queue(tmp_path, symlink=True)


def test_retirement_resumes_a_claim_when_the_public_queue_is_a_file(tmp_path: Path) -> None:
    check_claim_survives_replaced_queue(tmp_path, symlink=False)


def test_staged_checkout_resumes_a_claim_when_the_public_queue_is_a_symlink(tmp_path: Path) -> None:
    check_claim_survives_replaced_queue(tmp_path, symlink=True, staged=True)


def test_staged_checkout_resumes_a_claim_when_the_public_queue_is_a_file(tmp_path: Path) -> None:
    check_claim_survives_replaced_queue(tmp_path, symlink=False, staged=True)


def check_retirement_retries_after_removal_rename(
    tmp_path: Path, kind: str, *, replace: bool = False, claim_prefix: str = "retired",
) -> None:
    queue = tmp_path / "queue"
    payload = FOLLOW.owned_retirement(queue, claim_prefix)
    snap = tmp_path / "reached-rmdir"
    (payload / "owned").write_bytes(b"owned data\n")
    driver = r"""
import functools
import os
from pathlib import Path
import runpy
import signal
import sys

script, entry, snap = map(Path, sys.argv[1:4])
kind = sys.argv[4]
follow = runpy.run_path(str(script))
fixed = {"file": None, "data": "data", "claim": entry.name, "marker": ".finishing-" + entry.name}[kind]
role = None if kind == "file" else kind

def kill_before_removal(remove, path, *, dir_fd=None):
    moved = follow["RETIREMENT_REMOVAL"].fullmatch(path)
    if dir_fd is not None and moved and moved["role"] == role:
        parent = Path(os.readlink(f"/proc/self/fd/{dir_fd}"))
        renamed = parent / path
        if fixed is not None:
            assert not (parent / fixed).exists()
        if kind in ("data", "claim"):
            assert renamed.is_dir() and not list(renamed.iterdir())
        snap.write_text(str(renamed))
        os.kill(os.getpid(), signal.SIGKILL)
    remove(path, dir_fd=dir_fd)

os.rmdir = functools.partial(kill_before_removal, os.rmdir)
os.unlink = functools.partial(kill_before_removal, os.unlink)
raise SystemExit(follow["delete_owned_retirement"](entry))
"""
    run = subprocess.run([sys.executable, "-B", "-c", driver, str(SCRIPT), str(payload.parent), str(snap), kind],
                         env={"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": os.defpath},
                         capture_output=True, text=True, timeout=GUARD)
    assert run.returncode == -signal.SIGKILL, run.stdout + run.stderr
    renamed = Path(snap.read_text())
    assert renamed.exists(), renamed
    stage = FOLLOW.retirement_staging(queue)
    replacement_inode = None
    if replace:
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"unrelated bytes")
        replacement_inode = replacement.stat().st_ino
        replacement.replace(renamed)

    exits, notes = retry_retirement(queue)

    if replacement_inode is not None:
        assert exits == [1], (exits, notes)
        assert renamed.stat().st_ino == replacement_inode and renamed.read_bytes() == b"unrelated bytes"
    else:
        assert exits == [0], (exits, notes)
        assert not list(stage.iterdir())


def test_retirement_retries_after_kill_at_the_empty_claim(tmp_path: Path) -> None:
    check_retirement_retries_after_removal_rename(tmp_path, "claim")


def test_retirement_retries_after_kill_at_the_data_removal(tmp_path: Path) -> None:
    check_retirement_retries_after_removal_rename(tmp_path, "data")


def test_retirement_retries_after_kill_at_the_marker_removal(tmp_path: Path) -> None:
    check_retirement_retries_after_removal_rename(tmp_path, "marker", claim_prefix="r" * 180)


def test_retirement_does_not_adopt_a_replacement_at_an_interrupted_random_name(tmp_path: Path) -> None:
    check_retirement_retries_after_removal_rename(tmp_path, "file", replace=True)


class TeamCatalogStep(unittest.TestCase):
    """The team catalog step of dotfiles-follow: the rows of the state table of INFRA-5366's plan.

    Each run gets a machine of its own: a git repository holding the lock (fake_omp.TEAM_LOCK), with
    the fake omp of fake_omp.py as its shims/omp and as `omp` on PATH, the row's installed records,
    and the fake's state (its registrations and the catalog's current name). A run is the mode as a
    subprocess, `dotfiles-follow --team-catalog --repo <checkout>` (F, the sync's call) or with
    --installer (I, installers/omp.sh's call), or follow's own run, install_marketplace_plugins, in
    this process. A row asserts the exact Oh My Pi calls, the installed records and registrations
    after the run, its failures and exit status, and that the lock holds HEAD's bytes after it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cleanup_jobs = self.root / "cleanup-jobs"
        cleanup_jobs.mkdir()
        self.addCleanup(self.wait_for_cleanup_jobs, cleanup_jobs)
        self.fakebin = fake_omp.write(self.root / "bin" / "omp").parent
        # A systemd user manager of this machine's own would start the deletions a run asks for, so
        # the runs get a fake one (FAKE_SYSTEMD_RUN), which runs them here.
        (self.fakebin / "systemd-run").write_text(FAKE_SYSTEMD_RUN)
        (self.fakebin / "systemd-run").chmod(0o755)
        self.config = self.root / "config"
        home = self.root / "home"
        home.mkdir()
        self.machines = 0
        # Nothing of this process's environment but what the runs need: no OMP_PROFILE, PI_PROFILE
        # or PI_CODING_AGENT_DIR of the session that runs the tests.
        self.env = {
            "PATH": os.pathsep.join([str(self.fakebin), str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]),
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "XDG_CONFIG_HOME": str(self.config),
            "FAKE_SYSTEMD_RUN_PENDING_DIR": str(cleanup_jobs),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }

    def wait_for_cleanup_jobs(self, jobs: Path) -> None:
        # A worker can move a queue entry while TemporaryDirectory is enumerating it.
        deadline = time.monotonic() + GUARD
        while pending := sorted(jobs.iterdir()):
            self.assertLess(time.monotonic(), deadline, f"cleanup jobs still running: {pending}")
            time.sleep(0.02)

    def git(self, repo: Path, *args: str) -> bytes:
        return subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True, capture_output=True).stdout

    def machine(
        self,
        installed: dict[str, str],
        registrations: list[tuple[str, str]],
        catalog: str,
        versions: dict[str, str] | None = None,
        *,
        home_checkout: bool = False,
        **state: object,
    ) -> SimpleNamespace:
        """A machine whose Oh My Pi holds INSTALLED ({ID: version}) and REGISTRATIONS, in order,
        while the team catalog is now named CATALOG and gives VERSIONS (0.2.0 for a plugin it does
        not name); STATE is more of the fake's state."""
        self.machines += 1
        root = self.root / f"machine-{self.machines}"
        home = root / "home" if home_checkout else Path(self.env["HOME"])
        repo = home / ".dotfiles" if home_checkout else root / "dotfiles"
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
        # Each machine's own Oh My Pi registry, in OMP_CONFIG_ROOT: the fake and the follower read it.
        env = {**self.env, "HOME": str(home), "FAKE_OMP_STATE": str(state_path), "FAKE_OMP_LOG": str(log),
               "OMP_CONFIG_ROOT": str(root / "omp")}
        # theorem-labs/agent-infra's main, which with_replacement publishes, and the data directory
        # that holds the replacement's local catalog, agent-infra-catalog.
        remote, data = root / "agent-infra", root / "data"
        env.update(fake_omp.agent_infra_env(remote, data, env))
        return SimpleNamespace(repo=repo, lock=lock, state=state_path, log=log, env=env, remote=remote,
                               clone=(data / "agent-infra-catalog").resolve(), registry=root / "omp/marketplaces.json")

    @staticmethod
    def calls(machine: SimpleNamespace) -> list[list[str]]:
        return fake_omp.read_args(machine.log)

    @staticmethod
    def installed(machine: SimpleNamespace) -> dict[str, object]:
        return fake_omp.read_installed(machine.lock.parent / "installed_plugins.json")

    @staticmethod
    def registrations(machine: SimpleNamespace) -> list[list[str]]:
        return fake_omp.read_registrations(machine.state, machine.registry)

    def assert_lock_at_head(self, machine: SimpleNamespace) -> None:
        self.assertEqual(machine.lock.read_bytes(), self.git(machine.repo, "show", f"HEAD:{FOLLOW.MARKETPLACE_LOCK}"))

    def mode(
        self, machine: SimpleNamespace, *flags: str, env: dict[str, str] | None = None, timeout: int | None = None,
    ) -> Run:
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--team-catalog", *flags, "--repo", str(machine.repo)],
            env=env or machine.env, capture_output=True, text=True, timeout=GUARD if timeout is None else timeout,
            stdin=subprocess.DEVNULL,
        )
        return Run(done.returncode, failure_blocks(done.stderr, lambda line: line.startswith(MODE_FAILURE)), done.stdout, done.stderr)

    def mode_with_failed_claude_finalization(self, machine: SimpleNamespace) -> Run:
        home = machine.repo.parent
        (home / ".dotfiles").symlink_to(machine.repo, target_is_directory=True)
        updater = machine.repo / "scripts/claude-plugins-update"
        updater.parent.mkdir()
        updater.write_text("#!/bin/sh\nexit 13\n")
        updater.chmod(0o755)
        env = {**machine.env, "HOME": str(home), "FAKE_OMP_TEAM_REMOTE": str(machine.remote),
               "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_1": f"url.{machine.remote.as_uri()}.insteadOf",
               "GIT_CONFIG_VALUE_1": "https://github.com/theorem-labs/verification-skills.git"}
        run = self.mode(machine, env=env)
        self.assertIn("`scripts/claude-plugins-update` exited 13", run.err, run.context())
        return run

    def follow(self, machine: SimpleNamespace) -> Run:
        with unittest.mock.patch.dict(os.environ, machine.env, clear=True):
            why = FOLLOW.install_marketplace_plugins(machine.repo, 60.0)
        return Run(1 if why else 0, failure_blocks(why, lambda line: not line[:1].isspace()), "", why)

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

    def assert_installer_with_replacement(
        self, machine: SimpleNamespace, before: list[list[str]], after: list[list[str]],
        installed: Mapping[str, object], registrations: list[tuple[str, str]],
        failures: tuple[tuple[str, ...], ...] = (), *, env: dict[str, str] | None = None,
    ) -> None:
        self.with_replacement(machine, retired=False)
        calls = [*before, *fake_omp.replacement_install_calls(machine.clone), *after]
        self.assert_run(
            machine, self.mode(machine, "--installer", env=env), calls,
            {**installed, "agent-infra@agent-infra": "2.0.0"},
            [*registrations, ("agent-infra", str(machine.clone))], failures,
        )

    def with_replacement(self, machine: SimpleNamespace, *, retired: bool = True) -> None:
        state = fake_omp.read_state(machine.state)
        team = state["catalogs"][S]
        team["versions"].update(engineering="2.0.0", **{"dev-infra": "2.0.0"})
        if retired:
            team["manifest_only"] = ["engineering", "dev-infra"]
        # The catalog of a registration of the repository itself; the local catalog is the clone.
        state["catalogs"]["theorem-labs/agent-infra"] = {
            "name": "agent-infra", "versions": {"agent-infra": "2.0.0"},
        }
        fake_omp.write_state(machine.state, state)
        fake_omp.publish_agent_infra(machine.remote, "2.0.0")

    def test_replacement_failure_keeps_legacy_in_sync(self) -> None:
        self.check_replacement_failure("F")

    def test_replacement_failure_keeps_legacy_in_follow(self) -> None:
        self.check_replacement_failure("follow")

    def test_replacement_failure_keeps_legacy_in_installer(self) -> None:
        self.check_replacement_failure("I")

    def check_replacement_failure(self, mode: str) -> None:
        producer = "agent-infra@agent-infra"
        options = ("skip", "unreachable", "install", "install_noop", "enable", "enable_noop", "two-user-rows")
        for stubs in (False, True):
            for fault in options:
                with self.subTest(stubs=stubs, fault=fault):
                    legacy = at(B, version="0.0.5", plugins=("engineering", "dev-infra"))
                    before = {**retained_at(B, version="0.0.5"), **legacy}
                    machine = self.machine(before, [(B, S)], B, fail={fault: [producer]})
                    self.with_replacement(machine, retired=stubs)
                    if fault == "unreachable":
                        self.unreachable(machine)
                    if not stubs:
                        state = fake_omp.read_state(machine.state)
                        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
                        fake_omp.write_state(machine.state, state)
                    skip = self.config / "omp/skip-marketplaces"
                    if fault == "skip":
                        skip.parent.mkdir(parents=True, exist_ok=True)
                        skip.write_text("theorem-labs/agent-infra\n")
                    records = machine.lock.parent / "installed_plugins.json"
                    initial = json.loads(records.read_bytes())
                    if fault == "two-user-rows":
                        initial["plugins"][producer] = [{"scope": "user", "version": v} for v in ("1.0.0", "1.1.0")]
                        records.write_text(json.dumps(initial))

                    output = io.StringIO()
                    try:
                        with unittest.mock.patch("sys.stdout", output):
                            run = self.run_as(mode, machine)
                    finally:
                        if fault == "skip":
                            skip.unlink()

                    self.assertEqual(run.code, int(mode == "I"), run.context() + output.getvalue())
                    if mode != "I":
                        self.assert_warning(run.out + output.getvalue(), producer)
                    else:
                        self.assertIn(producer, run.err)
                    current = json.loads(records.read_bytes())["plugins"]
                    self.assertEqual({ident: current[ident] for ident in legacy},
                                     {ident: initial["plugins"][ident] for ident in legacy})
                    pins = retained_at(B, version="0.0.5") if mode == "F" else retained_at(B)
                    self.assertEqual({ident: self.installed(machine)[ident] for ident in pins}, pins)
                    self.assertFalse([args for args in self.calls(machine) if len(args) > 2 and args[2] in legacy])
                    self.assertFalse([row for row in current.get(producer, [])
                                      if row["scope"] == "user" and row.get("enabled") is True])
                    if producer in initial["plugins"]:
                        self.assertEqual(current[producer], initial["plugins"][producer])
                    self.assert_lock_at_head(machine)

    def test_installer_activates_replacement_user_copy_alongside_project_copy(self) -> None:
        producer = "agent-infra@agent-infra"
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)
        records = machine.lock.parent / "installed_plugins.json"
        original = json.loads(records.read_bytes())
        project = {"scope": "project", "version": "1.1.0", "enabled": True}
        original["plugins"][producer] = [{"scope": "user", "version": "1.0.0", "enabled": False}, project]
        records.write_text(json.dumps(original))

        run = self.mode(machine, "--installer")

        self.assertEqual(run.code, 0, run.context())
        self.assertIn(["plugin", "enable", producer, "--scope=user"], self.calls(machine))
        current = json.loads(records.read_bytes())["plugins"]
        self.assertEqual(set(current), {*retained_at(B), producer})
        user_after, project_after = current[producer]
        self.assertEqual(project_after, project)
        self.assertEqual((user_after["scope"], user_after["version"], user_after["enabled"]), ("user", "2.0.0", True))
        self.assert_lock_at_head(machine)

    def assert_warning(self, output: str, ident: str) -> None:
        warnings = [line for line in output.splitlines() if "warning:" in line]
        self.assertEqual(len(warnings), 1, output)
        self.assertIn(ident, warnings[0])

    def test_home_checkout_records_catalog_success_and_exposes_both_warnings(self) -> None:
        remote = self.root / "team-source"
        remote.mkdir()
        self.git(remote, "init", "-q", "-b", "main")
        self.git(remote, "commit", "-qm", "team catalog", "--allow-empty")
        revision = self.git(remote, "rev-parse", "HEAD").decode().strip()
        machine = self.machine(at(B), [(B, S)], B, home_checkout=True, registry_file=True,
                               catalogs={S: {"name": B, "removed": ["engineering", "dev-infra"]}})
        fake_omp.write_registry(machine.registry, [(B, S)], machine.lock.parent)
        machine.env.update(FAKE_OMP_TEAM_REMOTE=str(remote), GIT_CONFIG_COUNT="2",
                           GIT_CONFIG_KEY_1=f"url.{remote.as_uri()}.insteadOf",
                           GIT_CONFIG_VALUE_1="https://github.com/theorem-labs/verification-skills.git")
        skip = self.config / "omp/skip-marketplaces"
        skip.parent.mkdir(parents=True)
        skip.write_text("theorem-labs/agent-infra\n")
        scripts = machine.repo / "scripts"
        scripts.mkdir()
        follower = scripts / "dotfiles-follow"
        follower.symlink_to(SCRIPT)
        updater = scripts / "claude-plugins-update"
        updater.write_text("#!/bin/sh\n"
                           "printf '%s\\n' 'claude-plugins-update: warning: fixture warning' "
                           "'claude-plugins-update: routine output'\n")
        updater.chmod(0o755)
        mise = self.fakebin / "mise"
        mise.write_text("#!/bin/sh\nexit 0\n")
        mise.chmod(0o755)

        for mode in ("sync", "follow"):
            with self.subTest(mode=mode):
                if mode == "sync":
                    done = subprocess.run(
                        ["bash", str(SCRIPT.with_name("dotfiles-sync")), "--tools", str(machine.repo)],
                        env=machine.env, capture_output=True, text=True, timeout=GUARD, check=False,
                    )
                    code, output = done.returncode, done.stdout + done.stderr
                else:
                    captured = io.StringIO()
                    with unittest.mock.patch.dict(os.environ, machine.env, clear=True), \
                            unittest.mock.patch("sys.stdout", captured):
                        target = FOLLOW.catalog_target(machine.repo, 60.0)
                        self.assertIsNotNone(target)
                        failure = FOLLOW.install_marketplace_plugins(machine.repo, 60.0, target=target)
                    code, output = int(bool(failure)), captured.getvalue() + failure
                self.assertEqual(code, 0, output)
                self.assertIn("warning:", output)
                self.assertIn("agent-infra@agent-infra", output)
                self.assertIn("claude-plugins-update: warning: fixture warning", output)
                self.assertNotIn("claude-plugins-update: routine output", output)
                self.assertEqual(self.installed(machine), at(B))
                witness = machine.lock.parent / "cache/.team-catalog-success.json"
                self.assertIn(revision, witness.read_text())
                witness.unlink()
                self.assert_lock_at_head(machine)

    def test_team_skip_in_installer_skips_agent_infra_without_starting_omp(self) -> None:
        machine = self.machine({}, [], B)
        self.with_replacement(machine)
        skip = self.config / "omp/skip-marketplaces"
        skip.parent.mkdir(parents=True)
        skip.write_text("theorem-labs/verification-skills\n")

        self.assert_run(machine, self.mode(machine, "--installer"), [], {}, [])

    def test_legacy_uninstall_failure_or_noop_does_not_block_other_plugins(self) -> None:
        ident, other = f"engineering@{B}", f"dev-infra@{B}"
        for mode in ("F", "follow", "I"):
            for fault in ("uninstall", "uninstall_noop"):
                with self.subTest(mode=mode, fault=fault):
                    prior = {ident: "0.0.5", other: "0.0.5"}
                    if mode != "I":
                        prior.update(retained_at(B, version="0.0.5"))
                    machine = self.machine(prior, [(B, S)], B, fail={fault: [ident]})
                    self.with_replacement(machine, retired=False)
                    state = fake_omp.read_state(machine.state)
                    state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
                    fake_omp.write_state(machine.state, state)
                    output = io.StringIO()
                    with unittest.mock.patch("sys.stdout", output):
                        run = self.run_as(mode, machine)

                    self.assertEqual(run.code, 0, run.context() + output.getvalue())
                    self.assert_warning(run.out + output.getvalue(), ident)
                    self.assertIn([*uninstall(ident), "--scope=user"], self.calls(machine))
                    self.assertIn([*uninstall(other), "--scope=user"], self.calls(machine))
                    pins = retained_at(B, version="0.0.5") if mode == "F" else retained_at(B)
                    self.assertEqual(self.installed(machine), {**pins, ident: "0.0.5", "agent-infra@agent-infra": "2.0.0"})
                    self.assert_lock_at_head(machine)

    def test_failed_stub_upgrade_keeps_the_prior_record_and_allows_the_other_stub(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine)
        machine.env["FAKE_OMP_FAIL"] = "engineering"
        records = machine.lock.parent / "installed_plugins.json"
        ident = f"engineering@{B}"
        before = json.loads(records.read_bytes())["plugins"][ident]

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assert_warning(run.out, ident)
        self.assertEqual(json.loads(records.read_bytes())["plugins"][ident], before)
        self.assertEqual(self.installed(machine)[f"dev-infra@{B}"], "2.0.0")
        self.assert_lock_at_head(machine)

    def test_dropped_legacy_copy_without_skill_coverage_is_kept(self) -> None:
        ident = f"engineering@{B}"
        machine = self.machine({ident: "1.0.0"}, [(B, S)], B)
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)
        records = machine.lock.parent / "installed_plugins.json"
        package = machine.repo / "archived-engineering"
        (package / ".claude-plugin").mkdir(parents=True)
        (package / ".claude-plugin/plugin.json").write_text('{"name":"engineering"}')
        skill = package / "skills/uncovered/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("A skill unique to the installed legacy copy\n")
        before = json.loads(records.read_bytes())
        before["plugins"][ident][0]["installPath"] = str(package)
        records.write_text(json.dumps(before))

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assert_warning(run.out, "agent-infra@agent-infra")
        self.assertNotIn([*uninstall(ident), "--scope=user"], self.calls(machine))
        self.assertEqual(json.loads(records.read_bytes())["plugins"][ident], before["plugins"][ident])
        self.assertTrue(skill.is_file())

    def test_rejected_team_catalog_cannot_supply_a_follow_pin(self) -> None:
        for damage in ("empty", "duplicate"):
            with self.subTest(damage=damage):
                ident = f"sample@{B}"
                catalog = {"name": B, "versions": {"sample": "2.0.0"}}
                if damage == "empty":
                    catalog["versions"][""] = "2.0.0"
                else:
                    catalog["duplicate_entry"] = "sample"
                machine = self.machine({ident: "0.0.5"}, [(B, S)], B, catalogs={S: catalog})
                lock = json.loads(machine.lock.read_bytes())
                lock["plugins"]["sample"] = {"version": "1.0.0"}
                machine.lock.write_text(json.dumps(lock))

                run = self.follow(machine)

                self.assertEqual(run.code, 1, run.context())
                self.assertEqual(self.calls(machine), [LIST, update(B)])
                self.assertEqual(self.installed(machine), {ident: "0.0.5"})
                self.assertEqual(json.loads(machine.lock.read_bytes()), lock)

    def test_installer_installs_retained_pins_when_replacement_fails_on_fresh_machine(self) -> None:
        producer = "agent-infra@agent-infra"
        for stubs in (False, True):
            with self.subTest(stubs=stubs):
                machine = self.machine({}, [], B, fail={"install": [producer]})
                self.with_replacement(machine, retired=stubs)
                if not stubs:
                    state = fake_omp.read_state(machine.state)
                    state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
                    fake_omp.write_state(machine.state, state)

                run = self.mode(machine, "--installer")

                self.assertEqual(run.code, 1, run.context())
                self.assertIn(producer, run.err)
                self.assertEqual(self.installed(machine), retained_at(B))
                self.assert_lock_at_head(machine)

    def test_refresh_of_populated_catalog_does_not_install_replacement(self) -> None:
        machine = self.machine(at(B), [(B, S)], B)
        self.with_replacement(machine, retired=False)
        self.assert_run(machine, self.mode(machine), [LIST, update(B)], at(B), [(B, S)])

    def test_sync_and_follow_without_legacy_user_installs_do_not_bootstrap_agent_infra(self) -> None:
        for mode in ("F", "follow"):
            for stubs in (False, True):
                with self.subTest(mode=mode, stubs=stubs):
                    old = retained_at(B)
                    catalog = {"manifest_only": ["engineering", "dev-infra"]} if stubs else {
                        "removed": ["engineering", "dev-infra"],
                    }
                    machine = self.machine(old, [(B, S)], B, catalogs={S: {"name": B, **catalog}})
                    path = machine.lock.parent / "installed_plugins.json"
                    records = json.loads(path.read_text())
                    records["plugins"][f"engineering@{B}"] = [{"scope": "project", "version": "3.0.0"}]
                    path.write_text(json.dumps(records))

                    run = self.run_as(mode, machine)

                    self.assertEqual(run.code, 0, run.context())
                    self.assert_run(machine, run, [LIST, update(B)], {**old, f"engineering@{B}": "3.0.0"}, [(B, S)])
                    self.assertEqual(json.loads(path.read_text()), records)

    def test_new_team_registration_does_not_adopt_and_remove_an_orphan_in_one_run(self) -> None:
        orphan = f"engineering@{B}"
        machine = self.machine({orphan: "1.0.0"}, [], B)
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)

        self.assert_run(machine, self.mode(machine), [LIST, ADD, LIST], {orphan: "1.0.0"}, [(B, S)])

        self.assert_run(
            machine, self.mode(machine),
            [LIST, ADD, LIST, LIST, update(B), *fake_omp.replacement_install_calls(machine.clone),
             ["plugin", "uninstall", orphan, "--scope=user"]],
            {"agent-infra@agent-infra": "2.0.0"}, [(B, S), ("agent-infra", str(machine.clone))],
        )

    def test_malformed_catalog_name_cannot_be_treated_as_a_removed_plugin(self) -> None:
        ident = f"engineering@{B}"
        machine = self.machine({ident: "1.0.0"}, [(B, S)], B, {"": "2.0.0"})
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering"]
        fake_omp.write_state(machine.state, state)

        run = self.mode(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assert_run(machine, run, [LIST, update(B)], {ident: "1.0.0"}, [(B, S)],
                        ((),))

    def test_manifest_only_release_does_not_remove_older_catalog_ids(self) -> None:
        machine = self.machine(at(A), [(A, S)], B)
        self.with_replacement(machine)
        self.assert_run(
            machine, self.mode(machine), [
                LIST, update(A), ADD, LIST, uninstall(f"verification@{A}"),
                uninstall(f"tasks@{A}"), install(f"verification@{B}"), install(f"tasks@{B}"),
            ],
            {**at(A, plugins=("engineering", "dev-infra")), **at(B, plugins=("verification", "tasks"))},
            [(A, S), (B, S)],
        )

    def test_older_catalog_stub_does_not_block_another_legacy_id_or_the_installer(self) -> None:
        producer = "agent-infra@agent-infra"
        old_stub, other = f"engineering@{A}", f"dev-infra@{A}"
        for registered, partial in ((True, False), (False, False), (True, True)):
            for mode in ("F", "follow", "I"):
                with self.subTest(registered=registered, partial=partial, mode=mode):
                    legacy = {old_stub: "1.0.0", **({other: "1.0.0"} if registered else {})}
                    registrations = [(A, S), (B, S)] if registered else [(B, S)]
                    machine = self.machine({**retained_at(B), **legacy}, registrations, B)
                    self.with_replacement(machine)
                    if partial:
                        state = fake_omp.read_state(machine.state)
                        state["catalogs"][S]["manifest_only"] = ["engineering"]
                        state["catalogs"][S]["removed"] = ["dev-infra"]
                        fake_omp.write_state(machine.state, state)
                    output = io.StringIO()
                    with unittest.mock.patch("sys.stdout", output):
                        run = self.run_as(mode, machine)

                    self.assertEqual(run.code, 0, run.context() + output.getvalue())
                    if not partial:
                        self.assert_warning(run.out + output.getvalue(), old_stub)
                    if partial:
                        del legacy[other]
                        self.assertIn([*uninstall(other), "--scope=user"], self.calls(machine))
                    if partial or mode == "I":
                        legacy[producer] = "2.0.0"
                        self.assertIn(["plugin", "enable", producer, "--scope=user"], self.calls(machine))
                    self.assertEqual(self.installed(machine), {**retained_at(B), **legacy})
                    self.assert_lock_at_head(machine)

    def test_follow_upgrades_an_older_pin_while_the_catalog_still_publishes_its_payload(self) -> None:
        catalog = "verification-skills"
        ident = f"dev-infra@{catalog}"
        machine = self.machine({ident: "0.2.0"}, [(catalog, S)], catalog, {"dev-infra": "0.3.1"})
        lock = json.loads(machine.lock.read_bytes())
        lock["plugins"]["dev-infra"] = {"version": "0.3.1"}
        machine.lock.write_text(json.dumps(lock))
        self.git(machine.repo, "commit", "-qam", "pin the published dev-infra payload")

        self.assert_run(machine, self.follow(machine), [LIST, update(catalog), upgrade(ident)],
                        {ident: "0.3.1"}, [(catalog, S)])

    def test_manifest_only_release_upgrades_selected_installs_after_enable(self) -> None:
        producer = "agent-infra@agent-infra"
        unrelated = f"sample@{O}"
        existing = {**at(B), unrelated: "0.1.0"}
        registrations = [(B, S), (O, fake_omp.OTHER_SOURCE)]
        machine = self.machine(existing, registrations, B)
        self.with_replacement(machine)
        # A project's newer row and a same-version user payload must not hide the old skills.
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
        wanted = {**existing, producer: "2.0.0", f"engineering@{B}": "3.0.0", f"dev-infra@{B}": "2.0.0"}
        registered = [*registrations, ("agent-infra", str(machine.clone))]

        self.assert_run(machine, self.mode(machine), [
            LIST, update(B), ["plugin", "marketplace", "add", str(machine.clone)],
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
            LIST, update("agent-infra"), update(B),
        ], wanted, registered)

    def test_installer_does_not_add_user_install_for_legacy_project_plugin(self) -> None:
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
        self.assertNotIn([*install(ident), "--scope=user"], self.calls(machine))
        self.assertEqual(json.loads(path.read_bytes())["plugins"][ident], [project])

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
        registrations = [(B, S), ("agent-infra", "theorem-labs/agent-infra")]
        machine = self.machine(installed, registrations, B, registry_file=True)
        self.with_replacement(machine)
        fake_omp.write_registry(machine.registry, registrations, machine.lock.parent)
        result = self.mode(machine, env={**machine.env, "FAKE_OMP_FAIL": "agent-infra"})
        self.assertEqual(result.code, 1, result.context())
        self.assertIn(f"plugin upgrade {producer}", result.err)
        self.assertEqual(self.calls(machine)[-1], ["plugin", "upgrade", producer, "--scope=user"])
        self.assertEqual(self.installed(machine), installed)
        self.assert_lock_at_head(machine)

    def replacement_machine(self, registration: str | None, *, home_checkout: bool = False) -> SimpleNamespace:
        """A machine in the move to agent-infra: the four at 0.2.0 under B, engineering and
        dev-infra manifest-only at 2.0.0 in the catalog, agent-infra 2.0.0 on theorem-labs/agent-infra's
        main, agent-infra@agent-infra installed at 2.0.0, and agent-infra registered from
        REGISTRATION (none when None) in Oh My Pi's registry. A registration of the repository has
        its download as Oh My Pi leaves it: the clone of the whole repository (OLD_CLONE files)."""
        registrations = [(B, S)] + ([("agent-infra", registration)] if registration else [])
        machine = self.machine({**at(B), "agent-infra@agent-infra": "2.0.0"}, registrations, B,
                               home_checkout=home_checkout, registry_file=True)
        self.with_replacement(machine)
        fake_omp.write_registry(machine.registry, registrations, machine.lock.parent)
        machine.download = machine.lock.parent / "cache/marketplaces/agent-infra"
        machine.retired = machine.lock.parent / "cache/.retired-marketplaces"
        if registration == "theorem-labs/agent-infra":
            for path in OLD_CLONE:
                (machine.download / path).parent.mkdir(parents=True, exist_ok=True)
                (machine.download / path).write_text(f"old clone: {path}\n")
        return machine

    def assert_sparse_clone(self, machine: SimpleNamespace, commit: str) -> None:
        """Check the sparse partial clone at COMMIT and the files Git put on disk."""
        clone = machine.clone
        self.assertEqual(self.git(clone, "rev-parse", "HEAD").decode().strip(), commit)
        self.assertEqual(self.git(clone, "config", "--bool", "core.sparseCheckout").decode().strip(), "true")
        self.assertEqual(self.git(clone, "config", "remote.origin.partialclonefilter").decode().strip(), "blob:none")
        for path in ("README.md", ".claude-plugin/marketplace.json", "plugins/agent-infra/skills/sample/SKILL.md"):
            self.assertEqual((clone / path).read_bytes(), self.git(machine.remote, "show", f"{commit}:{path}"), path)
        outside = Path(fake_omp.OUTSIDE_PATHS)
        self.assertTrue((machine.remote / outside).is_file(), outside)
        self.assertFalse(os.path.lexists(clone / outside.parts[0]), outside)
        sibling = Path(fake_omp.SIBLING_PLUGIN)
        self.assertTrue((machine.remote / sibling).is_file(), sibling)
        self.assertFalse(os.path.lexists(clone / sibling.parent), sibling)

    def registered_row(self, machine: SimpleNamespace) -> dict[str, str]:
        """agent-infra's one row in Oh My Pi's registry."""
        rows = [row for row in json.loads(machine.registry.read_text())["marketplaces"] if row["name"] == "agent-infra"]
        self.assertEqual(len(rows), 1, machine.registry.read_text())
        return rows[0]

    def assert_registered_from_clone(self, machine: SimpleNamespace) -> None:
        row = self.registered_row(machine)
        self.assertEqual((row["sourceType"], row["sourceUri"], row["catalogPath"]),
                         ("local", str(machine.clone), str(machine.download / "marketplace.json")))

    def check_legacy_replacement_failure(
        self, mode: str, fault: str, registration: str | None, *, has_legacy: bool,
    ) -> None:
        producer = "agent-infra@agent-infra"
        retired = ("engineering", "dev-infra")
        legacy_ids = tuple(f"{name}@{B}" for name in retired)
        machine = self.replacement_machine(registration, home_checkout=True)
        records = machine.lock.parent / "installed_plugins.json"
        initial = json.loads(records.read_bytes())
        if not has_legacy:
            for ident in legacy_ids:
                del initial["plugins"][ident]
        if fault == "install":
            del initial["plugins"][producer]
        else:
            initial["plugins"][producer][0]["enabled"] = False
        records.write_text(json.dumps(initial))
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = list(retired)
        state["fail"] = {fault: [producer]}
        fake_omp.write_state(machine.state, state)
        machine.env.update(FAKE_OMP_TEAM_REMOTE=str(machine.remote), GIT_CONFIG_COUNT="2",
                           GIT_CONFIG_KEY_1=f"url.{machine.remote.as_uri()}.insteadOf",
                           GIT_CONFIG_VALUE_1="https://github.com/theorem-labs/verification-skills.git")
        updater = machine.repo / "scripts/claude-plugins-update"
        updater.parent.mkdir()
        updater.write_text("#!/bin/sh\nprintf '%s\\n' ran > \"$HOME/claude-ran\"\n")
        updater.chmod(0o755)

        output = io.StringIO()
        with unittest.mock.patch("sys.stdout", output):
            run = self.run_as(mode, machine)

        self.assertEqual(["plugin", fault, producer, "--scope=user"] in self.calls(machine), has_legacy)
        notes = run.out + output.getvalue()
        self.assertEqual(run.code, 0, run.context() + notes)
        if has_legacy:
            self.assert_warning(notes, producer)
        else:
            self.assertNotIn("warning:", notes)
        current = json.loads(records.read_bytes())["plugins"]
        self.assertEqual({ident: current.get(ident) for ident in legacy_ids},
                         {ident: initial["plugins"].get(ident) for ident in legacy_ids})
        self.assertFalse(any(row.get("enabled", True) for row in current.get(producer, [])))
        self.assert_registered_from_clone(machine)
        self.assertFalse(machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover").is_symlink())
        self.assertEqual((Path(machine.env["HOME"]) / "claude-ran").read_text(), "ran\n")
        self.assert_lock_at_head(machine)

    def test_cutover_warns_when_legacy_replacement_fails(self) -> None:
        for mode in ("F", "follow"):
            for fault in ("install", "enable"):
                with self.subTest(mode=mode, fault=fault):
                    self.check_legacy_replacement_failure(
                        mode, fault, "theorem-labs/agent-infra", has_legacy=True,
                    )

    def test_without_cutover_warns_when_legacy_replacement_fails(self) -> None:
        for fault in ("install", "enable"):
            with self.subTest(fault=fault):
                self.check_legacy_replacement_failure("F", fault, None, has_legacy=True)

    def test_cutover_without_legacy_does_not_activate_replacement(self) -> None:
        for fault in ("install", "enable"):
            with self.subTest(fault=fault):
                self.check_legacy_replacement_failure(
                    "F", fault, "theorem-labs/agent-infra", has_legacy=False,
                )

    def installed_skill(self, machine: SimpleNamespace) -> str:
        row, = json.loads((machine.lock.parent / "installed_plugins.json").read_text())["plugins"]["agent-infra@agent-infra"]
        return (Path(row["installPath"]) / "skills/sample/SKILL.md").read_text()

    def installed_skills(self, machine: SimpleNamespace) -> list[str]:
        row, = json.loads((machine.lock.parent / "installed_plugins.json").read_text())["plugins"]["agent-infra@agent-infra"]
        return sorted(str(path.relative_to(row["installPath"])) for path in Path(row["installPath"]).rglob("*") if path.is_file())

    def unreachable(self, machine: SimpleNamespace) -> None:
        """Git cannot reach theorem-labs/agent-infra from MACHINE from now on."""
        key = next(key for key, value in machine.env.items() if value == f"url.file://{machine.remote}.insteadOf")
        machine.env[key] = f"url.file://{machine.remote}-unreachable.insteadOf"

    def wait_retired_deleted(self, machine: SimpleNamespace, seconds: float = 120.0) -> None:
        """Wait for public queue entries and claimed entries to finish deleting."""
        paths = (machine.retired, FOLLOW.retirement_staging(machine.retired))
        deadline = time.monotonic() + seconds
        while remaining := [str(entry) for root in paths if root.is_dir() for entry in root.iterdir()]:
            self.assertLess(time.monotonic(), deadline, sorted(remaining))
            time.sleep(0.2)

    def test_without_retirement_stubs_a_refresh_updates_an_installed_replacement(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        self.assertEqual(self.mode(machine).code, 0)
        state = fake_omp.read_state(machine.state)
        del state["catalogs"][S]["manifest_only"]
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)
        main = fake_omp.publish_agent_infra(machine.remote, None, "Versionless refresh without stubs\n")

        run = self.mode(machine)

        self.assert_sparse_clone(machine, main)
        self.assertEqual((run.code, self.installed_skill(machine)), (0, "Versionless refresh without stubs\n"), run.context())

    def test_installer_uses_the_replacement_when_legacy_ids_are_removed(self) -> None:
        machine = self.machine({}, [(B, S)], B)
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)

        run = self.mode(machine, "--installer")

        self.assertEqual(run.code, 0, run.context())
        self.assertEqual(self.installed(machine), {**at(B, plugins=("verification", "tasks")),
                                                  "agent-infra@agent-infra": "2.0.0"})

    def test_sync_removes_only_missing_legacy_user_installs_from_the_team_catalog(self) -> None:
        other = f"engineering@{O}"
        registrations = [(B, S), (O, fake_omp.OTHER_SOURCE)]
        machine = self.machine({**at(B), other: "4.0.0"}, registrations, B)
        self.with_replacement(machine, retired=False)
        state = fake_omp.read_state(machine.state)
        state["catalogs"][S]["removed"] = ["engineering", "dev-infra"]
        fake_omp.write_state(machine.state, state)
        installed_path = machine.lock.parent / "installed_plugins.json"
        installed = json.loads(installed_path.read_text())
        project = {"scope": "project", "version": "3.0.0"}
        installed["plugins"][f"engineering@{B}"].append(project)
        installed_path.write_text(json.dumps(installed))

        run = self.mode(machine)

        self.assert_run(
            machine, run, [LIST, update(B), *fake_omp.replacement_install_calls(machine.clone),
                           ["plugin", "uninstall", f"engineering@{B}", "--scope=user"],
                           ["plugin", "uninstall", f"dev-infra@{B}", "--scope=user"]],
            {**retained_at(B), other: "4.0.0", f"engineering@{B}": "3.0.0",
             "agent-infra@agent-infra": "2.0.0"},
            [*registrations, ("agent-infra", str(machine.clone))],
        )
        self.assertEqual(json.loads(installed_path.read_text())["plugins"][f"engineering@{B}"], [project])

    def test_catalog_staging_cleanup_keeps_the_neighbouring_backup(self) -> None:
        machine = self.replacement_machine(None)
        neighbour = machine.clone.parent / ".agent-infra-catalog-personal-backup"
        neighbour.mkdir(parents=True)
        sentinel = neighbour / "sentinel"
        sentinel.write_bytes(b"personal backup\n")
        calls = self.root / "cleanup-calls"

        run = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_LOG": str(calls)})

        self.assertEqual(run.code, 0, run.context())
        if calls.exists() and str(neighbour) in calls.read_text():
            deadline = time.monotonic() + GUARD
            while sentinel.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertTrue(sentinel.is_file(), run.context())
        self.assertEqual(sentinel.read_bytes(), b"personal backup\n")

    def test_a_switch_requires_a_working_cleanup_launcher(self) -> None:
        for fails in (False, True):
            with self.subTest(launcher="fails" if fails else "absent"):
                machine = self.replacement_machine("theorem-labs/agent-infra")
                local_bin = machine.repo.parent / "bin"
                local_bin.mkdir()
                for tool in ("git", "rm", "setsid", "python3"):
                    (local_bin / tool).symlink_to(Path("/usr/bin") / tool)
                if fails:
                    (local_bin / "systemd-run").symlink_to(self.fakebin / "systemd-run")
                env = {**machine.env, "PATH": str(local_bin), "FAKE_SYSTEMD_RUN_FAIL": "1"}
                before = machine.registry.read_bytes()

                run = self.mode(machine, env=env)

                self.assertEqual(run.code, 1, run.context())
                self.assertEqual(machine.registry.read_bytes(), before)
                self.assertTrue(all((machine.download / path).is_file() for path in OLD_CLONE))
                self.assertFalse(machine.retired.exists())

    def test_different_data_homes_cannot_advance_one_registered_clone_concurrently(self) -> None:
        first = self.replacement_machine("theorem-labs/agent-infra")
        self.assertEqual(self.mode(first).code, 0)
        second = self.replacement_machine(str(first.clone))
        origin_key = next(key for key, value in second.env.items() if value == f"url.file://{second.remote}.insteadOf")
        second.env[origin_key] = f"url.file://{first.remote}.insteadOf"
        self.assertNotEqual(first.env["XDG_DATA_HOME"], second.env["XDG_DATA_HOME"])
        original = self.git(first.clone, "rev-parse", "HEAD").decode().strip()
        marker = self.root / "hold-shared-clone"
        state = fake_omp.read_state(first.state)
        state["sleep"] = {"args": update(B), "seconds": GUARD, "marker": str(marker)}
        fake_omp.write_state(first.state, state)
        with subprocess.Popen(
            [sys.executable, str(SCRIPT), "--team-catalog", "--repo", str(first.repo)], env=first.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
        ) as proc:
            try:
                deadline = time.monotonic() + GUARD
                while not marker.exists():
                    self.assertIsNone(proc.poll(), proc.returncode)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                tip = fake_omp.publish_agent_infra(first.remote, "2.1.0", "New shared clone tip\n")
                self.assertNotEqual(original, tip)
                blocked = self.mode(second)
                head = self.git(first.clone, "rev-parse", "HEAD").decode().strip()
                self.assertEqual((blocked.code, head), (1, original), blocked.context())
                self.assertIn("cannot lock", blocked.err)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=GUARD)
        retried = self.mode(second)
        self.assertEqual(retried.code, 0, retried.context())
        self.assertEqual(self.git(first.clone, "rev-parse", "HEAD").decode().strip(), tip)

    def cutover_machine(self) -> SimpleNamespace:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        root = machine.repo.parent
        for key in ("HOME", "TMPDIR"):
            path = root / key.lower()
            path.mkdir()
            machine.env[key] = str(path)
        package = machine.lock.parent / "cache/plugins" / f"engineering@{B}"
        skill = package / "skills/sample/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"old engineering skills\n")
        runtime = machine.lock.parent / "node_modules"
        runtime.mkdir()
        (runtime / "engineering").symlink_to(Path("../cache/plugins") / package.name)
        team = machine.download.parent / B / "marketplace.json"
        team.parent.mkdir()
        team.write_bytes(b'{"name": "the prior team download"}\n')
        return machine

    def cutover_snapshot(
        self, machine: SimpleNamespace, *, compare_success: bool = False,
    ) -> dict[str, bytes | tuple[str, str] | str | None]:
        root = machine.repo.parent
        plugins = machine.lock.parent
        state = {}
        for path in (machine.registry, machine.lock, plugins / "installed_plugins.json",
                     plugins / "node_modules", plugins / "cache/plugins", machine.download.parent):
            for entry in (path, *path.rglob("*")):
                if entry.is_symlink():
                    value = ("link", os.readlink(entry))
                elif entry.is_file():
                    value = entry.read_bytes()
                    if compare_success:
                        if entry == machine.registry:
                            registry = json.loads(value)
                            for row in registry["marketplaces"]:
                                row.pop("updatedAt")
                            value = json.dumps(registry).encode()
                        value = value.replace(os.fsencode(root), b"<machine>")
                else:
                    value = "directory" if entry.is_dir() else None
                state[str(entry.relative_to(root))] = value
        return state

    def interrupt_cutover(self, machine: SimpleNamespace, boundary: str) -> Path:
        """Kill the CLI at a specific write, upgrade, restore, or retirement boundary."""
        interrupt = """
import errno
import os
from pathlib import Path
import runpy
import signal
import sys
from unittest.mock import patch

script, repo, boundary, marker, registry, plugin, team = sys.argv[1:]
main = runpy.run_path(script)["main"]
sys.argv = [script, "--team-catalog", "--repo", repo]

def die(at):
    Path(marker).write_text(str(at))
    print(f"SIGKILL at {boundary}: {at}", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

replace = os.replace
crossed_mount = False

def replace_on_mount(source, target, *args, **kwargs):
    global crossed_mount
    if boundary.startswith("stage-") and Path(target) == Path(registry):
        if not Path(source).is_relative_to(Path(registry).parent):
            crossed_mount = True
            raise OSError(errno.EXDEV, "registry and backup are on different mounts")
    return replace(source, target, *args, **kwargs)

mkdir = os.mkdir
def interrupt_allocation(path, *args, **kwargs):
    backup = Path(path).name.startswith(".cutover-before-")
    if backup and boundary == "before-allocation":
        die(path)
    mkdir(path, *args, **kwargs)
    if backup and boundary == "after-allocation":
        die(path)
    if crossed_mount and boundary == "stage-allocation" and Path(path).parent == Path(registry).parent:
        die(path)

fdopen = os.fdopen

def interrupt_write(fd, *args, **kwargs):
    path = Path(os.readlink(f"/proc/self/fd/{fd}"))
    handle = fdopen(fd, *args, **kwargs)
    registry_temp = path.name.startswith(f".{Path(registry).name}.") and path.suffix == ".tmp"
    fallback = crossed_mount and path.is_relative_to(Path(registry).parent)
    if registry_temp and (boundary == "registry" or (boundary == "stage-write" and fallback)):
        write = handle.write
        def partial(data):
            write(data[:23])
            handle.flush()
            die(path)
        handle.write = partial
    if boundary == "preparing-write" and path.name.startswith(".state.") and path.suffix == ".tmp":
        die(path)
    return handle

real_command = main.__globals__["run_command"]
def interrupt_native(argv, *args, **kwargs):
    outcome = real_command(argv, *args, **kwargs)
    if boundary == "upgrade" and argv[1:] == ["plugin", "upgrade", plugin, "--scope=user"] and outcome[0] == 0:
        die(Path(repo) / "omp/plugins/omp-plugins.lock.json")
    if boundary == "team-add" and argv[1:] == ["plugin", "marketplace", "add", team] and outcome[0] == 0:
        die(registry)
    return outcome

rename = Path.rename
def interrupt_restore(path, target):
    moved = rename(path, target)
    if boundary == "restore" and target == Path(repo) / "omp/plugins/cache/plugins":
        die(target)
    return moved

retire = main.__globals__["retire"]
def interrupt_retirement(plugins, name, paths):
    if boundary == "committed" and name == "agent-infra" and paths:
        die(paths[0])
    return retire(plugins, name, paths)

write_whole = main.__globals__["write_whole"]
def interrupt_preparing(path, data, **kwargs):
    write_whole(path, data, **kwargs)
    if boundary == "preparing" and path.name == "state" and b'"phase": "preparing"' in data:
        die(path)

main.__globals__["write_whole"] = interrupt_preparing
main.__globals__["retire"] = interrupt_retirement
Path.rename = interrupt_restore
main.__globals__["run_command"] = interrupt_native
with patch.object(os, "fdopen", interrupt_write), patch.object(os, "mkdir", interrupt_allocation), patch.object(os, "replace", replace_on_mount):
    raise SystemExit(main())
"""
        marker = machine.repo.parent / f"reached-{boundary}"
        killed = subprocess.run(
            [sys.executable, "-B", "-c", interrupt, str(SCRIPT), str(machine.repo), boundary,
             str(marker), str(machine.registry), f"engineering@{B}", S],
            env=machine.env, capture_output=True, text=True, timeout=CUTOVER_GUARD, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stdout + killed.stderr)
        self.assertIn(f"SIGKILL at {boundary}:", killed.stdout)
        print(killed.stdout, end="")
        return Path(marker.read_text())

    def cutover_backups(self, machine: SimpleNamespace) -> list[Path]:
        return sorted((machine.lock.parent / "cache").glob(".cutover-before-*"))

    def test_recovery_after_a_box_switch_with_a_missing_private_data_home(self) -> None:
        for boundary in ("registry", "upgrade", "committed"):
            with self.subTest(boundary=boundary):
                machine = self.cutover_machine()
                self.interrupt_cutover(machine, boundary)
                anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
                self.assertTrue(anchor.is_symlink())
                old_data = machine.clone.parent
                old_data.rename(old_data.with_name("private-box-data"))
                self.assertFalse(old_data.exists())

                env = {**machine.env, "XDG_DATA_HOME": str(old_data.with_name("host-data"))}
                recovered = self.mode(machine, "--installer", env=env, timeout=CUTOVER_GUARD)

                print(f"absent private data home, interrupted at {boundary}: installer exited {recovered.code}")
                self.assertEqual(recovered.code, 0, recovered.context())
                self.assertFalse(os.path.lexists(anchor))
                self.assertEqual(self.cutover_backups(machine), [])
                clone = machine.clone if boundary == "committed" else Path(env["XDG_DATA_HOME"]) / machine.clone.name
                row = self.registered_row(machine)
                self.assertEqual((row["sourceType"], row["sourceUri"]), ("local", str(clone)))
                self.assertTrue((clone / "plugins/agent-infra/skills/sample/SKILL.md").is_file())
                self.assert_lock_at_head(machine)

    def test_recovery_ignores_an_occupied_recorded_clone_path(self) -> None:
        seed = r"""
import os
from pathlib import Path
import runpy
import signal
import sys

script, plugins, clone, point = sys.argv[1:]
scope = runpy.run_path(script)["main"].__globals__
cutover = scope["Cutover"]
tree = Path(plugins) / "cache/plugins"
persist = cutover.persist
start = cutover.start
rename = Path.rename

def kill():
    os.kill(os.getpid(), signal.SIGKILL)

def after_start(state, *args):
    start(state, *args)
    if point == "preparing":
        kill()

def after_persist(state):
    persist(state)
    if (point, state.state["phase"]) in {
        ("before-switch", "active"), ("committed", "committed"), ("settled", "settled"),
    }:
        kill()

def after_rename(path, target):
    result = rename(path, target)
    if point == "restoring" and target == tree:
        kill()
    return result

cutover.start = after_start
cutover.persist = after_persist
Path.rename = after_rename
with scope["marketplace_transaction"](Path(plugins)) as transaction:
    state = scope["save_cutover"](transaction, Path(plugins), Path(clone))
    scope["switch_to_clone"](Path(clone), state.download, state.write)
    (tree / "payload").write_bytes(b"new package")
    if point == "after-switch":
        kill()
    transaction.committed = point != "restoring"
raise AssertionError("the cutover did not reach its checkpoint")
"""
        for boundary, phase in (
            ("preparing", "preparing"), ("before-switch", "active"), ("after-switch", "active"),
            ("restoring", "restoring"), ("committed", "committed"), ("settled", "settled"),
        ):
            for occupied in ("file-at-parent", "symlink-at-clone"):
                with self.subTest(boundary=boundary, occupied=occupied):
                    machine = self.machine({}, [("agent-infra", "theorem-labs/agent-infra")], B)
                    machine.clone.mkdir(parents=True)
                    plugins = machine.lock.parent
                    download = plugins / "cache/marketplaces/agent-infra"
                    download.mkdir(parents=True)
                    (download / "marketplace.json").write_bytes(b'{"name":"agent-infra"}')
                    (download / "old-clone").touch()
                    tree = plugins / "cache/plugins"
                    tree.mkdir()
                    (tree / "payload").write_bytes(b"old package")
                    machine.lock.unlink()
                    fake_omp.write_registry(machine.registry, [("agent-infra", "theorem-labs/agent-infra")], plugins)
                    (machine.registry.parent / "plugins").symlink_to(plugins)
                    killed = subprocess.run(
                        [sys.executable, "-B", "-c", seed, str(SCRIPT), str(plugins), str(machine.clone), boundary],
                        env=machine.env, capture_output=True, text=True, timeout=CUTOVER_GUARD, stdin=subprocess.DEVNULL,
                    )
                    self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stdout + killed.stderr)
                    anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
                    self.assertEqual(json.loads((anchor.readlink() / "state").read_bytes())["phase"], phase)
                    old_data = machine.clone.parent
                    old_data.rename(old_data.with_name("earlier-run-data"))
                    if occupied == "file-at-parent":
                        old_data.write_bytes(b"keep the file at the old data path")
                    else:
                        old_data.mkdir()
                        unrelated = old_data.with_name("unrelated")
                        unrelated.mkdir()
                        machine.clone.symlink_to(unrelated)
                    env = {**machine.env, "XDG_DATA_HOME": str(old_data.with_name("current-data"))}

                    recovered = self.mode(machine, "--installer", env=env, timeout=CUTOVER_GUARD)

                    self.assertEqual(recovered.code, 0, recovered.context())
                    self.assertFalse(os.path.lexists(anchor))
                    self.assertEqual(self.cutover_backups(machine), [])
                    committed = boundary in ("committed", "settled")
                    self.assertEqual(self.registered_row(machine)["sourceType"], "local" if committed else "github")
                    self.assertEqual((tree / "payload").read_bytes(), b"new package" if committed else b"old package")
                    if occupied == "file-at-parent":
                        self.assertEqual(old_data.read_bytes(), b"keep the file at the old data path")
                    else:
                        self.assertEqual(machine.clone.readlink(), unrelated)

    def test_kill_during_fallback_stage_leaves_the_registry_whole_and_recovers(self) -> None:
        for restoring in (False, True):
            for boundary in ("stage-allocation", "stage-write"):
                with self.subTest(restoring=restoring, boundary=boundary):
                    machine = self.cutover_machine()
                    if restoring:
                        self.interrupt_cutover(machine, "upgrade")
                    original_registry = machine.registry.read_bytes()
                    killed_at = self.interrupt_cutover(machine, boundary)
                    self.assertEqual(machine.registry.read_bytes(), original_registry)
                    self.assertTrue(killed_at.is_relative_to(machine.registry.parent))
                    if boundary == "stage-allocation":
                        stage = killed_at
                        self.assertEqual(list(stage.iterdir()), [])
                    else:
                        stage = killed_at.parent
                        self.assertEqual(killed_at.stat().st_size, 23)
                    foreign = stage.with_name(f"{stage.name}-foreign")
                    foreign.mkdir()
                    (foreign / "keep").write_bytes(b"unrelated directory")

                    retry = self.mode(machine, "--installer", timeout=CUTOVER_GUARD)

                    self.assertEqual(retry.code, 0, retry.context())
                    self.assertFalse(stage.exists())
                    self.assertEqual((foreign / "keep").read_bytes(), b"unrelated directory")
                    self.assertEqual(self.cutover_backups(machine), [])
                    self.assert_registered_from_clone(machine)

    def test_switch_writes_registry_across_distinct_mounts(self) -> None:
        machine = self.cutover_machine()
        driver = """
import errno
import os
from pathlib import Path
import runpy
import sys

script, registry, repo = sys.argv[1:]
replace = os.replace

def replace_on_same_mount(source, target, *args, **kwargs):
    if target == Path(registry) and not Path(source).is_relative_to(Path(registry).parent):
        print("registry rename crossed a mount", flush=True)
        raise OSError(errno.EXDEV, "registry and backup are on different mounts")
    return replace(source, target, *args, **kwargs)

os.replace = replace_on_same_mount
sys.argv = [script, "--team-catalog", "--installer", "--repo", repo]
raise SystemExit(runpy.run_path(script)["main"]())
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", driver, str(SCRIPT), str(machine.registry), str(machine.repo)],
            env=machine.env, capture_output=True, text=True, timeout=CUTOVER_GUARD, stdin=subprocess.DEVNULL,
        )
        print(f"registry on separate mount: installer exited {result.returncode}")
        self.assertIn("registry rename crossed a mount", result.stdout, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_registered_from_clone(machine)
        self.assertEqual(self.cutover_backups(machine), [])
        self.assertEqual(list(machine.registry.parent.glob(".cutover-before-*")), [])

    def installer_with_output_fault(
        self, machine: SimpleNamespace, sink: str, *, fd: int = 1, pending: bool = False,
        block: str = "", at: str = "", unbuffered: bool = False, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        driver = r"""
import errno
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys

script, repo, registry, sink, fd, pending, block, at, witness = sys.argv[1:]
fd = int(fd)
registry = Path(registry)
anchor = registry.with_name(f".{registry.name}.dotfiles-follow-cutover")
receipt = anchor.with_name(anchor.name + ".settled")
store = Path(repo) / "omp/plugins/cache/plugins"
download = store.parent / "marketplaces/agent-infra"
entry = runpy.run_path(script)["main"]
real_rename = Path.rename
real_unlink = Path.unlink
real_write = os.write
real_run = subprocess.run
real_rmtree = shutil.rmtree
armed = False
sent = False
launched = False

def arm():
    global armed
    if armed:
        return
    armed = True
    if pending == "True":
        (sys.stdout if fd == 1 else sys.stderr).buffer.write(b"pending output\n")
    if sink == "dev-full":
        spare = os.open("/dev/full", os.O_WRONLY)
        expected = errno.ENOSPC
    elif sink in ("no-readers", "full-pipe"):
        reader, spare = os.pipe()
        if sink == "no-readers":
            os.close(reader)
            expected = errno.EPIPE
        else:
            os.set_blocking(spare, False)
            capacity = os.fpathconf(spare, "PC_PIPE_BUF")
            try:
                while True:
                    real_write(spare, b"x" * capacity)
            except BlockingIOError:
                pass
            expected = errno.EAGAIN
    else:
        os.close(fd)
        spare = None
        expected = errno.EBADF
    if spare is not None:
        os.dup2(spare, fd)
        os.close(spare)
    try:
        real_write(fd, b"fault control\n")
    except OSError as error:
        assert error.errno == expected
    else:
        raise AssertionError("output fault was not applied")
    if sink == "full-pipe":
        os.set_blocking(fd, True)
    Path(witness).write_text(str(expected))

def rename(path, target):
    if path == store and target.name.startswith("discard-"):
        if at == "restore":
            arm()
        if block == "restore":
            Path(witness + ".blocked").touch()
            raise OSError(errno.EIO, "fixture blocks cutover rollback")
    if block == "receipt" and path == anchor and target == receipt:
        Path(witness + ".blocked").touch()
        raise OSError(errno.EIO, "fixture blocks creation of the settlement receipt")
    moved = real_rename(path, target)
    if at == "retire" and path.parent == download:
        arm()
    return moved

def unlink(path, *args, **kwargs):
    if block == "receipt-removal" and path == receipt:
        Path(witness + ".blocked").touch()
        raise OSError(errno.EIO, "fixture blocks removal of the settlement receipt")
    return real_unlink(path, *args, **kwargs)

def run(argv, *args, **kwargs):
    global launched
    if "--delete-retired-entry" in argv and Path(argv[-1]).parent.name == ".retired-cutover-state":
        if at == "cleanup":
            Path(witness + ".queued").write_text(argv[-1])
            arm()
            return subprocess.CompletedProcess(argv, 27, "", "")
        launched = not os.path.lexists(anchor) and not os.path.lexists(receipt)
    return real_run(argv, *args, **kwargs)

def before_note():
    if sink == "late-close" and not at and block not in ("term", "int", "backup") and pending != "True":
        arm()

def after_note():
    global sent
    if block in ("term", "int") and launched and not sent:
        sent = True
        arm()
        os.kill(os.getpid(), signal.SIGTERM if block == "term" else signal.SIGINT)

def write(channel, data):
    if channel == fd:
        before_note()
    written = real_write(channel, data)
    if channel == fd:
        after_note()
    return written

stream = sys.stdout if fd == 1 else sys.stderr
text_write = stream.write

def write_text(data):
    before_note()
    written = text_write(data)
    after_note()
    return written

def rmtree(path, *args, **kwargs):
    if block == "backup" and (Path(path) / ".dotfiles-follow-owner").is_file():
        Path(witness + ".backup").write_text(str(path))
        arm()
        raise OSError(errno.EIO, "fixture blocks deletion of the completed download backup")
    return real_rmtree(path, *args, **kwargs)

Path.rename = rename
Path.unlink = unlink
subprocess.run = run
shutil.rmtree = rmtree
stream.write = write_text
os.write = write
if not at and block not in ("term", "int", "backup") and (sink != "late-close" or pending == "True"):
    arm()
sys.argv = [script, "--team-catalog", "--installer", "--repo", repo]
raise SystemExit(entry())
"""
        witness = machine.repo.parent / "output-fault"
        environment = dict(env or machine.env)
        environment.pop("PYTHONUNBUFFERED", None)
        result = subprocess.run(
            [sys.executable, "-B", *(["-u"] if unbuffered else []), "-c", driver,
             str(SCRIPT), str(machine.repo), str(machine.registry), sink, str(fd), str(pending), block, at, str(witness)],
            env=environment, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=CUTOVER_GUARD,
        )
        if result.returncode < 0:
            result.returncode = 128 - result.returncode
        self.assertTrue(witness.is_file(), result.stdout + result.stderr)
        if block in ("receipt", "receipt-removal", "restore"):
            self.assertTrue(witness.with_suffix(".blocked").is_file(), result.stdout + result.stderr)
        return result

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_missing_lock_and_shutdown_preserve_the_installer_status(self) -> None:
        for sink in ("dev-full", "no-readers", "late-close"):
            for setup, fd, pending, expected in (
                ("missing-lock", 1, False, 0),
                ("missing-lock-unbuffered", 1, False, 0),
                ("missing-lock", 2, True, 0),
                ("malformed-lock", 2, True, 1),
                ("bad-marker", 2, True, 3),
                ("bad-marker", 1, True, 3),
            ):
                with self.subTest(sink=sink, setup=setup, fd=fd):
                    machine = self.machine({}, [], B)
                    if setup.startswith("missing-lock"):
                        machine.lock.unlink()
                    elif setup == "malformed-lock":
                        machine.lock.write_bytes(b"{invalid JSON")
                    else:
                        machine.registry.parent.mkdir()
                        machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover").touch()
                    run = self.installer_with_output_fault(
                        machine, sink, fd=fd, pending=pending, unbuffered=setup.endswith("unbuffered"),
                    )
                    self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                    self.assertEqual(self.calls(machine), [])

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_committed_recovery_and_its_notes_are_independent_of_stdout(self) -> None:
        for sink, at, setup, expected in (
            ("dev-full", "retire", "", 0), ("no-readers", "retire", "", 0),
            ("late-close", "retire", "", 0), ("full-pipe", "retire", "", 0),
            ("dev-full", "retire", "receipt", 3), ("no-readers", "retire", "receipt", 3),
            ("late-close", "retire", "receipt", 3),
            ("dev-full", "cleanup", "", 0), ("no-readers", "cleanup", "malformed-lock", 1),
            ("late-close", "cleanup", "receipt-removal", 3),
            ("dev-full", "", "term", 143), ("dev-full", "", "int", 130),
        ):
            with self.subTest(sink=sink, at=at, setup=setup):
                machine = self.cutover_machine()
                self.interrupt_cutover(machine, "committed")
                anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
                receipt = anchor.with_name(anchor.name + ".settled")
                if setup == "malformed-lock":
                    machine.lock.write_bytes(b"{invalid JSON")
                block = "" if setup == "malformed-lock" else setup
                run = self.installer_with_output_fault(machine, sink, at=at, block=block, pending=setup == "term")
                self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                self.assertEqual(os.path.lexists(anchor), setup == "receipt")
                self.assertEqual(os.path.lexists(receipt), setup == "receipt-removal")
                self.assertEqual(sorted(path.name for path in machine.download.iterdir()), ["marketplace.json"])
                if at == "cleanup":
                    queued = Path((machine.repo.parent / "output-fault.queued").read_text())
                    self.assertTrue(queued.is_dir())

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_switch_note_fault_preserves_commit_or_rollback(self) -> None:
        for sink in ("dev-full", "no-readers", "late-close"):
            for outcome, expected in (("commit", 0), ("commit-cleanup", 0), ("rollback", 1), ("rollback-note", 1), ("blocked", 3)):
                with self.subTest(sink=sink, outcome=outcome):
                    machine = self.cutover_machine()
                    original = self.cutover_snapshot(machine)
                    anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
                    env = dict(machine.env)
                    if expected:
                        env["FAKE_OMP_FAIL"] = "agent-infra"
                    block = "restore" if outcome == "blocked" else ""
                    at = {"commit-cleanup": "cleanup", "rollback-note": "restore"}.get(outcome, "")
                    run = self.installer_with_output_fault(machine, sink, at=at, block=block, env=env)
                    self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                    self.assertEqual(anchor.is_symlink(), outcome == "blocked")
                    if expected == 0:
                        self.assert_registered_from_clone(machine)
                        self.assert_lock_at_head(machine)
                        if at == "cleanup":
                            queued = Path((machine.repo.parent / "output-fault.queued").read_text())
                            self.assertTrue(queued.is_dir())
                    elif outcome != "blocked":
                        self.assertEqual(self.cutover_snapshot(machine), original)

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_stdout_fault_preserves_queue_and_completed_backup_outcomes(self) -> None:
        for sink in ("dev-full", "no-readers", "late-close"):
            with self.subTest(sink=sink, outcome="blocked-clone-queue"):
                machine = self.cutover_machine()
                stage = machine.clone.parent / ".agent-infra-catalog.staging"
                stage.mkdir(parents=True)
                (stage / "owner").write_bytes(b"dotfiles-follow\n")
                elsewhere = machine.repo.parent / "unowned"
                elsewhere.mkdir()
                sentinel = elsewhere / "keep"
                sentinel.write_bytes(b"unrelated data")
                queue = stage / "retired"
                queue.symlink_to(elsewhere)

                run = self.installer_with_output_fault(machine, sink)

                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertEqual(queue.readlink(), elsewhere)
                self.assertEqual(sentinel.read_bytes(), b"unrelated data")
                self.assertEqual(self.calls(machine), [LIST])
            with self.subTest(sink=sink, outcome="completed-backup"):
                machine = self.machine(at(B), [(B, S)], B, registry_file=True)
                fake_omp.write_registry(machine.registry, [(B, S)], machine.lock.parent)
                self.with_replacement(machine, retired=False)
                original_lock = machine.lock.read_bytes()

                run = self.installer_with_output_fault(machine, sink, block="backup")

                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                backup = Path((machine.repo.parent / "output-fault.backup").read_text())
                self.assertTrue(backup.is_dir())
                self.assertIn(update(B), self.calls(machine))
                self.assertEqual(machine.lock.read_bytes(), original_lock)
                self.assertEqual(self.cutover_backups(machine), [])

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_installer_exits_three_when_stderr_rejects_the_recovery_diagnostic(self) -> None:
        machine = self.machine({}, [], B)
        blocked = machine.repo.parent / "data-parent"
        blocked.write_text("a file cannot hold the data home")
        env = {**machine.env, "XDG_DATA_HOME": str(blocked / "data")}
        control = self.mode(machine, "--installer", env=env)
        self.assertEqual(control.code, 3, control.context())
        self.assertIn("Not a directory", control.err)

        with Path("/dev/full").open("wb") as stderr:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--team-catalog", "--installer", "--repo", str(machine.repo)],
                env=env, stderr=stderr, stdout=subprocess.PIPE, text=True, timeout=GUARD,
            )

        print(f"before recovery with stderr at /dev/full: installer exited {result.returncode}")
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertEqual(self.calls(machine), [])

    def test_installer_stops_when_data_home_hides_an_interrupted_cutover(self) -> None:
        machine = self.cutover_machine()
        self.interrupt_cutover(machine, "upgrade")
        self.assert_registered_from_clone(machine)
        anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
        backup = anchor.readlink()
        journal = (backup / "state").read_bytes()
        self.assertEqual(json.loads(journal)["phase"], "active")
        interrupted = self.cutover_snapshot(machine)
        calls = self.calls(machine)

        read_only = machine.repo.parent / "read-only"
        read_only.mkdir(mode=0o555)
        if os.access(read_only, os.W_OK):
            self.skipTest("requires a user that cannot create a directory under mode 0555")
        env = {**machine.env, "XDG_DATA_HOME": str(read_only / "data")}
        blocked = self.mode(machine, "--installer", env=env)
        print(f"unwritable data home: installer mode exited {blocked.code}\n{blocked.err}", end="")
        self.assertIn("Permission denied", blocked.err, blocked.context())
        self.assertEqual(anchor.readlink(), backup)
        self.assertEqual((backup / "state").read_bytes(), journal)
        self.assertEqual(self.cutover_snapshot(machine), interrupted)
        self.assertEqual(self.calls(machine), calls)

        recovered = self.mode(machine, "--installer")
        print(f"writable data home: installer mode exited {recovered.code}")
        self.assertEqual(recovered.code, 0, recovered.context())
        self.assertFalse(os.path.lexists(anchor))
        self.assertEqual(self.cutover_backups(machine), [])
        self.assert_registered_from_clone(machine)
        self.assert_lock_at_head(machine)
        self.assertEqual(blocked.code, 3, blocked.context())

    def test_installer_stops_when_recording_a_cutover_reservation_raises(self) -> None:
        machine = self.cutover_machine()
        original = self.cutover_snapshot(machine)

        with (
            unittest.mock.patch.dict(os.environ, machine.env, clear=True),
            unittest.mock.patch.object(FOLLOW.Cutover, "persist", side_effect=TypeError("cannot encode the cutover journal")),
        ):
            code = FOLLOW.run_team_catalog(machine.repo, installer=True)

        preparing = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover.preparing")
        self.assertTrue(preparing.readlink().is_dir())
        self.assertEqual(self.cutover_snapshot(machine), original)
        print(f"interrupted reservation: installer mode exited {code}")
        self.assertEqual(code, 3)

    def test_team_catalog_stops_when_an_active_cutover_marker_cannot_be_read(self) -> None:
        machine = self.cutover_machine()
        self.interrupt_cutover(machine, "upgrade")
        anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
        self.assertTrue(anchor.is_symlink())
        calls = self.calls(machine)

        def deny_marker(check):
            def lookup(path, *args, **kwargs):
                if path in (anchor, str(anchor)):
                    raise PermissionError(f"cannot stat {anchor.name}")
                return check(path, *args, **kwargs)
            return lookup

        with (
            unittest.mock.patch.dict(os.environ, machine.env, clear=True),
            unittest.mock.patch.object(os, "lstat", deny_marker(os.lstat)),
            unittest.mock.patch.object(os, "stat", deny_marker(os.stat)),
        ):
            installer = FOLLOW.run_team_catalog(machine.repo, installer=True)
            sync = FOLLOW.run_team_catalog(machine.repo, installer=False)

        print(f"unreadable cutover marker: installer mode exited {installer}, sync mode exited {sync}")
        self.assertEqual((installer, sync), (3, 1))
        self.assertEqual(self.calls(machine), calls)

    def test_cutover_reclaims_preparing_backup_after_sigkill_before_switch(self) -> None:
        clean = self.cutover_machine()
        healthy = self.mode(clean)
        self.assertEqual(healthy.code, 0, healthy.context())

        for boundary in ("before-allocation", "after-allocation", "preparing-write", "preparing"):
            with self.subTest(boundary=boundary):
                machine = self.cutover_machine()
                original = self.cutover_snapshot(machine)
                before = self.interrupt_cutover(machine, boundary)
                self.assertEqual(self.cutover_snapshot(machine), original)
                backup = before if boundary.endswith("-allocation") else before.parent
                self.assertEqual(self.cutover_backups(machine),
                                 [] if boundary == "before-allocation" else [backup])
                if boundary == "preparing":
                    self.assertEqual(json.loads(before.read_bytes())["phase"], "preparing")
                neighbor = backup.with_name(".cutover-before-e9z97zxr")
                neighbor.mkdir()
                sentinel = neighbor / "state"
                info = neighbor.stat()
                anchor = machine.registry.with_name(".marketplaces.json.dotfiles-follow-cutover")
                old_state = json.dumps({
                    "owner": [1, str(neighbor), [info.st_dev, info.st_ino], str(anchor),
                              sorted(map(str, (machine.lock.parent, machine.registry.parent / "plugins")))],
                    "phase": "preparing", "clone": str(machine.clone), "preimages": {}, "stages": {},
                    "add": None, "download": None, "retire": {},
                }).encode()
                sentinel.write_bytes(old_state)
                launches = self.root / f"launches-{boundary}"

                retry = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_LOG": str(launches)})

                self.assertEqual(retry.code, 0, retry.context())
                self.assertEqual(self.cutover_snapshot(machine, compare_success=True),
                                 self.cutover_snapshot(clean, compare_success=True), retry.context())
                self.assertEqual(sentinel.read_bytes(), old_state)
                self.assertEqual(sum(f"/{backup.name}-" in line for line in launches.read_text().splitlines()),
                                 0 if boundary.endswith("-allocation") else 1, retry.context())
                self.assertEqual(self.cutover_backups(machine), [neighbor],
                                 f"interrupted at {before}, retry exit {retry.code}\n{retry.context()}")

    def test_cutover_refuses_a_replacement_at_the_reserved_backup_name(self) -> None:
        machine = self.cutover_machine()
        original = self.cutover_snapshot(machine)
        state = self.interrupt_cutover(machine, "preparing")
        backup = state.parent
        retained = backup.rename(machine.repo.parent / "owned-preparing-backup")
        backup.mkdir()
        sentinel = backup / "keep"
        sentinel.write_bytes(b"unrelated data at the reserved path\n")
        (backup / "preparing-owner").symlink_to(os.readlink(retained / "preparing-owner"))
        calls = self.calls(machine)

        refused = self.mode(machine)

        self.assertEqual(refused.code, 1, refused.context())
        self.assertIn("cannot prove ownership", refused.err)
        self.assertEqual(self.calls(machine), calls)
        self.assertEqual(self.cutover_snapshot(machine), original)
        self.assertEqual(self.cutover_backups(machine), [backup])
        self.assertEqual(sentinel.read_bytes(), b"unrelated data at the reserved path\n")
        backup.rename(machine.repo.parent / "replacement-preparing-backup")
        retained.rename(backup)
        retry = self.mode(machine)
        self.assertEqual(retry.code, 0, retry.context())
        self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_retries_after_sigkill_during_registry_atomic_write(self) -> None:
        clean = self.cutover_machine()
        self.assertEqual(self.mode(clean).code, 0)
        machine = self.cutover_machine()
        original = machine.registry.read_bytes()
        unrelated = machine.registry.with_name(".marketplaces.json.personal.tmp")
        unrelated.write_bytes(b"keep my temporary file\n")

        stage = self.interrupt_cutover(machine, "registry")
        self.assertEqual(stage.stat().st_size, 23)
        self.assertEqual(machine.registry.read_bytes(), original)
        retry = self.mode(machine)

        self.assertEqual(retry.code, 0, retry.context())
        self.assertEqual(self.cutover_snapshot(machine, compare_success=True),
                         self.cutover_snapshot(clean, compare_success=True), retry.context())
        self.assertEqual(unrelated.read_bytes(), b"keep my temporary file\n")
        self.assertEqual((stage.exists(), self.cutover_backups(machine)), (False, []),
                         f"retry exit {retry.code}, stranded file {stage}\n{retry.context()}")

    def test_cutover_failed_retry_after_sigkill_restores_original_state(self) -> None:
        control = self.cutover_machine()
        baseline = self.cutover_snapshot(control)
        failure = self.mode_with_failed_claude_finalization(control)
        self.assertEqual(failure.code, 1, failure.context())
        self.assertEqual(self.cutover_snapshot(control), baseline, failure.context())

        machine = self.cutover_machine()
        baseline = self.cutover_snapshot(machine)
        self.interrupt_cutover(machine, "upgrade")
        self.assert_registered_from_clone(machine)
        self.assertNotEqual(machine.lock.read_bytes(), baseline[str(machine.lock.relative_to(machine.repo.parent))])
        self.assertEqual(self.installed(machine)[f"engineering@{B}"], "2.0.0")
        failure = self.mode_with_failed_claude_finalization(machine)

        self.assertEqual(failure.code, 1, failure.context())
        after = self.cutover_snapshot(machine)
        self.assertEqual(sorted(path for path in baseline.keys() | after.keys() if baseline.get(path) != after.get(path)),
                         [], f"failed retry exit {failure.code}\n{failure.context()}")
        self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_success_after_sigkill_and_failed_retry_keeps_original_lock(self) -> None:
        clean = self.cutover_machine()
        self.assertEqual(self.mode(clean).code, 0)
        machine = self.cutover_machine()
        original = machine.lock.read_bytes()
        self.interrupt_cutover(machine, "upgrade")
        self.assertNotEqual(machine.lock.read_bytes(), original)
        failed = self.mode_with_failed_claude_finalization(machine)
        self.assertEqual(failed.code, 1, failed.context())

        retry = self.mode(machine)

        self.assertEqual(retry.code, 0, retry.context())
        self.assertEqual((machine.lock.read_bytes() == original, self.cutover_backups(machine)), (True, []),
                         f"retry exit {retry.code}\n{retry.context()}")
        self.assertEqual(self.cutover_snapshot(machine, compare_success=True),
                         self.cutover_snapshot(clean, compare_success=True), retry.context())

    def test_cutover_retries_when_sigkill_interrupts_restoring_the_install_store(self) -> None:
        machine = self.cutover_machine()
        original = self.cutover_snapshot(machine)
        self.interrupt_cutover(machine, "upgrade")
        restored = self.interrupt_cutover(machine, "restore")
        skill = restored / f"engineering@{B}" / "skills/sample/SKILL.md"
        self.assertEqual(skill.read_bytes(), b"old engineering skills\n")

        retry = self.mode(machine, env={**machine.env, "FAKE_OMP_UPDATE_FAIL": "agent-infra"})

        self.assertEqual(retry.code, 1, retry.context())
        self.assertEqual(self.cutover_snapshot(machine), original, retry.context())
        self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_refuses_changed_directory_already_renamed_during_rollback(self) -> None:
        machine = self.cutover_machine()
        self.interrupt_cutover(machine, "upgrade")
        restored = self.interrupt_cutover(machine, "restore")
        skill = restored / f"engineering@{B}" / "skills/sample/SKILL.md"
        self.assertEqual(skill.read_bytes(), b"old engineering skills\n")
        skill.write_bytes(b"changed after the interrupted restore\n")
        interrupted = self.cutover_snapshot(machine)
        calls = self.calls(machine)
        backup, = self.cutover_backups(machine)

        retry = self.mode(machine, env={**machine.env, "FAKE_OMP_UPDATE_FAIL": "agent-infra"})

        self.assertEqual(retry.code, 1, retry.context())
        self.assertIn("preimage missing or replaced", retry.err, retry.context())
        self.assertEqual(self.calls(machine), calls)
        self.assertEqual(self.cutover_snapshot(machine), interrupted)
        self.assertEqual(self.cutover_backups(machine), [backup])
        self.assertEqual(json.loads((backup / "state").read_bytes())["phase"], "restoring")

    def test_cutover_retry_resumes_retirement_after_sigkill_of_a_committed_switch(self) -> None:
        machine = self.cutover_machine()
        original_lock = machine.lock.read_bytes()
        old_download = self.interrupt_cutover(machine, "committed")
        self.assertTrue(old_download.exists(), old_download)
        self.assert_registered_from_clone(machine)
        committed = machine.registry.read_bytes()
        self.unreachable(machine)

        failure = self.mode(machine)

        self.assertEqual(failure.code, 1, failure.context())
        self.assertEqual(machine.registry.read_bytes(), committed, failure.context())
        self.assertEqual(machine.lock.read_bytes(), original_lock)
        self.assertEqual(self.installed(machine)[f"engineering@{B}"], "2.0.0")
        self.assertEqual(sorted(path.name for path in machine.download.iterdir()), ["marketplace.json"])
        self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_refuses_missing_preimage_and_preserves_backup_for_retry(self) -> None:
        machine = self.cutover_machine()
        self.interrupt_cutover(machine, "upgrade")
        interrupted = self.cutover_snapshot(machine)
        calls = self.calls(machine)
        backup, = self.cutover_backups(machine)
        state = json.loads((backup / "state").read_bytes())
        _, slot, _ = state["preimages"][str(machine.lock)]
        preimage = backup / "preimages" / slot
        removed = preimage.rename(machine.repo.parent / "saved-lock-preimage")

        failure = self.mode(machine)

        self.assertEqual(failure.code, 1, failure.context())
        self.assertIn("preimage missing or replaced", failure.err)
        self.assertIn(machine.lock.name, failure.err)
        self.assertEqual(self.calls(machine), calls)
        self.assertEqual(self.cutover_snapshot(machine), interrupted)
        self.assertEqual(self.cutover_backups(machine), [backup])

        removed.rename(preimage)
        retry = self.mode(machine)
        self.assertEqual(retry.code, 0, retry.context())
        self.assert_lock_at_head(machine)
        self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_refuses_corrupted_preimage_bytes_after_sigkill(self) -> None:
        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                machine = self.cutover_machine()
                self.interrupt_cutover(machine, "upgrade")
                store = machine.lock.parent / "cache/plugins"
                sentinel = store / "keep-live"
                sentinel.write_bytes(b"live data written after the kill\n")
                interrupted = self.cutover_snapshot(machine)
                calls = self.calls(machine)
                backup, = self.cutover_backups(machine)
                state = json.loads((backup / "state").read_bytes())
                target = machine.lock if kind == "file" else store
                _, slot, _ = state["preimages"][str(target)]
                saved = backup / "preimages" / slot
                damaged = saved if kind == "file" else saved / f"engineering@{B}/skills/sample/SKILL.md"
                prior = damaged.read_bytes()
                damaged.write_bytes(b"corrupted preimage\n")

                retry = self.mode(machine, env={**machine.env, "FAKE_OMP_UPDATE_FAIL": "agent-infra"})

                live_skill = store / f"engineering@{B}/skills/sample/SKILL.md"
                actual = (retry.code, sentinel.read_bytes() if sentinel.exists() else None,
                          live_skill.read_bytes() if live_skill.exists() else None)
                self.assertEqual(actual, (1, b"live data written after the kill\n",
                                          interrupted.get(str(live_skill.relative_to(machine.repo.parent)))),
                                 retry.context())
                self.assertIn("preimage missing or replaced", retry.err)
                self.assertIn(str(target.name), retry.err)
                self.assertEqual(self.calls(machine), calls)
                self.assertEqual(self.cutover_snapshot(machine), interrupted)
                self.assertEqual(self.cutover_backups(machine), [backup])
                self.assertEqual(damaged.read_bytes(), b"corrupted preimage\n")
                damaged.write_bytes(prior)
                repaired = self.mode(machine)
                self.assertEqual(repaired.code, 0, repaired.context())
                self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_checks_directory_names_types_and_link_targets(self) -> None:
        for changed in ("name", "type", "link-target", "outside-bytes"):
            with self.subTest(changed=changed):
                machine = self.cutover_machine()
                runtime = machine.lock.parent / "node_modules"
                outside = machine.repo.parent / "outside"
                outside.mkdir()
                sentinel = outside / "keep"
                sentinel.write_bytes(b"before\n")
                (runtime / "empty").mkdir()
                (runtime / "external").symlink_to(outside)
                original = self.cutover_snapshot(machine)
                self.interrupt_cutover(machine, "upgrade")
                interrupted = self.cutover_snapshot(machine)
                calls = self.calls(machine)
                backup, = self.cutover_backups(machine)
                state = json.loads((backup / "state").read_bytes())
                _, slot, _ = state["preimages"][str(runtime)]
                saved = backup / "preimages" / slot
                if changed == "name":
                    (saved / "empty").rename(saved / "renamed")
                elif changed == "type":
                    (saved / "empty").rmdir()
                    (saved / "empty").symlink_to(outside)
                elif changed == "link-target":
                    (saved / "external").unlink()
                    (saved / "external").symlink_to(outside / "missing")
                else:
                    sentinel.write_bytes(b"after\n")

                retry = self.mode(machine, env={**machine.env, "FAKE_OMP_UPDATE_FAIL": "agent-infra"})

                self.assertEqual(retry.code, 1, retry.context())
                if changed == "outside-bytes":
                    self.assertEqual(self.cutover_snapshot(machine), original)
                    self.assertEqual(sentinel.read_bytes(), b"after\n")
                    self.assertEqual(self.cutover_backups(machine), [])
                else:
                    self.assertIn("preimage missing or replaced", retry.err, retry.context())
                    self.assertEqual(self.calls(machine), calls)
                    self.assertEqual(self.cutover_snapshot(machine), interrupted)
                    self.assertEqual(sentinel.read_bytes(), b"before\n")
                    self.assertEqual(self.cutover_backups(machine), [backup])

    def test_cutover_refuses_a_legacy_active_directory_without_a_digest(self) -> None:
        machine = self.cutover_machine()
        self.interrupt_cutover(machine, "upgrade")
        interrupted = self.cutover_snapshot(machine)
        calls = self.calls(machine)
        backup, = self.cutover_backups(machine)
        record = backup / "state"
        state = json.loads(record.read_bytes())
        store = machine.lock.parent / "cache/plugins"
        identity = state["preimages"][str(store)][2]
        state["preimages"][str(store)][2] = identity[:3]
        record.write_text(json.dumps(state))
        saved = record.read_bytes()

        retry = self.mode(machine)

        self.assertEqual(retry.code, 1, retry.context())
        self.assertIn("legacy cutover directory preimage has no content digest", retry.err, retry.context())
        self.assertEqual(self.calls(machine), calls)
        self.assertEqual(self.cutover_snapshot(machine), interrupted)
        self.assertEqual(self.cutover_backups(machine), [backup])
        self.assertEqual(record.read_bytes(), saved)

    def test_cutover_refuses_a_different_checkout_on_the_same_registry(self) -> None:
        first = self.cutover_machine()
        second = self.cutover_machine()
        second.env["OMP_CONFIG_ROOT"] = first.env["OMP_CONFIG_ROOT"]
        self.interrupt_cutover(first, "upgrade")
        interrupted = self.cutover_snapshot(first)

        blocked = self.mode(second)

        self.assertEqual(blocked.code, 1, blocked.context())
        self.assertIn("backup outside this checkout's cutover scope", blocked.err)
        self.assertFalse(second.log.exists())
        self.assertEqual(self.cutover_snapshot(first), interrupted)
        retry = self.mode(first)
        self.assertEqual(retry.code, 0, retry.context())
        self.assert_lock_at_head(first)
        self.assertEqual(self.cutover_backups(first), [])

    def test_cutover_restores_the_native_team_download_after_add_and_sigkill(self) -> None:
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                machine = self.cutover_machine()
                state = fake_omp.read_state(machine.state)
                state["catalogs"][S]["name"] = A
                fake_omp.write_state(machine.state, state)
                existing = machine.download.parent / A / "marketplace.json"
                existing.parent.mkdir()
                existing.write_bytes(b'{"name":"unregistered team download"}\n')
                original = self.cutover_snapshot(machine)
                self.interrupt_cutover(machine, "team-add")
                self.assertIn([A, S], self.registrations(machine))
                self.assertNotEqual(existing.read_bytes(), original[str(existing.relative_to(machine.repo.parent))])
                env = {**machine.env, "FAKE_OMP_UPDATE_FAIL": "agent-infra"}
                if occupied:
                    old_data = machine.clone.parent
                    old_data.rename(old_data.with_name("offline-data"))
                    old_data.write_bytes(b"another user's data")
                    env["XDG_DATA_HOME"] = str(old_data.with_name("current-data"))

                failed = self.mode(machine, env=env, timeout=CUTOVER_GUARD)

                self.assertEqual(failed.code, 1, failed.context())
                self.assertEqual(self.cutover_snapshot(machine), original, failed.context())
                self.assertEqual(self.cutover_backups(machine), [])

    def test_cutover_preserves_a_legacy_backup_with_ambiguous_ownership(self) -> None:
        machine = self.cutover_machine()
        original = self.cutover_snapshot(machine)
        old = machine.lock.parent / "cache/.cutover-before-legacy/file-1"
        old.parent.mkdir()
        old.write_bytes(machine.registry.read_bytes())

        refused = self.mode(machine)

        self.assertEqual(refused.code, 1, refused.context())
        self.assertIn("legacy backup has no ownership or transaction state", refused.err)
        self.assertFalse(machine.log.exists())
        self.assertEqual(old.read_bytes(), machine.registry.read_bytes())
        self.assertEqual(self.cutover_snapshot(machine), original)

    def test_installer_stops_when_a_legacy_cutover_cannot_be_checked(self) -> None:
        for fault in ("unreadable cache", "unreadable preimage", "malformed preimage"):
            with self.subTest(fault=fault):
                machine = self.replacement_machine("theorem-labs/agent-infra")
                cache = machine.lock.parent / "cache"
                preimage = cache / ".cutover-before-legacy/file-1"
                preimage.parent.mkdir()
                preimage.write_bytes(machine.registry.read_bytes())
                if fault == "malformed preimage":
                    preimage.write_bytes(b"invalid JSON\n")
                else:
                    blocked = cache if fault == "unreadable cache" else preimage
                    self.addCleanup(blocked.chmod, blocked.stat().st_mode & 0o777)
                    blocked.chmod(0o111 if blocked == cache else 0o000)
                    if os.access(blocked, os.R_OK):
                        self.skipTest(f"{blocked.name} is still readable")

                run = self.mode(machine, "--installer")

                print(f"legacy cutover, {fault}: installer mode exited {run.code}")
                self.assertEqual(run.code, 3, run.context())
                self.assertIn("cannot settle marketplace cutover", run.err, run.context())
                self.assertEqual(self.calls(machine), [])

    def test_late_claude_failure_rolls_back_the_repository_cutover(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        records = machine.lock.parent / "installed_plugins.json"
        data = json.loads(records.read_bytes())
        data["plugins"][f"engineering@{B}"][0]["enabled"] = False
        records.write_text(json.dumps(data) + "\n")

        def snapshot():
            cache = machine.lock.parent / "cache"
            return {
                "registry": machine.registry.read_bytes(), "installed": records.read_bytes(),
                "lock": machine.lock.read_bytes(),
                **{
                    str(path.relative_to(cache)): path.read_bytes() if path.is_file() else None
                    for root in (machine.download, cache / "plugins") if root.exists()
                    for path in [root, *root.rglob("*")]
                },
            }

        before = snapshot()
        run = self.mode_with_failed_claude_finalization(machine)
        after = snapshot()

        self.assertEqual(run.code, 1, run.context())
        calls = self.calls(machine)
        engineering = [*upgrade(f"engineering@{B}"), "--scope=user"]
        dev_infra = [*upgrade(f"dev-infra@{B}"), "--scope=user"]
        self.assertLess(calls.index(engineering), calls.index(dev_infra))
        self.assertEqual(sorted(key for key in before.keys() | after.keys()
                                if key not in before or key not in after or before[key] != after[key]), [], run.context())

    def test_full_follow_restores_the_unrelated_download_after_a_late_cutover_failure(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        state = fake_omp.read_state(machine.state)
        registrations = [(name, source) for name, source in self.registrations(machine)]
        registrations.append(("other", "example/other"))
        fake_omp.write_registry(machine.registry, registrations, machine.lock.parent)
        state["catalogs"]["example/other"] = {"name": "other", "versions": {"other-plugin": "2.0.0"}}
        fake_omp.write_state(machine.state, state)
        installed = {**at(B), "agent-infra@agent-infra": "2.0.0", "other-plugin@other": "1.0.0"}
        fake_omp.write_installed(machine.lock.parent / "installed_plugins.json", installed)
        lock = json.loads(machine.lock.read_bytes())
        lock["plugins"]["other-plugin"] = {"version": "2.0.0"}
        machine.lock.write_text(json.dumps(lock))
        old_catalog = machine.lock.parent / "cache/marketplaces/other/marketplace.json"
        old_catalog.parent.mkdir(parents=True)
        original = b'{"name": "other", "plugins": [{"name": "other-plugin", "version": "1.0.0"}]}\n'
        old_catalog.write_bytes(original)
        before = machine.registry.read_bytes()
        machine.env["FAKE_OMP_FAIL"] = "other-plugin"

        run = self.follow(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertIn("upgrade other-plugin@other", run.err)
        calls = self.calls(machine)
        self.assertLess(calls.index(update("other")), calls.index(upgrade("other-plugin@other")))
        self.assertEqual(machine.registry.read_bytes(), before)
        self.assertEqual(old_catalog.read_bytes(), original, run.context())
        self.assertEqual(sorted(path.name for path in old_catalog.parent.iterdir()), ["marketplace.json"])

    def test_cleanup_keeps_unowned_children_inside_both_retirement_roots(self) -> None:
        machine = self.machine({}, [], B)  # Cutover cleanup runs with no replacement registration.
        launcher = self.fakebin / "systemd-run"
        launcher.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        cache = machine.lock.parent / "cache"
        sentinels = [
            cache / root / "personal-backup/keep"
            for root in (".retired-marketplaces", ".retired-cutover-state")
        ]
        for sentinel in sentinels:
            sentinel.parent.mkdir(parents=True)
            sentinel.write_bytes(b"personal backup\n")

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        for sentinel in sentinels:
            with self.subTest(sentinel=sentinel):
                self.assertTrue(sentinel.is_file(), run.context())
                self.assertEqual(sentinel.read_bytes(), b"personal backup\n")

    def test_cleanup_keeps_a_relocated_entry_and_a_replaced_payload(self) -> None:
        machine = self.machine({}, [], B)
        launcher = self.fakebin / "systemd-run"
        launcher.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        plugins = machine.lock.parent
        for case in ("relocated", "replaced"):
            with self.subTest(case=case):
                source = self.root / case
                source.mkdir()
                payload = FOLLOW.retire(plugins, "agent-infra", [source])
                if case == "relocated":
                    entry = payload.parent.rename(payload.parent.with_name("personal-relocated"))
                    payload = entry / payload.name
                else:
                    payload.rename(self.root / "original-payload")
                    payload.mkdir()
                sentinel = payload / "keep"
                sentinel.write_bytes(b"keep this\n")

                run = self.mode(machine)

                self.assertEqual(run.code, 0, run.context())
                self.assertTrue(sentinel.is_file(), run.context())
                self.assertEqual(sentinel.read_bytes(), b"keep this\n")

    def test_the_deletion_of_a_retired_download_runs_in_a_systemd_user_unit(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        calls = self.root / "systemd-run-calls"
        run = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_LOG": str(calls)})

        self.assertEqual(run.code, 0, run.context())
        recorded = calls.read_text()
        self.assertIn("--user --collect --quiet --wait -- /bin/true", recorded)
        self.assertIn(f"--delete-retired-entry {machine.retired}/", recorded)
        self.assertIn("in a systemd user unit", run.out)
        self.wait_retired_deleted(machine)

    def test_first_clone_retries_if_killed_before_the_staged_checkout_is_published(self) -> None:
        interrupt = """
import os
from pathlib import Path
import runpy
import signal
import sys

follow = runpy.run_path(sys.argv[1])
clone = Path(sys.argv[2])
root = follow["clone_staging_root"](clone)
fetch = follow["fetch_replacement_clone"]
write_whole = follow["write_whole"]

def write_at_checkpoint(path, data):
    if path != root / "owner":
        return write_whole(path, data)
    if sys.argv[3] == "after":
        write_whole(path, data)
    os.kill(os.getpid(), signal.SIGKILL)

def git(*args):
    raise AssertionError("Git started before the simulated interruption")

fetch.__globals__["write_whole"] = write_at_checkpoint
fetch(clone, git, [])
"""
        for when, foreign in (("before", False), ("after", False), ("after", True)):
            with self.subTest(when=when, foreign=foreign):
                machine = self.replacement_machine(None)
                machine.clone.parent.mkdir(parents=True)
                killed = subprocess.run(
                    [sys.executable, "-B", "-c", interrupt, str(SCRIPT), str(machine.clone), when],
                    env=machine.env, capture_output=True, text=True, timeout=GUARD, check=False,
                )
                self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stdout + killed.stderr)
                checkout = machine.clone.parent / ".agent-infra-catalog.staging/checkout"
                self.assertFalse(checkout.exists(), "interrupted claim left the fixed checkout in place")
                if foreign:
                    checkout.mkdir()
                    (checkout / "keep").write_bytes(b"foreign checkout\n")

                retry = self.mode(machine)

                if foreign:
                    self.assertEqual(retry.code, 1, retry.context())
                    self.assertIn("not owned by dotfiles-follow", retry.err)
                    self.assertEqual((checkout / "keep").read_bytes(), b"foreign checkout\n")
                    self.assertFalse(machine.clone.exists())
                else:
                    self.assertEqual(retry.code, 0, retry.context())
                    self.assert_registered_from_clone(machine)
                    self.assert_sparse_clone(machine, self.git(machine.remote, "rev-parse", "main").decode().strip())

    def test_retry_checks_the_identity_of_a_staged_checkout_left_by_a_kill(self) -> None:
        interrupt_git = self.root / "interrupt-git"
        interrupt_git.mkdir()
        git = interrupt_git / "git"
        git.write_text("""#!/usr/bin/env python3
import os
from pathlib import Path
import signal
import sys

if sys.argv[1:3] == ["clone", "--depth"] and "--sparse" in sys.argv:
    checkout = Path(sys.argv[-1])
    assert checkout.is_dir() and not list(checkout.iterdir())
    (checkout / "half.pack").write_bytes(b"half a clone\\n")
    os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(0)
os.execv("/usr/bin/git", sys.argv)
""")
        git.chmod(0o755)
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                machine = self.replacement_machine(None)
                env = {**machine.env, "PATH": f"{interrupt_git}{os.pathsep}{machine.env['PATH']}"}
                killed = self.mode(machine, env=env)
                self.assertEqual(killed.code, -signal.SIGKILL, killed.context())
                staging = machine.clone.parent / ".agent-infra-catalog.staging"
                former = staging / "former-checkout"
                stale = staging / "checkout"
                self.assertEqual((stale / "half.pack").read_bytes(), b"half a clone\n")
                if replaced:
                    _ = stale.rename(former)
                    stale.mkdir()
                    (stale / "keep").write_bytes(b"foreign checkout\n")

                run = self.mode(machine)

                if replaced:
                    self.assertEqual(run.code, 1, run.context())
                    self.assertIn("not owned by dotfiles-follow", run.err)
                    self.assertEqual((stale / "keep").read_bytes(), b"foreign checkout\n")
                    self.assertEqual((former / "half.pack").read_bytes(), b"half a clone\n")
                else:
                    self.assertEqual(run.code, 0, run.context())
                    deadline = time.monotonic() + GUARD
                    while stale.exists() or any((staging / "retired").iterdir()):
                        self.assertLess(time.monotonic(), deadline, f"{stale} is still there")
                        time.sleep(0.2)
                    self.assert_sparse_clone(machine, self.git(machine.remote, "rev-parse", "main").decode().strip())

    def test_cleanup_keeps_a_staged_checkout_with_only_a_legacy_marker(self) -> None:
        machine = self.replacement_machine(None)
        staging = machine.clone.parent / ".agent-infra-catalog.staging"
        sentinel = staging / "checkout/personal-backup/keep"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"keep this\n")
        (staging / "owner").write_text("dotfiles-follow\n")
        launcher = self.fakebin / "systemd-run"
        launcher.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')

        run = self.mode(machine)

        self.assertTrue(sentinel.is_file(), run.context())
        self.assertEqual(sentinel.read_bytes(), b"keep this\n")
        self.assertIn("not owned by dotfiles-follow", run.err)

    def test_a_completed_clone_leaves_no_authorization_for_a_foreign_checkout(self) -> None:
        machine = self.replacement_machine(None)
        launcher = self.fakebin / "systemd-run"
        launcher.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        first = self.mode(machine)
        self.assertEqual(first.code, 0, first.context())
        self.assert_registered_from_clone(machine)
        self.assert_sparse_clone(machine, self.git(machine.remote, "rev-parse", "main").decode().strip())
        staging = machine.clone.parent / ".agent-infra-catalog.staging"
        foreign = staging / "checkout/personal-backup/keep"
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(b"foreign checkout\n")

        run = self.mode(machine)

        self.assertTrue(foreign.is_file(), run.context())
        self.assertEqual(foreign.read_bytes(), b"foreign checkout\n")
        self.assertEqual(run.code, 1, run.context())
        self.assertIn("not owned by dotfiles-follow", run.err)

    def test_both_cache_queues_retry_when_the_staged_checkout_is_unowned(self) -> None:
        launcher = self.fakebin / "systemd-run"
        launcher.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                machine = self.machine({}, [], B)
                staging = machine.clone.parent / ".agent-infra-catalog.staging"
                if symlink:
                    foreign = machine.clone.parent / "foreign"
                    foreign.mkdir(parents=True)
                    staging.symlink_to(foreign, target_is_directory=True)
                sentinel = staging / "checkout/keep"
                sentinel.parent.mkdir(parents=True)
                sentinel.write_bytes(b"foreign checkout\n")
                entries = []
                for name in (".retired-marketplaces", ".retired-cutover-state"):
                    queue = machine.lock.parent / "cache" / name
                    payload = FOLLOW.owned_retirement(queue, "interrupted")
                    first, last = payload / "first", payload / "last"
                    first.write_bytes(b"first\n")
                    last.write_bytes(b"last\n")
                    first.unlink()
                    self.assertTrue((payload.parent / "owner").is_file())
                    entries.append(payload.parent)

                run = self.mode(machine)

                self.assertEqual(run.code, 1, run.context())
                reason = "unexpected symlink" if symlink else "not owned by dotfiles-follow"
                self.assertIn(reason, run.err)
                self.assertEqual(sentinel.read_bytes(), b"foreign checkout\n")
                self.assertEqual([entry for entry in entries if entry.exists()], [], run.context())

    def test_retry_recovers_an_empty_staging_marker_with_no_other_data(self) -> None:
        for other_data in (False, True):
            with self.subTest(other_data=other_data):
                machine = self.replacement_machine(None)
                staging = machine.clone.parent / ".agent-infra-catalog.staging"
                staging.mkdir(parents=True)
                owner = staging / "owner"
                owner.touch()  # SIGKILL after exclusive creation, before the marker write.
                sentinel = staging / "personal-data"
                if other_data:
                    sentinel.write_bytes(b"preserve this\n")

                run = self.mode(machine)

                if other_data:
                    self.assertEqual(run.code, 1, run.context())
                    self.assertEqual(owner.read_bytes(), b"")
                    self.assertEqual(sentinel.read_bytes(), b"preserve this\n")
                    self.assertFalse(machine.clone.exists())
                else:
                    self.assertEqual(run.code, 0, run.context())
                    self.assertEqual(owner.read_bytes(), FOLLOW.clone_staging_identity(staging))
                    self.assert_sparse_clone(machine, self.git(machine.remote, "rev-parse", "main").decode().strip())

    def test_a_second_checkout_sharing_the_clone_cannot_run_while_one_holds_it(self) -> None:
        # The clone is shared state: two checkouts with their own Oh My Pi registries still write one
        # clone when they share XDG_DATA_HOME, so the step locks the directory that holds it.
        first = self.replacement_machine("theorem-labs/agent-infra")
        second = self.replacement_machine(None)
        second.env["XDG_DATA_HOME"] = first.env["XDG_DATA_HOME"]
        marker = self.root / "sleeping-clone"
        state = fake_omp.read_state(first.state)
        state["sleep"] = {"args": update(B), "seconds": GUARD, "marker": str(marker)}
        fake_omp.write_state(first.state, state)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--team-catalog", "--repo", str(first.repo)], env=first.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + GUARD
            while not marker.exists():
                if proc.poll() is not None:
                    self.fail(proc.communicate())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

            blocked = self.mode(second)

            os.kill(json.loads(marker.read_text())["pid"], signal.SIGKILL)
            out, err = proc.communicate(timeout=GUARD)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(blocked.code, 1, blocked.context())
        self.assertIn("cannot lock the Oh My Pi marketplace step", blocked.err)
        self.assertFalse(second.log.exists())
        self.assertEqual(proc.returncode, 1, out + err)

    def test_a_clone_registered_under_another_data_home_is_fetched_and_installed(self) -> None:
        # A run whose XDG_DATA_HOME differs from the one that registered the clone must still read
        # the registered clone, because that is where Oh My Pi reads the catalog.
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        moved = self.root / "another-data/agent-infra-catalog"
        moved.parent.mkdir(parents=True)
        machine.clone.rename(moved)
        registrations = [(B, S), ("agent-infra", str(moved))]
        fake_omp.write_registry(machine.registry, registrations, machine.lock.parent)
        state = fake_omp.read_state(machine.state)
        state["registrations"] = [list(row) for row in registrations]
        fake_omp.write_state(machine.state, state)
        main = fake_omp.publish_agent_infra(machine.remote, "2.1.0", "Skill at 2.1.0\n")
        machine.log.unlink()

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertIn(update("agent-infra"), self.calls(machine))
        self.assertIn(update(B), self.calls(machine))
        self.assertEqual(self.git(moved, "rev-parse", "HEAD").decode().strip(), main)
        self.assertFalse(machine.clone.exists())
        self.assertEqual(self.installed(machine)[producer], "2.1.0")
        self.assertEqual(self.installed_skill(machine), "Skill at 2.1.0\n")

    def test_a_foreign_marketplace_under_the_name_fails_without_stopping_the_team_catalog(self) -> None:
        # agent-infra registered from somewhere else: the step must not touch it, and must still
        # refresh the team catalog and leave every installed plugin alone.
        producer = "agent-infra@agent-infra"
        registrations = [(B, S), ("agent-infra", "elsewhere/agent-infra")]
        machine = self.machine({**at(B), producer: "2.0.0"}, registrations, B, registry_file=True)
        self.with_replacement(machine)
        fake_omp.write_registry(machine.registry, registrations, machine.lock.parent)
        installed = self.installed(machine)

        run = self.mode(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertIn("registered to a different marketplace", run.err)
        self.assertIn(update(B), self.calls(machine))
        self.assertNotIn(update("agent-infra"), self.calls(machine))
        self.assertEqual(self.installed(machine), installed)
        self.assertEqual(self.registrations(machine), [list(row) for row in registrations])

    def test_a_registration_of_the_repository_moves_to_the_sparse_clone(self) -> None:
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine("theorem-labs/agent-infra")
        main = fake_omp.publish_agent_infra(machine.remote, "2.0.0", "Skill at 2.0.0\n")

        run = self.mode(machine)

        self.assert_run(machine, run, [
            LIST, update("agent-infra"), update(B),
            [*upgrade(producer), "--scope=user"], ["plugin", "enable", producer, "--scope=user"],
            [*upgrade(f"engineering@{B}"), "--scope=user"], [*upgrade(f"dev-infra@{B}"), "--scope=user"],
        ], {**at(B), f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0", producer: "2.0.0"},
            [(B, S), ("agent-infra", str(machine.clone))])
        self.assert_registered_from_clone(machine)
        self.assert_sparse_clone(machine, main)
        self.assertEqual(self.installed_skill(machine), "Skill at 2.0.0\n")
        # The old clone left the download directory by renames, and a background worker deletes it.
        self.assertEqual(sorted(path.name for path in machine.download.iterdir()), ["marketplace.json"])
        self.assertIn("in a systemd user unit", run.out)
        self.wait_retired_deleted(machine)

    def test_a_new_main_of_agent_infra_reaches_the_installed_plugin(self) -> None:
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        main = fake_omp.publish_agent_infra(machine.remote, "2.1.0", "Skill at 2.1.0\n")
        machine.log.unlink()

        self.assert_run(machine, self.mode(machine), [
            LIST, update("agent-infra"), update(B), [*upgrade(producer), "--scope=user"],
        ], {**at(B), f"engineering@{B}": "2.0.0", f"dev-infra@{B}": "2.0.0", producer: "2.1.0"},
            [(B, S), ("agent-infra", str(machine.clone))])
        self.assert_sparse_clone(machine, main)
        self.assertEqual(self.installed_skill(machine), "Skill at 2.1.0\n")

    def test_an_unreachable_remote_leaves_the_installed_plugin_and_registration(self) -> None:
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        first = self.git(machine.clone, "rev-parse", "HEAD").decode().strip()
        installed = self.installed(machine)
        fake_omp.publish_agent_infra(machine.remote, "2.1.0", "Skill at 2.1.0\n")
        machine.log.unlink()
        self.unreachable(machine)

        self.assert_run(machine, self.mode(machine), [LIST, update(B)], installed,
                        [(B, S), ("agent-infra", str(machine.clone))],
                        (("git fetch --depth 1 origin +refs/heads/main:refs/remotes/origin/main", "exited"),))
        self.assert_sparse_clone(machine, first)
        self.assertEqual(installed[producer], "2.0.0")
        self.assertEqual(self.installed_skill(machine), "Synthetic skill\n")

    def test_a_failed_fetch_installs_nothing_from_the_clone_even_with_agent_infra_in_the_lock(self) -> None:
        # F5: follow's own run, whose loop upgrades each lock entry below its version. With
        # agent-infra in the working lock at 2.1.0 and the clone holding 2.1.0 from an earlier fetch,
        # a fetch that fails now must not let `marketplace update` and `upgrade` install it.
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        fake_omp.publish_agent_infra(machine.remote, "2.1.0", "Skill at 2.1.0\n")
        for args in (["fetch", "-q", "--depth", "1", "origin", "+refs/heads/main:refs/remotes/origin/main"],
                     ["checkout", "-q", "--detach", "refs/remotes/origin/main"]):
            subprocess.run(["git", "-C", str(machine.clone), *args], env=machine.env, check=True, capture_output=True)
        lock = json.loads(machine.lock.read_text())
        lock["plugins"]["agent-infra"] = {"version": "2.1.0", "enabledFeatures": None, "enabled": True}
        edited = (json.dumps(lock, indent=2) + "\n").encode()
        machine.lock.write_bytes(edited)
        machine.log.unlink()
        self.unreachable(machine)

        run = self.follow(machine)

        self.assertNotIn(["plugin", "marketplace", "update", "agent-infra"], self.calls(machine), run.context())
        self.assertFalse([call for call in self.calls(machine) if producer in call], run.context())
        self.assertEqual(self.installed(machine)[producer], "2.0.0")
        self.assertEqual(self.installed_skill(machine), "Synthetic skill\n")
        self.assertIn("git fetch --depth 1 origin", run.err)
        self.assertEqual(run.code, 1, run.context())
        self.assertEqual(machine.lock.read_bytes(), edited)

    def test_the_clone_follows_main_whatever_the_remote_default_branch(self) -> None:
        # F4: a remote whose HEAD names another branch; the first clone and each refresh take main.
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        main = fake_omp.publish_agent_infra(machine.remote, "2.0.0", "Skill at 2.0.0\n")
        fake_omp.publish_agent_infra(machine.remote, "9.9.9", "Skill of another branch\n", branch="next")

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assert_sparse_clone(machine, main)
        self.assertEqual(self.installed(machine)[producer], "2.0.0")
        self.assertEqual(self.installed_skill(machine), "Skill at 2.0.0\n")

    def test_a_refresh_discards_local_changes_and_untracked_files_in_the_clone(self) -> None:
        # F4: a skill planted in the clone, an ignored file and an edit of a tracked skill must not
        # reach the installed plugin.
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        skills = machine.clone / "plugins/agent-infra/skills"
        (skills / "planted").mkdir()
        (skills / "planted/SKILL.md").write_text("planted\n")
        (machine.clone / ".git/info/exclude").write_text("ignored.md\n")
        (skills / "ignored.md").write_text("ignored\n")
        (skills / "sample/SKILL.md").write_text("edited here\n")
        main = fake_omp.publish_agent_infra(machine.remote, "2.1.0")

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assert_sparse_clone(machine, main)
        self.assertFalse((skills / "planted").exists())
        self.assertFalse((skills / "ignored.md").exists())
        self.assertEqual(self.installed(machine)[producer], "2.1.0")
        self.assertEqual(self.installed_skills(machine), [".claude-plugin/plugin.json", "skills/sample/SKILL.md"])
        self.assertEqual(self.installed_skill(machine), "Synthetic skill\n")

    def test_a_killed_switch_always_leaves_one_registration_and_the_old_download(self) -> None:
        # A kill before or after each marketplace command leaves one registration and the old
        # download, even after the registry becomes local. An offline retry restores the original.
        producer = "agent-infra@agent-infra"
        probe = self.replacement_machine("theorem-labs/agent-infra")
        run = self.mode(probe)
        self.assertEqual(run.code, 0, run.context())
        points = [call for call in self.calls(probe) if call[:2] == ["plugin", "marketplace"]]
        self.assertTrue(points)
        self.wait_retired_deleted(probe)
        for args in points:
            for when, sig in (("before", "KILL"), ("after", "KILL"), ("after", "TERM")):
                with self.subTest(args=args, when=when, signal=sig):
                    machine = self.replacement_machine("theorem-labs/agent-infra")
                    online_env = machine.env.copy()
                    before = {path: (machine.download / path).read_bytes() for path in OLD_CLONE}
                    registry = machine.registry.read_bytes()
                    state = fake_omp.read_state(machine.state)
                    state["kill"] = {"args": args, "when": when, "signal": sig}
                    fake_omp.write_state(machine.state, state)

                    killed = self.mode(machine)

                    for attempt in ("killed", "offline retry"):
                        expected = before.copy()
                        row = self.registered_row(machine)
                        if row["sourceType"] == "local":
                            self.assert_registered_from_clone(machine)
                            if attempt == "killed":
                                # A completed local refresh can rewrite its generated cache file.
                                catalog = "marketplace.json"
                                expected[catalog] = (machine.download / catalog).read_bytes()
                        else:
                            self.assertEqual(row["sourceUri"], "theorem-labs/agent-infra", killed.context())
                        for path, contents in expected.items():
                            kept = machine.download / path
                            self.assertTrue(kept.is_file(), f"{attempt}: {path}\n{killed.context()}")
                            self.assertEqual(kept.read_bytes(), contents)
                        record, = json.loads((machine.lock.parent / "installed_plugins.json").read_text())["plugins"][producer]
                        self.assertTrue(record.get("enabled", True), attempt)
                        if attempt == "killed":
                            state = fake_omp.read_state(machine.state)
                            del state["kill"]
                            fake_omp.write_state(machine.state, state)
                            self.unreachable(machine)
                            killed = self.mode(machine)
                            self.assertEqual(killed.code, 1, killed.context())
                            self.assertEqual(machine.registry.read_bytes(), registry, killed.context())
                    if (args, when, sig) == (update("agent-infra"), "before", "KILL"):
                        retry = self.mode(machine, env=online_env)
                        self.assertEqual(retry.code, 0, retry.context())
                        self.assertEqual(sorted(path.name for path in machine.download.iterdir()), ["marketplace.json"])
                    self.wait_retired_deleted(machine)

    def test_a_second_checkout_cannot_change_the_registry_while_a_run_holds_it(self) -> None:
        # F2: two checkouts' runs share one Oh My Pi registry. While the first is inside its step,
        # the second must stop at the lock, so neither can roll back the other's registration.
        first = self.replacement_machine("theorem-labs/agent-infra")
        second = self.replacement_machine(None)
        second.env["OMP_CONFIG_ROOT"] = first.env["OMP_CONFIG_ROOT"]
        marker = self.root / "sleeping"
        state = fake_omp.read_state(first.state)
        state["sleep"] = {"args": update(B), "seconds": GUARD, "marker": str(marker)}
        fake_omp.write_state(first.state, state)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--team-catalog", "--repo", str(first.repo)], env=first.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + GUARD
            while not marker.exists():
                if proc.poll() is not None:
                    self.fail(proc.communicate())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

            blocked = self.mode(second)

            # End the first run's sleeping `marketplace update`: that fetch fails, and the run with it.
            os.kill(json.loads(marker.read_text())["pid"], signal.SIGKILL)
            out, err = proc.communicate(timeout=GUARD)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(blocked.code, 1, blocked.context())
        self.assertIn("cannot lock the Oh My Pi marketplace step", blocked.err)
        self.assertFalse(second.log.exists())
        self.assertEqual(proc.returncode, 1, out + err)
        self.assertEqual(self.registered_row(first)["sourceUri"], "theorem-labs/agent-infra")
        self.assertTrue(all((first.download / path).is_file() for path in OLD_CLONE))
        self.wait_retired_deleted(first)

    def test_a_full_disk_in_the_rollback_leaves_the_registry_whole(self) -> None:
        # The clone add has written its registration when the retained pin fails. A full disk
        # must leave that registry readable while the rollback tries to put the old bytes back.
        machine = self.replacement_machine(None)
        records = machine.lock.parent / "installed_plugins.json"
        installed = json.loads(records.read_bytes())
        installed["plugins"][f"verification@{B}"][0]["version"] = "0.0.5"
        records.write_text(json.dumps(installed))
        machine.env["FAKE_OMP_FAIL"] = "verification"
        registry = machine.registry.resolve()
        real_open = io.open

        class FullDisk(io.RawIOBase):
            """A file of the registry's directory whose writes stop half way with ENOSPC."""

            def __init__(self, handle) -> None:
                super().__init__()
                self.handle = handle

            def writable(self) -> bool:
                return True

            def write(self, data) -> int:
                self.handle.write(bytes(data)[: len(data) // 2])
                self.handle.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

            def fileno(self) -> int:
                return self.handle.fileno()

            def close(self) -> None:
                self.handle.close()
                super().close()

        def opened(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            where = os.readlink(f"/proc/self/fd/{file}") if isinstance(file, int) else os.path.realpath(file)
            if "w" in mode and "b" in mode and Path(where).parent == registry.parent:
                return FullDisk(handle)
            return handle

        with unittest.mock.patch("io.open", opened):
            run = self.follow(machine)

        self.assertEqual(run.code, 1, run.context())
        self.assertIn(f"plugin upgrade verification@{B}", run.err)
        self.assertIn("No space left on device", run.err)
        data = json.loads(machine.registry.read_text())
        self.assertEqual(data["version"], 1, machine.registry.read_text())

    def test_the_deletion_of_the_old_clone_runs_outside_the_run(self) -> None:
        # Stop the actual worker after it removes one file. Retry must remove the rest through
        # the user-unit launcher after the first run has already returned.
        machine = self.replacement_machine("theorem-labs/agent-infra")
        (machine.download / "marketplace-part").write_bytes(b"owned payload\n")
        retired_bytes = {
            name: (machine.download / name).read_bytes()
            for name in (*OLD_CLONE, "marketplace-part") if name != "marketplace.json"
        }
        sentinel = machine.retired / "personal-backup/keep"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"personal backup\n")
        staging = FOLLOW.retirement_staging(machine.retired)
        marker = self.root / "worker-pid"
        calls = self.root / "worker-launches"
        worker = self.root / "pause-retirement-worker.py"
        worker.write_text(f"""\
import os
import runpy
import sys
import time
from pathlib import Path

staging = Path({str(staging)!r})
marker = Path({str(marker)!r})
unlink = os.unlink
original_names = {dict(((machine.download / name).stat().st_ino, name) for name in retired_bytes)!r}

def pause_after_unlink(name, *, dir_fd=None):
    inode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino if dir_fd is not None else None
    unlink(name, dir_fd=dir_fd)
    if dir_fd is None:
        return
    removed = Path(os.readlink(f"/proc/self/fd/{{dir_fd}}")) / name
    if not removed.is_relative_to(staging):
        return
    parts = removed.relative_to(staging).parts
    if len(parts) < 3 or parts[1] != "data":
        return
    claim, tree = parts[:2]
    assert not removed.exists(), removed
    original = staging / claim / tree / original_names[inode]
    marker.with_suffix(".tmp").write_text(f"{{os.getpid()}}\\n{{staging / claim / tree}}\\n{{original}}")
    marker.with_suffix(".tmp").replace(marker)
    time.sleep({GUARD * 2})
    raise TimeoutError("fixture did not kill the paused retirement worker")

os.unlink = pause_after_unlink
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
""")
        launcher = self.fakebin / "systemd-run"
        launcher.write_text(FAKE_SYSTEMD_RUN.replace(
            'if [ "${wait:-}" = 1 ]; then exec "$@"; fi',
            """if [ "${wait:-}" = 1 ]; then exec "$@"; fi
if [ -n "$PAUSE_RETIREMENT_WORKER" ] && [ "${3:-}" = --delete-retired-entry ]; then
    python=$1
    script=$2
    shift 2
    set -- "$python" -B "$PAUSE_RETIREMENT_WORKER" "$script" "$@"
fi""",
        ))
        env = {**machine.env, "PAUSE_RETIREMENT_WORKER": str(worker), "FAKE_SYSTEMD_RUN_LOG": str(calls)}

        run = self.mode(machine, env=env)

        self.assertEqual(run.code, 0, run.context())
        deadline = time.monotonic() + GUARD
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline, run.context())
            time.sleep(0.05)
        pid_text, path, removed = marker.read_text().splitlines()
        left = Path(path)
        entry = left.parent
        removed = Path(removed)
        survivors = {left / name: data for name, data in retired_bytes.items() if left / name != removed}
        self.assertEqual(entry.parent, staging)
        pidfd = os.pidfd_open(int(pid_text))
        try:
            self.assertFalse(select.select([pidfd], [], [], 0)[0], "worker exited before the follower returned")
            self.assertEqual(sorted(path.name for path in machine.download.iterdir()), ["marketplace.json"])
            self.assertIn(str(removed.relative_to(left)), retired_bytes)
            self.assertFalse(removed.exists())
            self.assertTrue(survivors)
            self.assertEqual({path: path.read_bytes() for path in survivors}, survivors)
            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            self.assertTrue(select.select([pidfd], [], [], 2)[0], "the partially deleting worker did not die")
        finally:
            if not select.select([pidfd], [], [], 0)[0]:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            os.close(pidfd)
        unavailable = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_FAIL": "1"})
        self.assertIn("deletion of", unavailable.out)
        self.assertIn("is pending", unavailable.out)
        self.assertEqual({path: path.read_bytes() for path in survivors}, survivors)
        self.assertTrue((entry / "owner").is_file())
        self.assertEqual(sentinel.read_bytes(), b"personal backup\n")
        retry = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_LOG": str(calls)})
        self.assertEqual(retry.code, 0, retry.context())
        deadline = time.monotonic() + GUARD
        while entry.exists():
            self.assertLess(time.monotonic(), deadline, retry.context())
            time.sleep(0.05)
        public_entry = machine.retired / entry.name
        self.assertEqual(calls.read_text().count(f"--delete-retired-entry {public_entry}\n"), 2)
        self.assertEqual(list(machine.retired.iterdir()), [sentinel.parent])
        self.assertEqual(sentinel.read_bytes(), b"personal backup\n")

    def test_a_retry_launches_each_retired_download_once(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        self.assertEqual(self.mode(machine).code, 0)
        self.wait_retired_deleted(machine)
        pending = FOLLOW.owned_retirement(machine.retired, "retry")
        (pending / "remaining").write_text("partially deleted download\n")
        (machine.download / "leftover").write_text("not yet retired\n")
        calls = self.root / "cleanup-calls"
        # Accept the units and leave their workers queued throughout this run.
        launcher = self.fakebin / "systemd-run"
        launcher.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_SYSTEMD_RUN_LOG"
""")

        run = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_LOG": str(calls)})

        self.assertEqual(run.code, 0, run.context())
        self.assertTrue((pending / "remaining").is_file())
        self.assertFalse((machine.download / "leftover").exists())
        [newly_retired] = machine.retired.glob("*/data/leftover")
        entries = [Path(line.rsplit(" --delete-retired-entry ", 1)[-1]) for line in calls.read_text().splitlines()]
        self.assertCountEqual(
            [entry for entry in entries if entry.parent == machine.retired],
            [pending.parent, newly_retired.parent.parent],
        )

    def test_a_run_retires_the_download_a_stopped_run_left_in_its_backup(self) -> None:
        # A stopped run left a download inside a backup stamped for that exact path.
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        backup = machine.lock.parent / "cache/.team-before-stopped"
        stale = backup / "marketplaces/agent-infra"
        (stale / "envoy").mkdir(parents=True)
        (stale / "envoy/connect-session.sh").write_text("old clone\n")
        (backup / ".dotfiles-follow-owner").write_bytes(os.fsencode(backup.resolve()) + b"\n")

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertFalse(stale.exists())
        self.wait_retired_deleted(machine)

    def test_an_owned_backup_restores_the_download_of_a_repository_registration(self) -> None:
        machine = self.replacement_machine("theorem-labs/agent-infra")
        backup = machine.lock.parent / "cache/.team-before-stopped"
        copies = backup / "marketplaces"
        copies.mkdir(parents=True)
        stale = machine.download.rename(copies / "agent-infra")
        (backup / ".dotfiles-follow-owner").write_bytes(os.fsencode(backup.resolve()) + b"\n")
        before = {name: (stale / name).read_bytes() for name in OLD_CLONE}

        run = self.mode(machine, env={**machine.env, "FAKE_SYSTEMD_RUN_FAIL": "1"})

        self.assertEqual(run.code, 1, run.context())  # The launcher check refuses the new switch.
        self.assertFalse(stale.exists())
        self.assertEqual({name: (machine.download / name).read_bytes() for name in OLD_CLONE}, before)
        self.assertEqual(self.registered_row(machine)["sourceUri"], "theorem-labs/agent-infra")

    def test_a_local_catalog_keeps_nearby_backups_without_proven_ownership(self) -> None:
        machine = self.replacement_machine(None)
        self.assertEqual(self.mode(machine).code, 0)
        self.assert_registered_from_clone(machine)
        cache = machine.lock.parent / "cache"
        personal = cache / ".team-before-personal-backup"
        copied = cache / ".team-before-copied"
        linked = cache / ".team-before-link"
        foreign = self.root / "foreign-marketplaces"
        sentinels = [personal / "marketplaces/agent-infra/keep",
                     copied / "marketplaces/agent-infra/keep", foreign / "agent-infra/keep"]
        for sentinel in sentinels:
            sentinel.parent.mkdir(parents=True)
            sentinel.write_bytes(b"personal backup content")
        (copied / ".dotfiles-follow-owner").write_bytes(os.fsencode(cache / ".team-before-other") + b"\n")
        linked.mkdir()
        (linked / ".dotfiles-follow-owner").write_bytes(os.fsencode(linked.resolve()) + b"\n")
        (linked / "marketplaces").symlink_to(foreign, target_is_directory=True)

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.wait_retired_deleted(machine)
        for sentinel in sentinels:
            with self.subTest(sentinel=sentinel):
                self.assertTrue(sentinel.is_file(), run.context())
                self.assertEqual(sentinel.read_bytes(), b"personal backup content")

    def test_agent_infra_without_a_catalog_version_installs_and_updates_by_its_files(self) -> None:
        # N-1: agent-infra#21861 removes the version from agent-infra's catalog. The step must still
        # install agent-infra, update it when its files change, and leave it alone when they do not.
        producer = "agent-infra@agent-infra"
        machine = self.replacement_machine(None)
        fake_omp.publish_agent_infra(machine.remote, None, "Skill without a version\n")

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertEqual(self.installed_skill(machine), "Skill without a version\n")
        self.assertEqual(self.installed(machine)[f"engineering@{B}"], "2.0.0")
        fake_omp.publish_agent_infra(machine.remote, None, "Changed skill, still no version\n")
        machine.log.unlink()

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertIn([*upgrade(producer), "--scope=user"], self.calls(machine), run.context())
        self.assertEqual(self.installed_skill(machine), "Changed skill, still no version\n")
        machine.log.unlink()

        run = self.mode(machine)

        self.assertEqual(run.code, 0, run.context())
        self.assertFalse([call for call in self.calls(machine) if producer in call], run.context())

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
                self.assertEqual(run.code, 3 if kind == "I" else 1, run.context())
                self.assertIn("cannot lock", run.err.lower())
            self.assertEqual(self.calls(machine), [])
        finally:
            os.close(fd)
        self.assert_run(machine, self.mode(machine), [LIST, update(B)], at(B), [(B, S)])

    def test_st01_a_change_of_name_moves_verification_and_tasks(self) -> None:
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine(retained_at(A), [(A, S)], B)
                calls = fake_omp.move_calls(A, B)
                if kind == "I":
                    self.assert_installer_with_replacement(machine, calls[:4], calls[4:], retained_at(B), [(B, S)])
                else:
                    self.assert_run(machine, self.run_as(kind, machine), calls, retained_at(B), [(B, S)])

    def test_st01b_the_pins_exit_1_for_an_install_the_lock_refuses_moves_the_same(self) -> None:
        machine = self.machine(retained_at(A), [(A, S)], B, lock_refusal_exit=1)
        self.assert_run(machine, self.mode(machine), fake_omp.move_calls(A, B), retained_at(B), [(B, S)])

    def test_st02_no_change_of_name_fetches_once_and_changes_nothing(self) -> None:
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine(retained_at(A), [(A, S)], A)
                if kind == "I":
                    self.assert_installer_with_replacement(machine, [LIST, update(A)], [], retained_at(A), [(A, S)])
                else:
                    self.assert_run(machine, self.run_as(kind, machine), [LIST, update(A)], retained_at(A), [(A, S)])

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
        machine = self.machine(retained_at(A), [(A, S)], B, fail={"install": [f"tasks@{B}"]})
        self.assert_run(
            machine, self.mode(machine), fake_omp.move_calls(A, B)[:-1], at(B, plugins=("verification",)),
            [(A, S), (B, S)], ((f"tasks@{B}", f"plugin install tasks@{B}"),),
        )

    def test_st05_the_next_run_ends_the_move_through_the_new_registration(self) -> None:
        machine = self.machine(at(B, plugins=("verification",)), [(A, S), (B, S)], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, update(A), update(B), install(f"tasks@{B}"), remove(A)], retained_at(B), [(B, S)],
        )

    def test_st06_an_unmanaged_home_does_not_fetch_the_catalog(self) -> None:
        machine = self.machine({}, [], B)
        run = self.mode(machine)
        self.assert_run(machine, run, [LIST], {}, [])
        self.assertIn(S, run.out)
        self.assertIn("nothing fetched", run.out)

    def test_st06i_the_installer_bootstraps_the_team_plugins(self) -> None:
        machine = self.machine({}, [], B)
        self.assert_installer_with_replacement(
            machine, [LIST, ADD, LIST], [*map(install, fake_omp.ids(B))], retained_at(B), [(B, S)],
        )

    def test_st07_a_plugin_under_an_unregistered_name_is_moved(self) -> None:
        machine = self.machine({f"verification@{A}": "0.2.0"}, [], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, ADD, LIST, uninstall(f"verification@{A}"), *map(install, fake_omp.ids(B))],
            retained_at(B), [(B, S)],
        )

    def other_repository_machine(self, catalog: str) -> SimpleNamespace:
        """Tasks was installed from another repository before the team catalog was registered."""
        installed = {f"verification@{A}": "0.2.0", f"tasks@{O}": "0.2.0"}
        return self.machine(installed, [(A, S), (O, fake_omp.OTHER_SOURCE)], catalog)

    def test_st08_a_plugin_of_another_repository_is_not_moved(self) -> None:
        machine = self.other_repository_machine(A)
        before = self.installed(machine)
        self.assert_run(machine, self.mode(machine), [LIST, update(A)], before, [(A, S), (O, fake_omp.OTHER_SOURCE)])

    def test_st08i_the_installer_reports_the_install_a_plugin_of_another_repository_blocks(self) -> None:
        machine = self.other_repository_machine(A)
        before = self.installed(machine)
        self.assert_installer_with_replacement(
            machine, [LIST, update(A)], [install(f"tasks@{A}")], before,
            [(A, S), (O, fake_omp.OTHER_SOURCE)], ((f"tasks@{A}", f"plugin install tasks@{A}"),),
        )

    def test_st08b_a_move_keeps_a_plugin_of_another_repository_and_the_old_registration(self) -> None:
        machine = self.other_repository_machine(B)
        expected = {f"verification@{B}": "0.2.0", f"tasks@{O}": "0.2.0"}
        self.assert_run(
            machine, self.mode(machine),
            [LIST, update(A), ADD, LIST, uninstall(f"verification@{A}"), *map(install, fake_omp.ids(B))],
            expected, [(A, S), (O, fake_omp.OTHER_SOURCE), (B, S)],
            ((f"tasks@{B}", f"plugin install tasks@{B}"),),
        )

    def test_st09_updates_go_in_list_order_until_one_succeeds(self) -> None:
        machine = self.machine({f"verification@{A}": "0.2.0", f"tasks@{B}": "0.2.0"}, [(A, S), (B, S)], B)
        self.assert_run(
            machine, self.mode(machine),
            [LIST, update(A), update(B), uninstall(f"verification@{A}"), install(f"verification@{B}"), remove(A)],
            retained_at(B), [(B, S)],
        )

    def test_st10_a_plugin_whose_old_registration_is_gone_is_moved(self) -> None:
        installed = {f"verification@{A}": "0.2.0", f"tasks@{B}": "0.2.0"}
        machine = self.machine(installed, [(B, S)], B)
        self.assert_run(
            machine, self.mode(machine), [LIST, update(B), uninstall(f"verification@{A}"), install(f"verification@{B}")],
            retained_at(B), [(B, S)],
        )

    def test_st11_a_failed_uninstall_installs_that_plugin_nowhere_and_the_others_go_on(self) -> None:
        machine = self.machine(retained_at(A), [(A, S)], B, fail={"uninstall": [f"tasks@{A}"]})
        self.assert_run(
            machine, self.mode(machine),
            [
                LIST, update(A), ADD, LIST, *map(uninstall, fake_omp.ids(A)),
                install(f"verification@{B}"),
            ],
            {f"tasks@{A}": "0.2.0", f"verification@{B}": "0.2.0"},
            [(A, S), (B, S)], ((f"tasks@{A}", f"plugin uninstall tasks@{A}"),),
        )

    def test_st12_an_install_that_exits_0_and_installs_nothing_is_a_failure(self) -> None:
        machine = self.machine(retained_at(A), [(A, S)], B, fail={"install_noop": [f"tasks@{B}"]})
        self.assert_run(
            machine, self.mode(machine), fake_omp.move_calls(A, B)[:-1], at(B, plugins=("verification",)),
            [(A, S), (B, S)], ((f"tasks@{B}", f"plugin install tasks@{B}", "exited 0"),),
        )

    def test_st13_a_moved_plugin_below_the_lock_is_a_failure(self) -> None:
        below = (f"verification@{B} is 0.0.9, below 0.1.0",)
        move = fake_omp.move_calls(A, B)
        for kind in ("F", "I"):
            with self.subTest(run=kind):
                machine = self.machine(retained_at(A), [(A, S)], B, versions={"verification": "0.0.9"})
                expected = {**retained_at(B), f"verification@{B}": "0.0.9"}
                if kind == "I":
                    self.assert_installer_with_replacement(
                        machine, move[:4], [*move[4:], upgrade(f"verification@{B}")], expected, [(B, S)], (below,),
                    )
                else:
                    self.assert_run(machine, self.mode(machine), move, expected, [(B, S)], (below,))

    def test_st14_a_plugin_below_the_lock_is_upgraded_by_the_installer_and_follow_only(self) -> None:
        before = {**retained_at(A), f"verification@{A}": "0.0.5"}
        for kind in ("F", "I", "follow"):
            with self.subTest(run=kind):
                machine = self.machine(before, [(A, S)], A)
                fetch = [LIST, update(A)]
                upgrade_calls = [upgrade(f"verification@{A}")]
                if kind == "F":
                    self.assert_run(machine, self.mode(machine), fetch, before, [(A, S)])
                elif kind == "I":
                    self.assert_installer_with_replacement(machine, fetch, upgrade_calls, retained_at(A), [(A, S)])
                else:
                    self.assert_run(machine, self.follow(machine), fetch + upgrade_calls, retained_at(A), [(A, S)])

    def test_st15_a_second_run_after_the_move_changes_nothing(self) -> None:
        for kind in ("F", "I"):
            with self.subTest(run=kind):
                machine = self.machine(retained_at(B), [(B, S)], B)
                expected = retained_at(B)
                registrations = [(B, S)]
                calls = [LIST, update(B)]
                if kind == "I":
                    self.assert_installer_with_replacement(machine, calls, [], expected, registrations)
                    machine.log.unlink()
                    expected = {**expected, "agent-infra@agent-infra": "2.0.0"}
                    registrations = [*registrations, ("agent-infra", str(machine.clone))]
                    calls = [LIST, update("agent-infra"), update(B)]
                self.assert_run(machine, self.run_as(kind, machine), calls, expected, registrations)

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
            retained_at(A), [(A, S)], B, sleep={"args": install(f"tasks@{B}"), "seconds": 3 * GUARD, "marker": str(marker)},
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
        self.assertEqual(self.calls(machine), fake_omp.move_calls(A, B)[:-1])
        self.assert_lock_at_head(machine)

    def test_st18_a_registration_spelled_as_a_url_is_the_team_catalog(self) -> None:
        machine = self.machine(retained_at(A), [(A, "https://github.com/theorem-labs/verification-skills.git")], B)
        self.assert_run(machine, self.mode(machine), fake_omp.move_calls(A, B), retained_at(B), [(B, S)])

    def test_st19_a_legion_machine_profile_stops_the_syncs_call_only(self) -> None:
        profile = self.config / "omp" / "profile"
        profile.parent.mkdir(parents=True)
        profile.write_text("legion\n")
        with self.subTest(run="F"):
            machine = self.machine(at(A), [(A, S)], A)
            self.assert_run(machine, self.mode(machine), [], at(A), [(A, S)], (("legion",),))
        with self.subTest(run="I"):
            machine = self.machine(retained_at(A), [(A, S)], A)
            self.assert_installer_with_replacement(machine, [LIST, update(A)], [], retained_at(A), [(A, S)])

    def test_st20_the_syncs_call_clears_the_profile_and_the_installers_keeps_it(self) -> None:
        agent = str(self.root / "pbc-agent")
        profile = {"OMP_PROFILE": "pbc", "PI_PROFILE": "pbc", "PI_CODING_AGENT_DIR": agent}
        for kind, flags in (("F", ()), ("I", ("--installer",))):
            with self.subTest(run=kind):
                machine = self.machine(retained_at(A), [(A, S)], A)
                env = {**machine.env, **profile}
                if kind == "I":
                    self.assert_installer_with_replacement(machine, [LIST, update(A)], [], retained_at(A), [(A, S)], env=env)
                else:
                    self.assert_run(machine, self.mode(machine, *flags, env=env), [LIST, update(A)], retained_at(A), [(A, S)])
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
        machine = self.machine(
            retained_at(A), [(A, S)], B,
            sleep={"args": install(f"verification@{B}"), "seconds": 3 * GUARD, "marker": str(marker)},
        )
        started = time.monotonic()
        with unittest.mock.patch.object(FOLLOW, "MARKETPLACE_TIMEOUT", 30.0):
            run = self.follow(machine)
        # Without the budget, the install that sleeps would run to its own limit.
        self.assertLess(time.monotonic() - started, FOLLOW.MARKETPLACE_COMMAND_TIMEOUT)
        self.assertEqual(self.calls(machine), fake_omp.move_calls(A, B)[:-2], run.context())
        self.assertTrue([block for block in run.failures if "budget" in block], run.context())
        self.assertEqual(run.code, 1)
        self.assertEqual(self.installed(machine), {})
        self.assert_lock_at_head(machine)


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
        # theorem-labs/agent-infra's main, from which the step clones the replacement's local catalog.
        remote = self.home.parent / "agent-infra"
        fake_omp.publish_agent_infra(remote, "1.0.0")
        os.environ.update(fake_omp.agent_infra_env(remote, self.home.parent / "data", os.environ))
        self.replacement_clone = (self.home.parent / "data/agent-infra-catalog").resolve()

    def test_full_follow_refusal_keeps_working_lock_and_catalog_cache(self) -> None:
        self.team_machine(at(B), [(B, S)], B)
        self.fail_claude_finalization()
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

        self.assertIn([*install("agent-infra@agent-infra"), "--scope=user"], self.calls())
        self.assertIn("`scripts/claude-plugins-update` exited 13", "\n".join(messages))
        self.assertEqual(lock.read_bytes(), edited)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(registry.read_bytes(), saved_registry)
        self.assertEqual({path.relative_to(cache): path.read_bytes() for path in cache.rglob("*") if path.is_file()}, before_cache)
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def test_full_follow_refusal_restores_the_prior_producer_registration(self) -> None:
        self.team_machine(at(B), [(B, S), ("agent-infra", "theorem-labs/agent-infra")], B)
        _, url = self.published_catalog()
        registry, legacy_cache = self.omp_catalog(url)
        producer_cache = legacy_cache.parent / "agent-infra"
        (producer_cache / "envoy").mkdir(parents=True)
        (producer_cache / "marketplace.json").write_bytes(b'{"name":"agent-infra","plugins":[]}\n')
        (producer_cache / "envoy/connect-session.sh").write_text("old clone\n")
        saved_registry = registry.read_bytes()
        saved_download = (producer_cache / "marketplace.json").read_bytes()
        self.fail_claude_finalization()
        self.publish_manifest_only(fail_install=True)

        output = "\n".join(self.run_follow())

        self.assertIn([*install("agent-infra@agent-infra"), "--scope=user"], self.calls())
        self.assertIn("`scripts/claude-plugins-update` exited 13", output)
        self.assertNotIn(remove("agent-infra"), self.calls())
        self.assertEqual(registry.read_bytes(), saved_registry)
        self.assertEqual((producer_cache / "marketplace.json").read_bytes(), saved_download)
        self.assertEqual((producer_cache / "envoy/connect-session.sh").read_text(), "old clone\n")

    def test_full_follow_unrelated_pin_failure_restores_downloads_after_producer_enable(self) -> None:
        producer = "agent-infra@agent-infra"
        self.team_machine(at(B), [(B, S), ("agent-infra", "theorem-labs/agent-infra")], B)
        records = json.loads(self.installed_path.read_bytes())
        records["plugins"]["core-ops@core-ops"][0]["version"] = "1.0.0"
        self.installed_path.write_text(json.dumps(records))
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
        saved_records = self.installed_path.read_bytes()
        saved_producer_catalog = (producer_cache / "marketplace.json").read_bytes()

        def download(cache: Path) -> dict[Path, bytes]:
            return {path.relative_to(cache): path.read_bytes() for path in cache.rglob("*") if path.is_file()}

        saved_team = download(team_cache)
        self.assertIn(Path(".git/HEAD"), saved_team)
        self.sh("git", "commit", "-qm", "manifest-only catalog", "--allow-empty", cwd=remote)
        self.publish_manifest_only()
        os.environ["FAKE_OMP_FAIL"] = "core-ops"

        launches = []
        removed = []
        launch = FOLLOW.start_deletion
        remove_tree = FOLLOW.shutil.rmtree
        native = FOLLOW.run_command
        plugin_workdirs = []

        def record_launch(path):
            launches.append((registry.read_bytes(), download(team_cache)))
            return launch(path)

        def record_remove(path, *args, **kwargs):
            if Path(path) in (team_cache, producer_cache):
                removed.append(path)
            return remove_tree(path, *args, **kwargs)

        def record_native(argv, cwd, *args, **kwargs):
            if argv[1:3] in (["plugin", "enable"], ["plugin", "upgrade"], ["plugin", "install"]):
                plugin_workdirs.append((argv[3], Path(cwd)))
            return native(argv, cwd, *args, **kwargs)

        with (
            unittest.mock.patch.object(FOLLOW, "start_deletion", side_effect=record_launch),
            unittest.mock.patch.object(FOLLOW.shutil, "rmtree", side_effect=record_remove),
            unittest.mock.patch.object(FOLLOW, "run_command", side_effect=record_native),
        ):
            output = "\n".join(self.run_follow())

        with self.subTest("cleanup starts after both backups restore"):
            self.assertTrue(launches)
            self.assertTrue(all(state == (saved_registry, saved_team) for state in launches))
        with self.subTest("rollback moves failed downloads aside"):
            self.assertEqual(removed, [])
        with self.subTest("native plugin mutations cannot reach the current project"):
            self.assertIn("core-ops@core-ops", [plugin for plugin, _ in plugin_workdirs])
            self.assertTrue(all(not cwd.is_relative_to(self.repo) for _, cwd in plugin_workdirs))

        self.assertIn("`omp plugin upgrade core-ops@core-ops` exited 7", output)
        calls = self.calls()
        self.assertLess(
            calls.index(["plugin", "enable", producer, "--scope=user"]),
            calls.index(["plugin", "upgrade", f"engineering@{B}", "--scope=user"]),
        )
        self.assertLess(calls.index([*upgrade(f"engineering@{B}"), "--scope=user"]),
                        calls.index(upgrade("core-ops@core-ops")))
        self.assertEqual(self.installed_path.read_bytes(), saved_records)
        self.assertFalse((self.installed_path.parent / "cache/plugins" / producer).exists())
        self.assertEqual(lock.read_bytes(), edited)
        self.assertEqual(self.sh("git", "ls-files", "-s", cwd=self.repo), index)
        self.assertEqual(registry.read_bytes(), saved_registry)
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())
        with self.subTest(cache=B):
            self.assertEqual(download(team_cache), saved_team)
        with self.subTest(cache="agent-infra"):
            self.assertEqual(download(producer_cache), {Path("marketplace.json"): saved_producer_catalog})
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
        self.fail_claude_finalization()

        output = "\n".join(self.run_follow())

        self.assertIn("`scripts/claude-plugins-update` exited 13", output)
        self.assertEqual(self.installed()[f"engineering@{B}"], "2.0.0")
        self.assertEqual(self.installed()[f"dev-infra@{B}"], "2.0.0")
        self.assertEqual(lock.read_bytes(), before)
        self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=team_cache), saved)
        self.assertFalse((team_cache.parent / "agent-infra").exists())
        self.assertFalse(FOLLOW.catalog_witness(self.repo).exists())

    def fail_claude_finalization(self) -> None:
        updater = self.upstream / "scripts/claude-plugins-update"
        updater.write_text("#!/bin/sh\nexit 13\n")
        updater.chmod(0o755)
        self.target = self.commit_upstream("seed a failing catalog updater")
        self.take_upstream()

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
        published = []

        def interrupt_after_replace(source: Path, target: Path) -> None:
            replace(source, target)
            if target == witness and not published:
                published.append(target)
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
        self.fail_claude_finalization()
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

        self.assertIn("`scripts/claude-plugins-update` exited 13", output)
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
        self.fail_claude_finalization()
        rename, restore_lock = Path.rename, FOLLOW.put_back_marketplace_lock

        def stop(_signum, _frame):
            raise SystemExit(143)

        def restore(path, data):
            self.assertNotEqual(path.read_bytes(), data)
            signal.raise_signal(signal.SIGTERM)
            return restore_lock(path, data)

        def move_then_interrupt(path, target):
            moved = rename(path, target)
            if path == cache:
                signal.raise_signal(signal.SIGTERM)
            return moved

        old = signal.signal(signal.SIGTERM, stop)
        try:
            patch = (
                unittest.mock.patch.object(FOLLOW, "put_back_marketplace_lock", side_effect=restore)
                if during_lock else unittest.mock.patch.object(Path, "rename", autospec=True, side_effect=move_then_interrupt)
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
        self.assertEqual((backup / ".dotfiles-follow-owner").read_bytes(), os.fsencode(backup.resolve()) + b"\n")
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
        """Serve the team catalog from URL, and give Oh My Pi its registry, as the pin keeps it, for
        the fake's registrations: the fake reads and writes them there from now on."""
        os.environ["FAKE_OMP_TEAM_REMOTE"] = url
        registry = self.home / ".omp" / "marketplaces.json"
        registry.parent.mkdir(exist_ok=True)
        cache = self.repo / "omp/plugins/cache/marketplaces" / B
        state = fake_omp.read_state(self.fake_state)
        state["registry_file"] = True
        fake_omp.write_state(self.fake_state, state)
        fake_omp.write_registry(registry, [tuple(entry) for entry in state["registrations"]], self.repo / "omp/plugins")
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

    def test_fi1_follow_moves_verification_and_tasks_and_its_tools_condition_clears(self) -> None:
        self.team_machine(retained_at(A), [(A, S)], B, fail={"add": True})
        opened = self.run_follow()
        self.assertEqual(len(opened), 1, opened)
        self.assertIn("TOOLS NOT INSTALLED", opened[0])
        self.assertIn(f"plugin marketplace add {S}", opened[0])
        self.assertEqual(self.calls(), [LIST, update(A), ADD])
        self.assertEqual(self.installed(), {**retained_at(A), "core-ops@core-ops": "2.0.0"})
        state = fake_omp.read_state(self.fake_state)
        del state["fail"]
        fake_omp.write_state(self.fake_state, state)

        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.calls()[3:], fake_omp.move_calls(A, B))
        self.assertEqual(self.installed(), {**retained_at(B), "core-ops@core-ops": "2.0.0"})
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assert_clean_lock()

    def test_fi2_follow_fetches_the_catalog_once_with_no_change_of_name(self) -> None:
        self.team_machine(at(A), [(A, S)], A)
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.calls(), [LIST, update(A)])
        self.assertEqual(self.state_data()["tools_ok_head"], self.target)
        self.assert_clean_lock()

    def test_fi3_another_plugin_from_the_team_catalog_gets_no_second_fetch(self) -> None:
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
        self.team_machine(retained_at(A), [(A, S)], B, fail={"install": [f"tasks@{B}"]})
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn(f"`omp plugin install tasks@{B}`", messages[0])
        self.assertEqual(self.calls(), fake_omp.move_calls(A, B)[:-1])
        self.assertNotEqual(self.state_data().get("tools_ok_head"), self.target)
        self.assert_clean_lock()

    def test_fi5_a_plugin_of_another_repository_gets_its_catalogs_update_and_upgrade(self) -> None:
        installed = {f"verification@{A}": "0.2.0", f"tasks@{O}": "0.0.5"}
        self.team_machine(installed, [(A, S), (O, fake_omp.OTHER_SOURCE)], A, catalogs={
            S: {"name": A},
            fake_omp.OTHER_SOURCE: {"name": O, "versions": {"tasks": "2.0.0"}},
        })
        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertEqual(self.calls(), [LIST, update(A), update(O), upgrade(f"tasks@{O}")])
        self.assertEqual(self.installed()[f"tasks@{O}"], "2.0.0")
        self.assert_clean_lock()


if __name__ == "__main__":
    unittest.main()
