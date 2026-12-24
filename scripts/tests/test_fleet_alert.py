"""scripts/fleet-alert: a box notice reaches #fleet-alerts through the alert sink's Slack topic.

The box's timers and tools post their notices through this one helper (dispatch://INFRA-7300's R2:
alerts reach each fan through Slack, and no route names a fan's role). These tests drive it against
a stand-in gcloud (gcloud_stub.py) and read back what it published.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gcloud_stub import FLEET_ALERT, PUBLISHER, TOPIC, calls, gcloud_env, published, refusals

# The route every box takes with no override: the alert sink's Slack topic and its publisher, as
# theorem-labs/agent-infra's omp-session-sql/failed.sh names them.
DEFAULT_TOPIC = "projects/theorem-agent-infra/topics/alerts-to-slack"
DEFAULT_PUBLISHER = "dev-box@theorem-agent-infra.iam.gserviceaccount.com"


class FleetAlert(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"HOME": str(self.root / "home"), **gcloud_env(self.root)}

    def post(self, message: str = "AGENT-CLEAN FAILED on box: stale-tmp failed.", *extra: str,
             **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(FLEET_ALERT), "--program", "agent-clean", "--key", "agent-clean/box/failed",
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
        # The publisher's own token, minted from the Application Default Credentials, as failed.sh does.
        self.assertEqual(calls(self.root), [f"mint {PUBLISHER}", "publish"])
        self.assertEqual(post["token"], "minted-token")
        self.assertEqual(post["notification"], {
            "origin": "agent-infra", "program": "agent-clean", "key": "agent-clean/box/failed", "state": "firing",
            "summary": "AGENT-CLEAN FAILED on box: stale-tmp failed.", "instructions": ""})

    def test_the_summary_is_cut_to_600_characters_and_instructions_are_carried(self) -> None:
        instructions = self.root / "instructions.txt"
        _ = instructions.write_text("Read journalctl -u agent-clean.", encoding="utf-8")
        r = self.post("x" * 700, "--instructions-file", str(instructions))
        self.assertEqual(r.returncode, 0, r.stderr)
        [post] = published(self.root)
        self.assertEqual(post["notification"]["summary"], "x" * 600)
        self.assertEqual(post["notification"]["instructions"], "Read journalctl -u agent-clean.")

    def test_the_summary_is_cut_by_characters_not_bytes_whatever_the_callers_locale(self) -> None:
        # unit-health-watch's messages hold `…` and `[…]`. A cut that counts bytes under the C locale
        # a timer runs in would split a character and lose the end of the message.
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

    def post_with_slow_mint(self, limit: str) -> subprocess.CompletedProcess[str]:
        # Scale the old hard-coded 20 s mint limit to 2 s. The new override goes straight to
        # GNU timeout, so a 4 s mint misses both the old limit and the 1 s override, but fits in 8 s.
        real_timeout = shutil.which("timeout")
        if real_timeout is None:
            self.fail("GNU timeout is required")
        timeout = self.root / "bin" / "timeout"
        _ = timeout.write_text(
            '#!/bin/bash\n'
            'if [[ $3 == 20 && ${!#} == --impersonate-service-account=* ]]; then\n'
            '  set -- "$1" "$2" 2 "${@:4}"\n'
            'fi\n'
            'exec "$STUB_REAL_TIMEOUT" "$@"\n',
            encoding="utf-8",
        )
        timeout.chmod(0o755)
        return self.post(FLEET_ALERT_MINT_SECONDS=limit, STUB_GCLOUD_MINT_DELAY="4",
                         STUB_GCLOUD_DENY_ADC_PUBLISH="1", STUB_REAL_TIMEOUT=real_timeout)

    def test_a_timed_out_mint_is_named_on_the_final_publish_refusal(self) -> None:
        r = self.post_with_slow_mint("1")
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

    def test_a_mint_slower_than_the_old_limit_can_still_publish(self) -> None:
        r = self.post_with_slow_mint("8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(calls(self.root), [f"mint {PUBLISHER}", "publish"])
        [post] = published(self.root)
        self.assertEqual(post["token"], "minted-token")
        self.assertEqual(refusals(self.root), [])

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
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ agent-clean agent-clean/box/failed gcloud pubsub "
                               r"topics publish exited 1: ")

    def test_no_token_at_all_is_said_counted_and_nothing_is_published(self) -> None:
        r = self.post(STUB_GCLOUD_MINT_EXIT="1", STUB_GCLOUD_ADC_EXIT="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("fleet-alert: NOT POSTED: gcloud could not make an access token", r.stderr)
        self.assertEqual(published(self.root), [])
        self.assertEqual(len(refusals(self.root)), 1)

    def test_a_route_set_empty_is_refused_loudly_and_counted_and_a_post_is_not(self) -> None:
        # An override that empties the topic leaves no route: refused before any call, said on
        # stderr, and counted, once per notice.
        for n in (1, 2):
            r = self.post(FLEET_ALERT_TOPIC="")
            self.assertEqual(r.returncode, 1)
            self.assertIn("fleet-alert: NOT POSTED: no route: FLEET_ALERT_TOPIC is set, and empty "
                          f"(refusal {n} on this machine", r.stderr)
        self.assertEqual(calls(self.root), [])
        self.assertEqual(len(refusals(self.root)), 2)
        # The control: a notice that posts adds no refusal.
        r = self.post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(published(self.root)), 1)
        self.assertEqual(len(refusals(self.root)), 2)

    def test_with_no_override_every_box_takes_the_sinks_topic_and_publisher(self) -> None:
        # No environment and no file to install: the defaults are the route, so a box that runs this
        # repository posts with nothing set up.
        env = {k: v for k, v in self.env.items() if k not in ("FLEET_ALERT_TOPIC", "FLEET_ALERT_PUBLISHER")}
        r = subprocess.run([str(FLEET_ALERT), "--program", "p", "--key", "k", "--message-file", "-"],
                           input="m", capture_output=True, text=True, check=False, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls(self.root), [f"mint {DEFAULT_PUBLISHER}", "publish"])
        self.assertEqual(published(self.root)[0]["topic"], DEFAULT_TOPIC)
        self.assertEqual(r.stderr, "")
        # An override wins over the default.
        r = self.post(FLEET_ALERT_TOPIC="projects/other/topics/t")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(published(self.root)[-1]["topic"], "projects/other/topics/t")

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
