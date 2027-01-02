"""scripts/fleet-alert: a box notice reaches the fleet alert channel through the alert sink's Slack topic.

The box's timers and tools post their notices through this one helper. These tests drive it
against a stand-in gcloud
(gcloud_stub.py) and read back what it published. The sink's route comes from the caller
(gcloud_env names a test topic, publisher and origin) or from an overlay env.sh under a scratch
DOTFILES_DIR.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from gcloud_stub import FLEET_ALERT, ORIGIN, PUBLISHER, TOPIC, calls, gcloud_env, published, refusals

OVERLAY_TOPIC = "projects/example-project/topics/alerts"
OVERLAY_PUBLISHER = "publisher@example-project.iam.gserviceaccount.com"
OVERLAY_ORIGIN = "example-sink-origin"


class FleetAlert(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"HOME": str(self.root / "home"), **gcloud_env(self.root)}

    def post(self, message: str = "BOX-CLEANUP FAILED on box: tmp-stale-reap failed.", *extra: str,
             **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(FLEET_ALERT), "--program", "box-cleanup", "--key", "box-cleanup/box/failed",
             "--message-file", "-", *extra],
            input=message, capture_output=True, text=True, check=False, timeout=60,
            env={**self.env, **env},
        )

    def test_a_notice_is_published_to_the_sinks_topic_as_a_program_notification(self) -> None:
        r = self.post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        [post] = published(self.root)
        self.assertEqual(post["topic"], TOPIC)
        self.assertEqual(calls(self.root), [f"mint {PUBLISHER}", "publish"])
        self.assertEqual(post["token"], "minted-token")
        self.assertEqual(post["notification"], {
            "origin": ORIGIN, "program": "box-cleanup", "key": "box-cleanup/box/failed", "state": "firing",
            "summary": "BOX-CLEANUP FAILED on box: tmp-stale-reap failed.", "instructions": ""})

    def test_the_token_is_in_memory_where_the_machine_can_and_gone_after_the_post(self) -> None:
        tmpdir = self.root / "tmp"
        tmpdir.mkdir()
        in_memory = os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
        for posts, status in enumerate((0, 1), 1):
            with self.subTest(publish_exit=status):
                r = self.post(TMPDIR=str(tmpdir), STUB_GCLOUD_PUBLISH_EXIT=str(status))
                self.assertEqual(r.returncode, status, r.stderr)
                self.assertEqual(len(published(self.root)), posts)
                directory = Path(published(self.root)[-1]["token_file"]).parent
                self.assertEqual(directory.parent, Path("/dev/shm") if in_memory else tmpdir)
                self.assertFalse(directory.exists())

    def test_the_summary_is_cut_to_600_characters_and_instructions_are_carried(self) -> None:
        instructions = self.root / "instructions.txt"
        _ = instructions.write_text("Read journalctl -u box-cleanup.", encoding="utf-8")
        r = self.post("x" * 700, "--instructions-file", str(instructions))
        self.assertEqual(r.returncode, 0, r.stderr)
        [post] = published(self.root)
        self.assertEqual(post["notification"]["summary"], "x" * 600)
        self.assertEqual(post["notification"]["instructions"], "Read journalctl -u box-cleanup.")

    def test_the_summary_is_cut_by_characters_not_bytes_whatever_the_callers_locale(self) -> None:
        r = self.post("…" * 700, LC_ALL="C", LANG="C")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(published(self.root)[0]["notification"]["summary"], "…" * 600)

    def test_a_mint_that_fails_falls_back_to_the_application_default_token(self) -> None:
        r = self.post(STUB_GCLOUD_MINT_EXIT="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), [f"mint {PUBLISHER}", "adc", "publish"])
        self.assertEqual(published(self.root)[0]["token"], "adc-token")
        self.assertIn("could not mint an access token for the publisher", r.stderr)
        self.assertNotIn("adc-token", r.stdout + r.stderr)

    def test_a_timed_out_mint_is_named_on_the_final_publish_refusal(self) -> None:
        r = self.post(FLEET_ALERT_MINT_SECONDS="1", STUB_GCLOUD_MINT_DELAY="4",
                      STUB_GCLOUD_DENY_ADC_PUBLISH="1")
        self.assertEqual(r.returncode, 1, r.stderr)
        [post] = published(self.root)
        self.assertEqual(post["token"], "adc-token")
        reason = ("publisher token mint failed (exit 124: past 1 s), so the ADC token was used; "
                  "gcloud pubsub topics publish exited 1: "
                  "ERROR: (gcloud.pubsub.topics.publish) IAM_PERMISSION_DENIED: ADC cannot publish")
        self.assertIn(f"fleet-alert: NOT POSTED: {reason}", r.stderr.splitlines()[-1])
        [line] = refusals(self.root)
        self.assertIn(reason, line)
        self.assertNotIn("adc-token", r.stdout + r.stderr + line)
        self.assertNotIn("minted-token", r.stdout + r.stderr + line)

    def test_a_refused_publish_is_said_with_gclouds_last_line_counted_and_exits_1(self) -> None:
        r = self.post(STUB_GCLOUD_PUBLISH_EXIT="1")
        self.assertEqual(r.returncode, 1)
        log = self.env["FLEET_ALERT_REFUSALS"]
        self.assertEqual(r.stderr.strip().splitlines()[-1],
                         "fleet-alert: NOT POSTED: gcloud pubsub topics publish exited 1: ERROR: "
                         "(gcloud.pubsub.topics.publish) PERMISSION_DENIED: the stand-in refused the publish "
                         f"(refusal 1 on this machine, counted in {log})")
        self.assertNotIn("minted-token", r.stdout + r.stderr)
        [line] = refusals(self.root)
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ box-cleanup box-cleanup/box/failed gcloud pubsub "
                               r"topics publish exited 1: ")

    def test_no_token_at_all_is_said_counted_and_nothing_is_published(self) -> None:
        r = self.post(STUB_GCLOUD_MINT_EXIT="1", STUB_GCLOUD_ADC_EXIT="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("fleet-alert: NOT POSTED: gcloud could not make an access token", r.stderr)
        self.assertEqual(published(self.root), [])
        self.assertEqual(len(refusals(self.root)), 1)

    def test_a_route_set_empty_is_refused_loudly_and_counted_and_a_post_is_not(self) -> None:
        for n in (1, 2):
            r = self.post(FLEET_ALERT_TOPIC="")
            self.assertEqual(r.returncode, 1)
            self.assertIn("fleet-alert: NOT POSTED: no route: FLEET_ALERT_TOPIC is set, and empty "
                          f"(refusal {n} on this machine", r.stderr)
        self.assertEqual(calls(self.root), [])
        self.assertEqual(len(refusals(self.root)), 2)
        r = self.post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(published(self.root)), 1)
        self.assertEqual(len(refusals(self.root)), 2)

    def overlay(self, text: str | None) -> dict[str, str]:
        """The test env with no FLEET_ALERT_* of the caller's and DOTFILES_DIR naming a scratch
        checkout whose overlay env.sh is TEXT (none when TEXT is None)."""
        env_sh = self.root / "dotfiles" / ".secrets" / "dotfiles" / "env.sh"
        if text is not None:
            env_sh.parent.mkdir(parents=True, exist_ok=True)
            _ = env_sh.write_text(text, encoding="utf-8")
        self.overlay_dir = env_sh.parent
        return {**{k: v for k, v in self.env.items() if not k.startswith("FLEET_ALERT_") or k == "FLEET_ALERT_REFUSALS"},
                "DOTFILES_DIR": str(self.root / "dotfiles")}

    def post_raw(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(FLEET_ALERT), "--program", "p", "--key", "k", "--message-file", "-"],
                              input="m", capture_output=True, text=True, check=False, timeout=60, env=env)

    def test_with_no_override_every_box_takes_the_overlays_route(self) -> None:
        env = self.overlay(f"FLEET_ALERT_TOPIC={OVERLAY_TOPIC}\nFLEET_ALERT_PUBLISHER={OVERLAY_PUBLISHER}\n"
                           f"FLEET_ALERT_ORIGIN={OVERLAY_ORIGIN}\n")
        r = self.post_raw(env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), [f"mint {OVERLAY_PUBLISHER}", "publish"])
        [post] = published(self.root)
        self.assertEqual(post["topic"], OVERLAY_TOPIC)
        self.assertEqual(post["notification"]["origin"], OVERLAY_ORIGIN)
        self.assertEqual(r.stderr, "")
        r = self.post_raw({**env, "FLEET_ALERT_TOPIC": "projects/other/topics/t"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(published(self.root)[-1]["topic"], "projects/other/topics/t")

    def test_without_the_overlay_and_no_override_nothing_is_posted_and_one_line_names_the_route(self) -> None:
        """No route from the caller and none from the overlay: no gcloud call, exit 1, and one line on
        stderr, the overlay's sentence, which names the refusal it counted; the refusal log holds the
        reason."""
        r = self.post_raw(self.overlay(None))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls(self.root), [])
        [line] = r.stderr.splitlines()
        self.assertTrue(line.startswith(
            f"fleet-alert: NOT POSTED (refusal 1 on this machine, counted in {self.root / 'refusals.log'}). The alert"
            " sink's route (FLEET_ALERT_TOPIC,FLEET_ALERT_PUBLISHER,FLEET_ALERT_ORIGIN) comes from the private"
            f" overlay at {self.overlay_dir}, "), line)
        [entry] = refusals(self.root)
        self.assertTrue(entry.endswith(" p k no route: neither the caller nor the overlay names FLEET_ALERT_TOPIC"
                                       " FLEET_ALERT_PUBLISHER FLEET_ALERT_ORIGIN"), entry)

    def test_an_overlay_that_names_no_publisher_is_refused_too(self) -> None:
        r = self.post_raw(self.overlay(f"FLEET_ALERT_TOPIC={OVERLAY_TOPIC}\nFLEET_ALERT_ORIGIN={OVERLAY_ORIGIN}\n"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls(self.root), [])
        self.assertIn("route (FLEET_ALERT_PUBLISHER) comes from the private overlay", r.stderr)

    def test_an_overlay_that_names_no_origin_is_refused_and_no_origin_of_its_own_is_used(self) -> None:
        """The origin the sink files a notice under is part of its route: a notice under an origin of
        fleet-alert's own would reach the sink as another sender's. So an overlay that names a topic
        and a publisher and no origin posts nothing, and says so in one line."""
        r = self.post_raw(self.overlay(f"FLEET_ALERT_TOPIC={OVERLAY_TOPIC}\nFLEET_ALERT_PUBLISHER={OVERLAY_PUBLISHER}\n"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(calls(self.root), [])
        [line] = r.stderr.splitlines()
        self.assertIn("route (FLEET_ALERT_ORIGIN) comes from the private overlay", line)
        self.assertEqual(len(refusals(self.root)), 1)

    def test_an_origin_set_empty_is_refused_and_counted(self) -> None:
        r = self.post(FLEET_ALERT_ORIGIN="")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.splitlines(), [
            "fleet-alert: NOT POSTED: no route: FLEET_ALERT_ORIGIN is set, and empty "
            f"(refusal 1 on this machine, counted in {self.root / 'refusals.log'})"])
        self.assertEqual(calls(self.root), [])

    def test_a_publisher_set_empty_uses_the_application_default_token_with_no_mint(self) -> None:
        r = self.post(FLEET_ALERT_PUBLISHER="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), ["adc", "publish"])
        self.assertEqual(r.stderr, "")

    def test_a_usage_error_exits_2_and_calls_nothing(self) -> None:
        r = subprocess.run([str(FLEET_ALERT), "--program", "p"], capture_output=True, text=True, check=False,
                           timeout=60, env=self.env)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(calls(self.root), [])


if __name__ == "__main__":
    unittest.main()
