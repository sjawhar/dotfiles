#!/usr/bin/env python3
"""devbox/docker-cap's build-cache bound (dispatch://INFRA-586).

Until 2026-11-01 the script bounded the cache with BuildKit's own `--max-used-space` cap. That
cap is a no-op on a box with the containerd image store: BuildKit compares it against the sum
of the PRIVATE bytes of its records only, skipping every record whose layer chain also exists
in the image store (moby/buildkit v0.26.2 cache/manager.go, prune()). On sami-rocqperf that was
16.3 GB of 65.1 GB, so a 50 GB cap removed nothing while the disk stood at 97% used.

The bound is now an age ladder: while the cache is over the cap, remove the records no build has
used for each age in turn, oldest age first, stopping at the first age that brings it under.
The last age is a floor that protects a build running now.

Technique: `docker` and `df` are stubs first on PATH. The docker stub holds the cache size in a
file, answers `builder du` from it, and lets each test say how many bytes each `until=` age
removes; it logs every prune so a test can assert which ones ran, and in which order. It also
answers `ps -a`, `images` and `image rm` from files a test writes beside its state: the
containers' images, the tags, and the image size `system df` reports.
"""

import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "docker-cap"
GB = 1000000000

DOCKER_STUB = r"""#!/bin/bash
set -euo pipefail
human() { awk -v n="$1" 'BEGIN { printf "%.4gGB\n", n / 1000000000 }'; }
case "$1 ${2:-}" in
"info --format")
    echo /var/lib/docker
    ;;
"builder du")
    # STUB_DU_FAIL_AT=N: the Nth `builder du` of the run exits 42, as a daemon error would.
    n=$(($(cat "$STUB_STATE.du" 2>/dev/null || echo 0) + 1))
    echo "$n" >"$STUB_STATE.du"
    if [[ "$n" == "${STUB_DU_FAIL_AT:-0}" ]]; then
        echo "stub docker: builder du failed" >&2
        exit 42
    fi
    size="$(cat "$STUB_STATE")"
    printf 'Shared:\t\t0B\nPrivate:\t%s\nReclaimable:\t%s\nTotal:\t\t%s\n' \
        "$(human "$size")" "$(human "$size")" "$(human "$size")"
    ;;
"builder prune")
    printf '%s\n' "$*" >>"$STUB_LOG"
    sleep "${STUB_PRUNE_SECONDS:-0}"
    age=""
    for arg in "$@"; do [[ $arg == until=* ]] && age="${arg#until=}"; done
    freed="$(awk -v a="${age%h}" -v s="$(cat "$STUB_STATE")" -v r="${STUB_REMOVES:-}" '
        BEGIN {
            n = split(r, parts, ",")
            for (i = 1; i <= n; i++) {
                split(parts[i], kv, ":")
                if (kv[1] + 0 == a + 0) { print (kv[2] < s ? kv[2] : s); exit }
            }
            print 0
        }')"
    awk -v s="$(cat "$STUB_STATE")" -v f="$freed" 'BEGIN { printf "%.0f\n", s - f }' >"$STUB_STATE"
    printf 'Total:\t%s\n' "$(human "$freed")"
    ;;
"image prune")
    printf '%s\n' "$*" >>"$STUB_LOG"
    sleep "${STUB_PRUNE_SECONDS:-0}"
    echo "Total reclaimed space: ${STUB_IMAGES_FREED:-0B}"
    ;;
"volume prune")
    printf '%s\n' "$*" >>"$STUB_LOG"
    sleep "${STUB_PRUNE_SECONDS:-0}"
    echo "Total reclaimed space: ${STUB_VOLUMES_FREED:-0B}"
    ;;
"system df")
    # STUB_SYSTEM_DF_FAIL=1: it exits 42, as a daemon error would.
    if [[ "${STUB_SYSTEM_DF_FAIL:-}" == 1 ]]; then
        echo "stub docker: system df failed" >&2
        exit 42
    fi
    # The image size is $STUB_STATE.isize's bytes where a test keeps one, else the reclaimable size.
    size="${STUB_IMAGES_RECLAIMABLE:-0B}"
    [[ ! -f "$STUB_STATE.isize" ]] || size="$(cat "$STUB_STATE.isize")B"
    printf 'TYPE\tTOTAL\tACTIVE\tSIZE\tRECLAIMABLE\nImages\t5\t2\t%s\t%s (50%%)\n' \
        "$size" "${STUB_IMAGES_RECLAIMABLE:-0B}"
    ;;
"ps -a")
    # The image of every container, running or stopped, one a line ($STUB_STATE.containers).
    cat "$STUB_STATE.containers" 2>/dev/null || true
    ;;
"images --no-trunc")
    # Every tag as "<repository>:<tag>|<image id>|<created>" ($STUB_STATE.images).
    cat "$STUB_STATE.images" 2>/dev/null || true
    ;;
"image rm")
    printf '%s\n' "$*" >>"$STUB_LOG"
    shift 2
    for ref in "$@"; do
        if grep -q "^$ref|" "$STUB_STATE.images"; then
            grep -v "^$ref|" "$STUB_STATE.images" >"$STUB_STATE.images.new" || true
            mv "$STUB_STATE.images.new" "$STUB_STATE.images"
            echo "$(($(cat "$STUB_STATE.isize") - ${STUB_RM_BYTES:-0}))" >"$STUB_STATE.isize"
            echo "Untagged: $ref"
        else
            echo "Error response from daemon: No such image: $ref" >&2
        fi
    done
    ;;
*)
    echo "stub docker: unexpected args: $*" >&2
    exit 1
    ;;
esac
"""

