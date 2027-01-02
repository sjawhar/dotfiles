"""scripts/fleet-alert: a box notice reaches #fleet-alerts through the alert sink's Slack topic.

The box's timers and tools post their notices through this one helper (dispatch://INFRA-7300's R2:
alerts reach each fan through Slack, and no route names a fan's role). These tests drive it against
a stand-in gcloud (gcloud_stub.py) and read back what it published.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from gcloud_stub import FLEET_ALERT, PUBLISHER, TOPIC, calls, gcloud_env, published, refusals

URL = "https://example.com/box-cleanup.md#when-a-notice-comes"
DEFAULT_TOPIC = "projects/theorem-agent-infra/topics/alerts-to-slack"
DEFAULT_PUBLISHER = "dev-box@theorem-agent-infra.iam.gserviceaccount.com"


class FleetAlert(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"HOME": str(self.root / "home"), **gcloud_env(self.root)}

    def post(self, message: str = "BOX-CLEANUP FAILED on box: tmp-stale-reap failed.", *options: str,
             **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(FLEET_ALERT), "--program", "box-cleanup", "--key", "box-cleanup/box/failed",
             "--url", URL, "--message-file", "-", *options],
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
            "origin": "agent-infra", "program": "box-cleanup", "key": "box-cleanup/box/failed", "state": "firing",
            "level": "notification", "subject": "BOX-CLEANUP FAILED on box: tmp-stale-reap failed.", "url": URL})

    def test_a_caller_can_end_its_alert_or_send_a_record_and_no_other_level_or_state(self) -> None:
        for option, value, status in (("--state", "cleared", 0), ("--level", "record", 0),
                                      ("--state", "ended", 2), ("--level", "page", 2)):
            with self.subTest(option=option, value=value):
                before = len(published(self.root)) if calls(self.root) else 0
                r = self.post("m", option, value)
                self.assertEqual(r.returncode, status, r.stderr)
                after = published(self.root)
                self.assertEqual(len(after) - before, 1 - status // 2)
                if status == 0:
                    sent = after[-1]["notification"]
                    default = {"level": "notification", "state": "firing"}
                    self.assertEqual({key: sent[key] for key in default}, {**default, option[2:]: value})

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

    def test_the_subject_is_one_line_of_at_most_200_characters_whatever_the_callers_locale(self) -> None:
        for message, subject in (
            ("two lines\n\tof one  notice\n", "two lines of one notice"),
            ("é" * 200, "é" * 200),
            ("é" * 201, "é" * 199 + "…"),
            ("word " * 60, "word " * 38 + "word…"),
        ):
            with self.subTest(message=message):
                r = self.post(message, LC_ALL="C", LANG="C")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(published(self.root)[-1]["notification"]["subject"], subject)

    def test_a_message_of_blanks_alone_is_refused_and_counted(self) -> None:
        for refused, message in enumerate((" \n\t", "\u00a0\u3000\u200b"), 1):
            with self.subTest(message=message):
                r = self.post(message, LC_ALL="C", LANG="C")
                self.assertEqual(r.returncode, 1)
                self.assertIn("fleet-alert: NOT POSTED: the message is empty", r.stderr)
                self.assertEqual(calls(self.root), [])
                self.assertEqual(len(refusals(self.root)), refused)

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

    def test_with_no_override_every_box_takes_the_sinks_topic_and_publisher(self) -> None:
        env = {k: v for k, v in self.env.items() if k not in ("FLEET_ALERT_TOPIC", "FLEET_ALERT_PUBLISHER")}
        r = subprocess.run([str(FLEET_ALERT), "--program", "p", "--key", "k", "--url", URL, "--message-file", "-"],
                           input="m", capture_output=True, text=True, check=False, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), [f"mint {DEFAULT_PUBLISHER}", "publish"])
        self.assertEqual(published(self.root)[0]["topic"], DEFAULT_TOPIC)
        self.assertEqual(r.stderr, "")
        r = self.post(FLEET_ALERT_TOPIC="projects/other/topics/t")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(published(self.root)[-1]["topic"], "projects/other/topics/t")

    def test_a_publisher_set_empty_uses_the_application_default_token_with_no_mint(self) -> None:
        r = self.post(FLEET_ALERT_PUBLISHER="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), ["adc", "publish"])
        self.assertEqual(r.stderr, "")

    def test_a_notice_with_no_page_exits_2_and_calls_nothing(self) -> None:
        r = subprocess.run([str(FLEET_ALERT), "--program", "p", "--key", "k", "--message-file", "-"], input="m",
                           capture_output=True, text=True, check=False, timeout=60, env=self.env)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(calls(self.root), [])


if __name__ == "__main__":
    unittest.main()
