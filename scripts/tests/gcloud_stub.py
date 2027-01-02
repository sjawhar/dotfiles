"""A stand-in gcloud for the tests of scripts/fleet-alert and of the box tools that post through it.

`gcloud_env(directory)` writes the stand-in into DIRECTORY/bin and returns the settings that put it
first on PATH, record each call in DIRECTORY/gcloud.calls, name a test topic and publisher, and keep
the helper's refusal log in DIRECTORY/refusals.log. `published(directory)` reads back each publish:
its topic, the access token it was given, the file that held the token, and its notification. `calls(directory)` reads back the
kind of each call: `mint <account>`, `adc` or `publish`. `refusals(directory)` reads back the
refusal log's lines. `opens_a_section(url)` says whether a notice's link opens a heading of a page
in this checkout.

The stand-in answers `auth application-default print-access-token` with a token (`minted-token`
with --impersonate-service-account, `adc-token` without), and `pubsub topics publish TOPIC
--message=... --access-token-file=...` with a message id. STUB_GCLOUD_MINT_EXIT,
STUB_GCLOUD_ADC_EXIT and STUB_GCLOUD_PUBLISH_EXIT make each of those exit with that status instead;
a failed publish prints a PERMISSION_DENIED line on stderr, as gcloud does.
STUB_GCLOUD_MINT_DELAY delays only the impersonated mint. STUB_GCLOUD_DENY_ADC_PUBLISH=1
lets the publisher token post but refuses a publish using the ADC token.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

FLEET_ALERT = Path(__file__).resolve().parents[1] / "fleet-alert"
PAGES = "https://github.com/sjawhar/dotfiles/blob/main/"
TOPIC = "projects/test-project/topics/alerts-to-slack"
PUBLISHER = "publisher@test-project.example"

STUB = r"""#!/bin/bash
rec=${STUB_GCLOUD_RECORD:?}
if [[ ${1-} == auth && ${2-} == application-default && ${3-} == print-access-token ]]; then
  if [[ ${4-} == --impersonate-service-account=* ]]; then
    printf 'mint %s\n' "${4#*=}" >> "$rec"
    if [[ -n ${STUB_GCLOUD_MINT_DELAY:-} ]]; then sleep "$STUB_GCLOUD_MINT_DELAY"; fi
    [[ ${STUB_GCLOUD_MINT_EXIT:-0} == 0 ]] || { echo "ERROR: (gcloud.auth) stand-in refused the mint" >&2; exit "$STUB_GCLOUD_MINT_EXIT"; }
    echo minted-token
    exit 0
  fi
  printf 'adc\n' >> "$rec"
  [[ ${STUB_GCLOUD_ADC_EXIT:-0} == 0 ]] || { echo "ERROR: (gcloud.auth) stand-in has no credentials" >&2; exit "$STUB_GCLOUD_ADC_EXIT"; }
  echo adc-token
  exit 0
fi
if [[ ${1-} == pubsub && ${2-} == topics && ${3-} == publish ]]; then
  topic=${4-} message='' token='' token_file=''
  for arg in "${@:5}"; do
    case $arg in
      --message=*) message=${arg#--message=} ;;
      --access-token-file=*) token_file=${arg#*=}; token=$(< "$token_file") ;;
    esac
  done
  printf 'publish\t%s\t%s\t%s\t%s\n' "$topic" "$token" "$token_file" "$message" >> "$rec"
  if [[ ${STUB_GCLOUD_DENY_ADC_PUBLISH:-0} == 1 && $token == adc-token ]]; then
    echo "ERROR: (gcloud.pubsub.topics.publish) IAM_PERMISSION_DENIED: ADC cannot publish" >&2
    exit 1
  fi
  if [[ ${STUB_GCLOUD_PUBLISH_EXIT:-0} != 0 ]]; then
    echo "ERROR: (gcloud.pubsub.topics.publish) PERMISSION_DENIED: the stand-in refused the publish" >&2
    exit "$STUB_GCLOUD_PUBLISH_EXIT"
  fi
  echo "messageIds: ['1']"
  exit 0
fi
echo "stand-in gcloud: unexpected call: $*" >&2
exit 64
"""


def gcloud_env(directory: Path) -> dict[str, str]:
    """Write the stand-in gcloud into DIRECTORY/bin and return the settings that use it."""
    bin_dir = directory / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "gcloud"
    _ = stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    return {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "STUB_GCLOUD_RECORD": str(directory / "gcloud.calls"),
        "FLEET_ALERT_TOPIC": TOPIC,
        "FLEET_ALERT_PUBLISHER": PUBLISHER,
        "FLEET_ALERT_REFUSALS": str(directory / "refusals.log"),
    }


def _lines(directory: Path) -> list[str]:
    record = directory / "gcloud.calls"
    return record.read_text(encoding="utf-8").splitlines() if record.exists() else []


def calls(directory: Path) -> list[str]:
    """The kind of each call the stand-in got, in order: `mint <account>`, `adc` or `publish`."""
    return [line.split("\t", 1)[0] for line in _lines(directory)]


def published(directory: Path) -> list[dict]:
    """Each publish the stand-in got: {"topic", "token", "token_file", "notification"}."""
    out = []
    for line in _lines(directory):
        if line.startswith("publish\t"):
            _, topic, token, token_file, message = line.split("\t", 4)
            out.append({"topic": topic, "token": token, "token_file": token_file, "notification": json.loads(message)})
    return out


def refusals(directory: Path) -> list[str]:
    """The lines of the helper's refusal log: one per notice it could not post."""
    log = directory / "refusals.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def opens_a_section(url: str) -> bool:
    path, _, section = url.removeprefix(PAGES).partition("#")
    page = FLEET_ALERT.parents[1] / path
    return url.startswith(PAGES) and section in {
        re.sub(r"[^\w -]", "", line.lstrip("#").strip().lower()).replace(" ", "-")
        for line in page.read_text(encoding="utf-8").splitlines() if line.startswith("#")}