DF_STUB = r"""#!/bin/bash
set -euo pipefail
case "$*" in
*--output=pcent*) printf 'Use%%\n%s%%\n' "$STUB_PCT" ;;
*--output=avail*) printf 'Avail\n%s\n' "${STUB_AVAIL:-81820971008}" ;;
*)
    echo "stub df: unexpected args: $*" >&2
    exit 1
    ;;
esac
"""


class DockerCapTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.addCleanup(self.dir.cleanup)
        binned = root / "bin"
        binned.mkdir()
        # pgrep answers "no docker pull is running": the script skips every image pass while one
        # is, and on a host where a lane pulls an image beside the test the image passes below
        # never ran.
        for name, body in (("docker", DOCKER_STUB), ("df", DF_STUB), ("pgrep", "#!/bin/bash\nexit 1\n")):
            path = binned / name
            path.write_text(body)
            path.chmod(0o755)
        self.state = root / "cache"
        self.log = root / "prunes"
        self.env = {
            "PATH": f"{binned}:/usr/bin:/bin",
            "STUB_STATE": str(self.state),
            "STUB_LOG": str(self.log),
            "HOME": str(root),
            # The script's lock is $XDG_RUNTIME_DIR/docker-cap.lock, else /run/user/<uid>'s: the
            # host's own, which the hourly run takes, so a test run beside it skipped the real
            # run or was skipped by it. Where /run/user/<uid> does not exist (a Legion pod) the
            # script could not open its lock at all.
            "XDG_RUNTIME_DIR": str(root),
        }

    def run_cap(self, cache_bytes, pct, removes="", expect_rc=0, **extra):
        self.state.write_text(f"{cache_bytes}\n")
        Path(f"{self.state}.du").unlink(missing_ok=True)
        self.log.write_text("")
        result = subprocess.run(
            [str(SCRIPT)],
            capture_output=True,
            text=True,
            env={**self.env, "STUB_PCT": str(pct), "STUB_REMOVES": removes, **extra},
        )
        self.assertEqual(result.returncode, expect_rc, result.stdout + result.stderr)
        return result.stdout

    def builder_prunes(self):
        return [l for l in self.log.read_text().splitlines() if l.startswith("builder prune")]

    def prunes(self):
        """The ages of the age passes, in order."""
        return [l.split("until=")[1] for l in self.builder_prunes() if "until=" in l]

    def cap_passes(self):
        """The pass that asks BuildKit for the cap itself, once the ages leave the cache over it."""
        return [l for l in self.builder_prunes() if "--max-used-space" in l]

    def cache(self):
        return int(self.state.read_text().strip())

    def test_under_the_threshold_prunes_nothing(self):
        """The disk has room, so the hourly run costs a build nothing."""
        out = self.run_cap(65.1 * GB, 71, removes=f"48:{10 * GB}")
        self.assertIn("at or under 80%; nothing to do", out)
        self.assertEqual(self.log.read_text(), "")

    def test_the_ladder_stops_at_the_first_age_that_fits(self):
        """The 2026-11-01 state: 65.1 GB of cache against the 50 GB cap."""
        out = self.run_cap(
            65.1 * GB, 97, removes=f"48:{10 * GB},24:{20 * GB},12:{5 * GB},6:{5 * GB}"
        )
        self.assertEqual(self.prunes(), ["48h", "24h"])
        self.assertEqual(self.cache(), int(35.1 * GB))
        self.assertIn("build cache is now 35 GB, cap 50GB", out)

    def test_every_prune_names_an_age_or_the_cap_and_all(self):
        """--all, because a shared record is no candidate without it; an age, because the floor
        is what keeps a build that runs now; and after the last age, with the cache still over
        the cap, one pass that asks BuildKit for the cap itself."""
        self.run_cap(65.1 * GB, 97, removes=f"48:{GB},24:{GB},12:{GB},6:{GB}")
        lines = self.builder_prunes()
        for line in lines:
            self.assertIn("--all", line)
        for line in lines[:-1]:
            self.assertRegex(line, r"--filter until=\d+h")
        self.assertEqual(lines[-1], "builder prune --force --all --max-used-space 50GB")

    def test_the_floor_is_the_last_age(self):
        """Nothing under the cap is reached, so the ladder walks to its floor and stops there,
        and the cap pass runs once after it."""
        self.run_cap(65.1 * GB, 97, removes=f"48:{GB},24:{GB},12:{GB},6:{GB}")
        self.assertEqual(self.prunes(), ["48h", "24h", "12h", "6h"])
        self.assertEqual(len(self.cap_passes()), 1, self.builder_prunes())
        self.assertEqual(self.cache(), int(61.1 * GB))

    def test_a_ladder_that_fits_asks_for_no_cap_pass(self):
        self.run_cap(65.1 * GB, 97, removes=f"48:{10 * GB},24:{20 * GB}")
        self.assertEqual(self.prunes(), ["48h", "24h"])
        self.assertEqual(self.cap_passes(), [])

    def test_a_cache_under_the_cap_is_left_alone(self):
        """The cap is read in Docker's SI units: 49.9 GB is under a 50GB cap."""
        self.run_cap(49.9 * GB, 97, removes=f"48:{10 * GB}")
        self.assertEqual(self.prunes(), [])

    def test_the_cap_and_the_ladder_can_be_overridden(self):
        self.run_cap(
            65.1 * GB,
            97,
            removes=f"72:{60 * GB},6:{GB}",
            DOCKER_CAP_BUILD_CACHE="10GB",
            DOCKER_CAP_CACHE_AGES="72h 6h",
        )
        self.assertEqual(self.prunes(), ["72h"])
        self.assertEqual(self.cache(), int(5.1 * GB))

    def test_images_and_volumes_are_pruned_whatever_the_cache_does(self):
        out = self.run_cap(10 * GB, 97)
        self.assertIn("reclaimable images are 0 GB, at or under 100GB: untagged images older than 24 h", out)
        log = self.log.read_text()
        self.assertIn("image prune --force --filter until=24h", log)
        self.assertIn("volume prune --force", log)

    def test_a_prune_that_outruns_the_budget_is_stopped_and_nothing_starts_after_it(self):
        """Sol's probe of 2026-12-16: with DOCKER_CAP_BUDGET_SECONDS=1 a 2 s builder prune used
        the budget up, a 2 s volume prune still ran, and the step ended after 4.23 s. Every docker
        call now runs under what is left of the budget, so the prune is stopped at it and no
        later phase starts."""
        started = time.monotonic()
        out = self.run_cap(65.1 * GB, 97, removes=f"48:{GB}", DOCKER_CAP_BUDGET_SECONDS="2",
                           STUB_PRUNE_SECONDS="30")
        took = time.monotonic() - started
        self.assertLess(took, 6, out)
        self.assertEqual(self.log.read_text().splitlines(), ["builder prune --force --all --filter until=48h"])
        self.assertIn("reached before the image passes; skipping them", out)
        self.assertIn("reached before the volume pass; skipping it", out)
        self.assertIn("docker-cap: reclaimed-bytes: 0\n", out)

    def test_a_failed_measurement_inside_the_budget_finishes_the_run_and_exits_1(self):
        """Sol's probe of 2026-12-16: the second `builder du` exited 42 after 0.23 s of a 30 s budget,
        and the run exited 0, so box-cleanup counted a success and spent the hour. Only the budget
        running out is forgiven; any other failed measurement lets the other phases finish, and the
        run exits 1."""
        out = self.run_cap(65.1 * GB, 97, removes=f"48:{GB}", expect_rc=1, DOCKER_CAP_BUDGET_SECONDS="30",
                           STUB_DU_FAIL_AT="2")
        self.assertEqual(self.prunes(), ["48h"])
        self.assertEqual(self.cap_passes(), [])
        self.assertIn("build cache size not read after the cache passes (docker builder du failed)", out)
        log = self.log.read_text()
        self.assertIn("image prune --force --filter until=24h", log)
        self.assertIn("volume prune --force", log)
        self.assertIn(f"docker-cap: reclaimed-bytes: {GB}\n", out)

    def test_the_bytes_freed_are_counted_by_phase(self):
        """`docker builder prune` ends with "Total:<tab>X", which the count did not read before
        2026-12-16; images and volumes end with "Total reclaimed space: X"."""
        out = self.run_cap(65.1 * GB, 97, removes=f"48:{10 * GB},24:{20 * GB}", STUB_IMAGES_FREED="3GB",
                           STUB_VOLUMES_FREED="2MB")
        self.assertIn(f"docker-cap: reclaimed-bytes: {30 * GB + 3 * GB + 2000000}\n", out)
        self.assertIn(f"docker-cap: reclaimed-by-phase: builder-cache={30 * GB} images={3 * GB} registry-images=0 "
                      "volumes=2000000\n", out)

    def test_a_failed_first_system_df_still_runs_the_24_hour_pass_and_exits_1(self):
        """Sol's probe of 2026-12-16: the first `docker system df` exited 42 after 0.32 s of a 30 s
        budget; the 24 h image pass and the volume pass ran, and the run exited 0. They still run,
        and the run exits 1."""
        out = self.run_cap(10 * GB, 97, expect_rc=1, DOCKER_CAP_BUDGET_SECONDS="30", STUB_SYSTEM_DF_FAIL="1")
        self.assertIn("untagged images: cannot read the reclaimable image total; running the 24 h pass only", out)
        log = self.log.read_text()
        self.assertIn("image prune --force --filter until=24h", log)
        self.assertIn("volume prune --force", log)
        self.assertIn("docker-cap: reclaimed-bytes: 0\n", out)

    def created(self, days):
        """`docker images`' CreatedAt for an image built DAYS ago."""
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")

    def test_an_unused_registry_image_past_the_age_is_removed_and_no_other(self):
        """A tag from a registry that no container uses and that was built over 7 days ago can be pulled
        again, so it goes; a tag a container uses (running or stopped), a local-only name and a younger
        tag stay."""
        images = {
            "ghcr.io/acme/old:1": ("sha256:" + "a" * 64, 10),  # removed
            "localhost:5000/cached:2": ("sha256:" + "f" * 64, 30),  # removed: localhost: names a registry
            "ghcr.io/acme/running:1": ("sha256:" + "b" * 64, 10),  # a running container's
            "gcr.io/proj/stopped:2": ("sha256:" + "e" * 64, 10),  # a stopped container's, by short id
            "evalimage:v3": ("sha256:" + "c" * 64, 40),  # local-only
            "localhost/podman-built:1": ("sha256:" + "9" * 64, 40),  # local-only: bare localhost
            "ghcr.io/acme/young:1": ("sha256:" + "d" * 64, 2),  # created 2 days ago
        }
        Path(f"{self.state}.images").write_text(
            "".join(f"{ref}|{image_id}|{self.created(days)}\n" for ref, (image_id, days) in images.items()))
        Path(f"{self.state}.containers").write_text("ghcr.io/acme/running:1\n" + "e" * 12 + "\n")
        Path(f"{self.state}.isize").write_text(f"{300 * GB}\n")
        out = self.run_cap(10 * GB, 97, STUB_RM_BYTES=str(7 * GB))
        removals = [line for line in self.log.read_text().splitlines() if line.startswith("image rm")]
        self.assertEqual(removals, ["image rm ghcr.io/acme/old:1 localhost:5000/cached:2"])
        self.assertIn("registry images: removed 2 of 2 tags from a registry that no container uses, created more "
                      f"than 7 days ago, freeing {14 * GB} bytes; kept 2 in use by a container, 2 with a local-only "
                      "name, 1 created in the last 7 days\n", out)
        self.assertIn(f"registry-images={14 * GB} ", out)
        self.assertIn(f"docker-cap: reclaimed-bytes: {14 * GB}\n", out)

    def test_an_unknown_argument_exits_2_and_does_nothing(self):
        """`docker-cap --help` started a real run on 2026-12-16."""
        result = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True,
                                env={**self.env, "STUB_PCT": "97"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("usage: docker-cap", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.log.exists() and self.log.read_text(), self.log)


if __name__ == "__main__":
    unittest.main()
