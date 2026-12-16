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
removes; it logs every prune so a test can assert which ones ran, and in which order, and counts its
`builder du` and `system df` calls. It also answers `ps -a`, `images` and `image rm` from files a
test writes beside its state: the containers' images, the tags, and the image size `system df`
reports. A `pgrep` stub says whether a `docker pull` runs.
"""

import os
import re
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "devbox" / "docker-cap"
GB = 1000000000


def iid(number):
    """The full image id the stub gives image NUMBER."""
    return f"sha256:{number:064x}"


def cid(name):
    """The full container id the stub gives container NAME, as `docker ps -aq --no-trunc` prints one."""
    return name.encode().hex().ljust(64, "0")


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
    sleep "${STUB_BUILDER_PRUNE_SECONDS:-${STUB_PRUNE_SECONDS:-0}}"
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
    echo $(($(cat "$STUB_STATE.df" 2>/dev/null || echo 0) + 1)) >"$STUB_STATE.df"
    # STUB_SYSTEM_DF_FAIL=1: it exits 42, as a daemon error would.
    if [[ "${STUB_SYSTEM_DF_FAIL:-}" == 1 ]]; then
        echo "stub docker: system df failed" >&2
        exit 42
    fi
    # With $STUB_STATE.sizes ("<image id>|<bytes>|<shared group>" lines), the image size is the bytes
    # of every image that still has a tag, and each shared group's bytes ($STUB_STATE.shared,
    # "<group>|<bytes>") once if any such image is in it; else the reclaimable size.
    size="${STUB_IMAGES_RECLAIMABLE:-0B}"
    if [[ -f "$STUB_STATE.sizes" ]]; then
        size="$(awk -F'|' -v images="$STUB_STATE.images" -v shared="$STUB_STATE.shared" '
            BEGIN {
                while ((getline line < images) > 0) { split(line, f, "|"); live[f[2]] = 1 }
                while ((getline line < shared) > 0) { split(line, f, "|"); group[f[1]] = f[2] }
            }
            ($1 in live) { total += $2; if ($3 != "") used[$3] = 1 }
            END { for (g in used) total += group[g]; printf "%.0fB\n", total }' "$STUB_STATE.sizes")"
    fi
    printf 'TYPE\tTOTAL\tACTIVE\tSIZE\tRECLAIMABLE\nImages\t5\t2\t%s\t%s (50%%)\n' \
        "$size" "${STUB_IMAGES_RECLAIMABLE:-0B}"
    ;;
"ps -aq")
    # Every container, running or stopped ($STUB_STATE.containers, "<container id>|<image id>").
    if [[ "${STUB_PS_FAIL:-}" == 1 ]]; then
        echo "stub docker: ps failed" >&2
        exit 42
    fi
    cut -d'|' -f1 "$STUB_STATE.containers" 2>/dev/null || true
    ;;
"container inspect" | "image inspect")
    # STUB_<KIND>_INSPECT_FAIL=1 refuses the call with a message; STUB_<KIND>_INSPECT_SILENT=N exits N
    # with no output; STUB_<KIND>_INSPECT_PARTIAL=1 answers for the first object, then exits 42.
    kind="${1^^}"
    fail="STUB_${kind}_INSPECT_FAIL" silent="STUB_${kind}_INSPECT_SILENT" partial="STUB_${kind}_INSPECT_PARTIAL"
    if [[ "${!fail:-}" == 1 ]]; then
        echo "Error response from daemon: permission denied" >&2
        exit 1
    fi
    [[ -z "${!silent:-}" ]] || exit "${!silent}"
    shift 4
    rc=0 n=0
    for object in "$@"; do
        n=$((n + 1))
        if [[ "${!partial:-}" == 1 && "$n" -gt 1 ]]; then exit 42; fi
        if [[ "$kind" == CONTAINER ]]; then
            # The container's id and image; STUB_CONTAINER_GONE names one removed since the listing.
            image="$(grep "^$object|" "$STUB_STATE.containers" | cut -d'|' -f2 || true)"
            if [[ -n "$image" && "$object" != "${STUB_CONTAINER_GONE:-}" ]]; then
                echo "$object $image"
            else
                echo "Error response from daemon: No such container: $object" >&2
                rc=1
            fi
        else
            # The image's id and RepoDigests ($STUB_STATE.digests, "<image id>|<repository>@sha256:...").
            printf '%s' "$object"
            { grep "^$object|" "$STUB_STATE.digests" 2>/dev/null || true; } | cut -d'|' -f2 | while read -r digest; do printf ' %s' "$digest"; done
            printf '\n'
        fi
    done
    exit "$rc"
    ;;
"images --no-trunc")
    # Every tag as "<repository>:<tag>|<image id>|<created>" ($STUB_STATE.images).
    if [[ "${STUB_IMAGES_FAIL:-}" == 1 ]]; then
        echo "stub docker: images failed" >&2
        exit 42
    fi
    cat "$STUB_STATE.images" 2>/dev/null || true
    ;;
"image rm")
    # A ref named in $STUB_STATE.rmerr ("<ref>|<message>") is refused with that message.
    printf '%s\n' "$*" >>"$STUB_LOG"
    shift 2
    rc=0
    for ref in "$@"; do
        sleep "${STUB_RM_SECONDS:-0}"
        message="$(grep -F "$ref|" "$STUB_STATE.rmerr" 2>/dev/null | cut -d'|' -f2- || true)"
        line="$(grep -F "$ref|" "$STUB_STATE.images" | head -1 || true)"
        if [[ -n "$message" ]]; then
            echo "$message" >&2
            rc=1
        elif [[ "$line" == "$ref|"* ]]; then
            image="$(cut -d'|' -f2 <<<"$line")"
            grep -vF "$ref|" "$STUB_STATE.images" >"$STUB_STATE.images.new" || true
            mv "$STUB_STATE.images.new" "$STUB_STATE.images"
            echo "Untagged: $ref"
            grep -qF "|$image|" "$STUB_STATE.images" || echo "Deleted: $image"
        else
            echo "Error response from daemon: No such image: $ref" >&2
            rc=1
        fi
    done
    exit "$rc"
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
        # pgrep answers "no docker pull is running" unless STUB_PULL is 1: the script skips every image
        # phase while one is, and on a host where a lane pulls an image beside the test the image
        # phases below never ran.
        pgrep = '#!/bin/bash\n[[ "${STUB_PULL:-}" == 1 ]]\n'
        for name, body in (("docker", DOCKER_STUB), ("df", DF_STUB), ("pgrep", pgrep)):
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
        Path(f"{self.state}.df").unlink(missing_ok=True)
        self.log.write_text("")
        result = subprocess.run(
            [str(SCRIPT)],
            capture_output=True,
            text=True,
            env={**self.env, "STUB_PCT": str(pct), "STUB_REMOVES": removes, **extra},
        )
        self.assertEqual(result.returncode, expect_rc, result.stdout + result.stderr)
        return result.stdout

    def calls(self, kind):
        """How many times the run asked for `docker builder du` ("du") or `docker system df` ("df")."""
        counter = Path(f"{self.state}.{kind}")
        return int(counter.read_text()) if counter.exists() else 0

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

    def test_every_phase_is_stopped_at_its_bound_and_the_run_ends_within_the_budget(self):
        """Sol's probe of 2026-12-16: with DOCKER_CAP_BUDGET_SECONDS=1 a 2 s builder prune used
        the budget up, a 2 s volume prune still ran, and the step ended after 4.23 s. Each phase now
        has its own share of the budget, so a prune that would take 30 s is stopped at its phase's
        bound and the next phase still starts: the untagged images get 3 s of 9, the volumes 2 s of
        the 6 left, the build cache the rest."""
        started = time.monotonic()
        out = self.run_cap(65.1 * GB, 97, removes=f"48:{GB}", DOCKER_CAP_BUDGET_SECONDS="9",
                           STUB_PRUNE_SECONDS="30")
        took = time.monotonic() - started
        self.assertLess(took, 12, out)
        self.assertEqual(self.log.read_text().splitlines(), [
            "image prune --force --filter until=24h", "volume prune --force",
            "builder prune --force --all --filter until=48h"])
        for phase in ("images", "volumes", "builder-cache"):
            self.assertRegex(out, rf"docker-cap: {phase}: \d+s of its [1-9]\d*s bound, freed 0 bytes\n")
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

    def registry(self, images, containers=(), shared=None, refused=None):
        """The stub's tags, containers, digests and sizes. Each image is (ref, image number, age in days,
        digest, bytes, shared group): digest True holds one from the ref's own repository, a string one
        from that repository instead, False none. CONTAINERS are (container id, image number); SHARED
        maps a group to the bytes its images share; REFUSED maps a ref to the error `image rm` gives."""
        lines, digests, sizes, seen = [], [], [], set()
        for ref, number, days, digest, size, group in images:
            image = iid(number)
            lines.append(f"{ref}|{image}|{self.created(days)}\n")
            if digest:
                repo = digest if isinstance(digest, str) else ref.rsplit(":", 1)[0]
                digests.append(f"{image}|{repo}@sha256:{'0' * 64}\n")
            if image not in seen:
                seen.add(image)
                sizes.append(f"{image}|{size}|{group}\n")
        Path(f"{self.state}.images").write_text("".join(lines))
        Path(f"{self.state}.digests").write_text("".join(digests))
        Path(f"{self.state}.sizes").write_text("".join(sizes))
        Path(f"{self.state}.containers").write_text("".join(f"{cid(c)}|{iid(n)}\n" for c, n in containers))
        Path(f"{self.state}.shared").write_text("".join(f"{g}|{b}\n" for g, b in (shared or {}).items()))
        Path(f"{self.state}.rmerr").write_text("".join(f"{r}|{m}\n" for r, m in (refused or {}).items()))

    def run_full(self, expect_rc=0, **extra):
        self.state.write_text(f"{10 * GB}\n")
        Path(f"{self.state}.du").unlink(missing_ok=True)
        Path(f"{self.state}.df").unlink(missing_ok=True)
        self.log.write_text("")
        result = subprocess.run([str(SCRIPT)], capture_output=True, text=True,
                                env={**self.env, "STUB_PCT": "97", "STUB_REMOVES": "", **extra})
        self.assertEqual(result.returncode, expect_rc, result.stdout + result.stderr)
        return result

    def removals(self):
        return [line for line in self.log.read_text().splitlines() if line.startswith("image rm")]

    def test_a_build_cache_that_frees_nothing_slowly_leaves_the_registry_rule_its_time(self):
        """The caps pass of 2026-12-16 12:00Z: the build cache passes, each `builder prune` about 40 s
        and freeing nothing, ran first and spent the step's budget, and the registry rule never
        started. It now runs first, within its own bound, and the build cache gets what is left."""
        self.registry([("ghcr.io/acme/old:1", 1, 10, True, 5 * GB, ""), ("ghcr.io/acme/old2:1", 2, 10, True, 4 * GB, "")])
        self.state.write_text(f"{int(65.1 * GB)}\n")
        self.log.write_text("")
        started = time.monotonic()
        result = subprocess.run([str(SCRIPT)], capture_output=True, text=True, env={
            **self.env, "STUB_PCT": "97", "STUB_REMOVES": "", "DOCKER_CAP_BUDGET_SECONDS": "12",
            "STUB_BUILDER_PRUNE_SECONDS": "30"})
        took = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(took, 15, result.stdout)
        self.assertEqual(self.removals(), ["image rm ghcr.io/acme/old:1 ghcr.io/acme/old2:1"])
        self.assertEqual(self.builder_prunes(), ["builder prune --force --all --filter until=48h"])
        self.assertIn("ran out at docker builder prune --force --all --filter until=48h; stopped there",
                      result.stderr)
        self.assertRegex(result.stdout, rf"docker-cap: registry-images: \d+s of its \d+s bound, freed {9 * GB} bytes\n")
        self.assertRegex(result.stdout, r"docker-cap: builder-cache: \d+s of its \d+s bound, freed 0 bytes\n")
        self.assertRegex(result.stdout, r"docker-cap: seconds-by-phase: builder-cache=\d+ images=\d+ "
                                        r"registry-images=\d+ volumes=\d+\n")
        self.assertIn(f"docker-cap: reclaimed-bytes: {9 * GB}\n", result.stdout)

    def test_an_age_that_frees_nothing_ends_the_age_passes(self):
        """Each age pass is a `builder prune` of about 40 s; once one frees nothing the cap pass, which
        reaches every age, runs next, and the cache that did not change is not measured again."""
        out = self.run_cap(65.1 * GB, 97, removes=f"24:{20 * GB}")
        self.assertEqual(self.prunes(), ["48h"])
        self.assertEqual(len(self.cap_passes()), 1, self.builder_prunes())
        self.assertIn("build cache: records unused for 48h freed nothing; skipping the younger ages", out)
        # The first reading, and the one that says how much of what is left could still go.
        self.assertEqual(self.calls("du"), 2)

    def test_between_the_two_caps_an_age_that_frees_nothing_does_not_end_the_age_passes(self):
        """The age passes read 50GB as Docker prints sizes, 50e9 bytes; --max-used-space reads it as
        53.7e9. A 52 GB cache is over the first and under the second, so the cap pass would remove
        nothing, and the younger ages still run after a 48h pass that freed nothing."""
        out = self.run_cap(52 * GB, 97, removes=f"24:{3 * GB}")
        self.assertEqual(self.prunes(), ["48h", "24h"])
        self.assertEqual(self.cap_passes(), [])
        self.assertEqual(self.cache(), 49 * GB)
        self.assertNotIn("skipping the younger ages", out)

    def test_an_image_pass_that_frees_nothing_does_not_read_the_total_again(self):
        """A `docker system df` took about a minute on sami-devbox, and the untagged passes cannot
        lower a reclaimable total that tagged images hold, so they ran all four ages and read it after
        each one for nothing."""
        out = self.run_cap(10 * GB, 97, STUB_IMAGES_RECLAIMABLE="300GB")
        self.assertEqual([l.split("until=")[1] for l in self.log.read_text().splitlines() if l.startswith("image prune")],
                         ["24h", "12h", "6h", "2h"])
        self.assertEqual(self.calls("df"), 1)
        self.assertIn("reclaimable images are now 300 GB, cap 100GB", out)

    def test_the_untagged_passes_read_the_total_the_registry_rule_left(self):
        self.registry([("ghcr.io/acme/old:1", 1, 10, True, 5 * GB, "")])
        out = self.run_full().stdout
        self.assertEqual(self.removals(), ["image rm ghcr.io/acme/old:1"])
        # Before and after the removals; the untagged passes use the second.
        self.assertEqual(self.calls("df"), 2)
        self.assertIn("reclaimable images are 0 GB, at or under 100GB: untagged images older than 24 h", out)

    def test_every_docker_call_logs_its_seconds(self):
        out = self.run_cap(65.1 * GB, 97, removes=f"48:{20 * GB}")
        for call in ("builder du", "builder prune --force --all --filter until=48h", "system df",
                     "image prune --force --filter until=24h", "volume prune --force"):
            self.assertRegex(out, rf"docker-cap: \d+s for docker {re.escape(call)}\n")

    def test_a_pull_in_flight_skips_both_image_phases_only(self):
        self.registry([("ghcr.io/acme/old:1", 1, 10, True, 5 * GB, "")])
        out = self.run_full(STUB_PULL="1").stdout
        self.assertEqual(self.removals(), [])
        self.assertNotIn("image prune", self.log.read_text())
        self.assertIn("volume prune --force", self.log.read_text())
        for phase in ("registry-images", "images"):
            self.assertIn(f"a docker pull is in flight: skipping the {phase} phase this run", out)

    def test_an_unused_pulled_registry_image_past_the_age_is_removed_and_no_other(self):
        self.registry([
            ("ghcr.io/acme/old:1", 1, 10, True, 5 * GB, ""),  # removed
            ("localhost:5000/cached:2", 2, 30, True, 9 * GB, ""),  # removed: localhost: names a registry
            ("ghcr.io/acme/running:1", 3, 10, True, GB, ""),  # a running container's
            ("ghcr.io/acme/running:alias", 3, 10, True, GB, ""),  # another tag of that image
            ("gcr.io/proj/stopped:2", 4, 10, True, GB, ""),  # a stopped container's
            ("ghcr.io/acme/by-digest:1", 5, 10, True, GB, ""),  # a container made from its digest
            ("evalimage:v3", 6, 40, False, GB, ""),  # local-only
            ("localhost/podman-built:1", 7, 40, False, GB, ""),  # local-only: bare localhost
            ("ghcr.io/acme/young:1", 8, 2, True, GB, ""),  # built 2 days ago
            ("ghcr.io/acme/never-pushed:1", 9, 10, False, GB, ""),  # a local build with a registry's name
            ("ghcr.io/acme/retagged:1", 10, 10, "ghcr.io/other/base", GB, ""),  # pulled under another name
        ], containers=[("c1", 3), ("c2", 4), ("c3", 5)])
        out = self.run_full().stdout
        self.assertEqual(self.removals(), ["image rm ghcr.io/acme/old:1 localhost:5000/cached:2"])
        self.assertIn("registry images: removed 2 of 2 tags pulled from or pushed to their registry that no container "
                      f"uses, created more than 7 days ago, freeing {14 * GB} bytes; kept 4 in use by a container, 2 "
                      "with a local-only name, 1 created in the last 7 days, 2 with no digest from their repository; 0 "
                      "gone already, 0 refused\n", out)
        self.assertIn(f"registry-images={14 * GB} ", out)
        self.assertIn(f"docker-cap: reclaimed-bytes: {14 * GB}\n", out)

    def test_bytes_images_share_count_once_the_last_of_them_goes(self):
        # 1 GB each of their own; "base" (4 GB) goes with both of its images, "common" (5 GB) stays with
        # the image in use: 1 + 1 + 4 + 1 GB.
        self.registry([
            ("ghcr.io/acme/a:1", 1, 10, True, GB, "base"),
            ("ghcr.io/acme/b:1", 2, 10, True, GB, "base"),
            ("ghcr.io/acme/h:1", 3, 10, True, GB, "common"),
            ("ghcr.io/acme/kept:1", 4, 10, True, GB, "common"),
        ], containers=[("c1", 4)], shared={"base": 4 * GB, "common": 5 * GB})
        out = self.run_full().stdout
        self.assertIn(f"removed 3 of 3 tags pulled from or pushed to their registry that no container uses, created "
                      f"more than 7 days ago, freeing {7 * GB} bytes", out)

    def test_a_tag_docker_refuses_is_said_and_only_a_container_taking_it_is_forgiven(self):
        taken = ('Error response from daemon: conflict: unable to remove repository reference "ghcr.io/acme/taken:1" '
                 "(must force) - container 4d1e is using its referenced image 0002")
        locked = 'Error response from daemon: unable to remove "ghcr.io/acme/locked:1": permission denied'
        images = [("ghcr.io/acme/old:1", 1, 10, True, GB, ""), ("ghcr.io/acme/taken:1", 2, 10, True, GB, ""),
                  ("ghcr.io/acme/locked:1", 3, 10, True, GB, "")]
        for refused, rc, tail in (({"ghcr.io/acme/taken:1": taken}, 0, "0 refused"),
                                  ({"ghcr.io/acme/taken:1": taken, "ghcr.io/acme/locked:1": locked}, 1, "1 refused")):
            with self.subTest(refused=sorted(refused)):
                self.registry(images, refused=refused)
                result = self.run_full(expect_rc=rc)
                self.assertIn(f"registry images: kept ghcr.io/acme/taken:1, which a container took since the listing: "
                              f"{taken}\n", result.stdout)
                self.assertIn("kept 1 in use by a container", result.stdout)
                self.assertIn(tail + "\n", result.stdout)
                if rc:
                    self.assertIn(f"docker-cap: could not remove ghcr.io/acme/locked:1: {locked}\n", result.stderr)
        # A conflict over the image's child images is not a container taking it: a refusal like any other.
        child = ('Error response from daemon: conflict: unable to remove repository reference "ghcr.io/acme/old:1" '
                 "(must force) - image has dependent child images")
        self.registry(images, refused={"ghcr.io/acme/old:1": child})
        result = self.run_full(expect_rc=1)
        self.assertIn(f"docker-cap: could not remove ghcr.io/acme/old:1: {child}\n", result.stderr)
        self.assertNotIn("kept ghcr.io/acme/old:1", result.stdout)

    def test_a_listing_it_cannot_read_removes_nothing(self):
        # Two containers, one of them using an image with two tags, and two images to judge, so a read
        # cut short after its first object is a read of part of them.
        self.registry([("ghcr.io/acme/old:1", 1, 10, True, GB, ""), ("ghcr.io/acme/old2:1", 2, 10, True, GB, ""),
                       ("ghcr.io/acme/used:1", 3, 10, True, GB, ""), ("ghcr.io/acme/used:alias", 3, 10, True, GB, "")],
                      containers=[("c1", 4), ("c2", 3)])
        for failing, value in (("STUB_PS_FAIL", "1"), ("STUB_CONTAINER_INSPECT_FAIL", "1"), ("STUB_IMAGES_FAIL", "1"),
                               ("STUB_IMAGE_INSPECT_FAIL", "1"), ("STUB_CONTAINER_INSPECT_SILENT", "42"),
                               ("STUB_CONTAINER_INSPECT_PARTIAL", "1"), ("STUB_IMAGE_INSPECT_SILENT", "42"),
                               ("STUB_IMAGE_INSPECT_PARTIAL", "1")):
            with self.subTest(failing=failing):
                result = self.run_full(expect_rc=1, **{failing: value})
                self.assertEqual(self.removals(), [])
                self.assertIn("the registry rule removed nothing, and the run exits 1", result.stderr)

    def test_a_container_gone_since_the_listing_holds_nothing(self):
        # docker says "No such container" for it, which accounts for it: its image may go.
        self.registry([("ghcr.io/acme/old:1", 1, 10, True, GB, ""), ("ghcr.io/acme/kept:1", 2, 10, True, GB, "")],
                      containers=[("gone", 1), ("here", 2)])
        result = self.run_full(STUB_CONTAINER_GONE=cid("gone"))
        self.assertEqual(self.removals(), ["image rm ghcr.io/acme/old:1"])
        self.assertIn("kept 1 in use by a container", result.stdout)

    def test_judging_thousands_of_tags_stops_at_the_registry_rule_bound(self):
        """Sol's probe of 2026-12-16: 4,000 tags and a 2 s budget took 29 s, all of it judging the tags
        one `date` at a time, and every later phase was skipped. The bound holds inside that loop."""
        self.registry([(f"ghcr.io/acme/t{i:05d}:1", 1000 + i, 10, True, GB, "") for i in range(20000)])
        started = time.monotonic()
        result = self.run_full(DOCKER_CAP_BUDGET_SECONDS="2")
        took = time.monotonic() - started
        self.assertLess(took, 10, result.stdout)
        self.assertEqual(self.removals(), [])
        self.assertIn("ran out while judging the tags; the registry rule removed nothing\n", result.stdout)

    def test_tags_go_twenty_a_call(self):
        self.registry([(f"ghcr.io/acme/n{i:02d}:1", 100 + i, 10, True, GB, "") for i in range(25)])
        out = self.run_full().stdout
        self.assertEqual([len(line.split()) - 2 for line in self.removals()], [20, 5])
        self.assertIn(f"removed 25 of 25 tags pulled from or pushed to their registry that no container uses, created "
                      f"more than 7 days ago, freeing {25 * GB} bytes", out)

    def test_a_budget_that_runs_out_mid_removal_counts_what_went(self):
        # The registry rule's bound is 4/9 of a 14 s budget, 6 s, and it keeps half of that to
        # measure, so the removals get about 3 s at 1 s a tag.
        self.registry([(f"ghcr.io/acme/slow{i}:1", 200 + i, 10, True, GB, "") for i in range(6)])
        out = self.run_full(DOCKER_CAP_BUDGET_SECONDS="14", STUB_RM_SECONDS="1").stdout
        went = re.search(r"registry images: removed (\d) of 6 tags .* freeing (\d+) bytes", out)
        if went is None:
            self.fail(out)
        self.assertIn(int(went.group(1)), range(1, 6), out)
        self.assertEqual(int(went.group(2)), int(went.group(1)) * GB, out)
        self.assertIn("ran out during the registry rule; stopping here and keeping what was freed", out)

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
