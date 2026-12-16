# box-cleanup: seven cleaners, one schedule, one log, two alerts

The seven disk cleaners share one timer and one log
(dispatch://INFRA-993/ask/d44b73ba-3ac6-4307-9dd7-065cb035ec9b). The timer fires every
15 minutes, with up to a minute of random delay. Costly sweeps remain daily; cheap cache caps
check their own usage thresholds at the start of every pass, and again every 15 minutes while a
pass lasts.

**This is one schedule and one log, not a new deletion policy.** Each cleaner runs as it stands,
with its own caps, ages, refusals and environment. What is new: when they run, that the run is
recorded, and that something speaks when the cleaning stops working.

## What it runs, in order

| step | minimum interval | reason and kept rules |
| --- | --- | --- |
| `tmp-empty-prune` | 86400 s (daily) | walks temporary entries; empty `tmp*` entries older than two days in the big disk's TMPDIR |
| `tmp-stale-reap` | 86400 s (daily) | walks the root-resident `/tmp`, with its own `TMP_REAP_RUN_SECONDS=1680` budget; never an entry a process holds (open file, cwd, exe, root, mapped file, command-line argument, `TMPDIR`), read by `devbox/proc-holds.sh` |
| `session-scratch-reap` | 0 s (every pass) | only scratch directories whose session is gone, with its own `SESSION_SCRATCH_RUN_SECONDS=1500` deadline; never one a process of this user holds, nor one holding another user's entry. Every pass because daily it met a whole day of dead sessions at once and ran into the 30-minute limit (2026-11-18 to 11-20), where a pass with little to remove takes 3-15 s |
| `session-tmp-reap` | 86400 s (daily) | costly TMPDIR census (409-828 s measured); still report only |
| `gocache-cap` | 0 s (every pass) | every Go build cache at most three directories below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache` (Go's default included), and any other a running `go` command names in its `GOCACHE`, capped as one: entries unused for 3 h deleted past 25 GB in all, unused for 2 h past 50 GB, never one the oldest running `go` command of any user may hold |
| `nvme-cache-cap` | 0 s (every pass) | cheap usage checks; uv, cargo, Go module, Hugging Face, Playwright, mise, Puppeteer, pip and bun caches under their own caps; over a cap, a cache goes by a rename to a sibling, and only when no process holds it (`devbox/proc-holds.sh`) and none of its tool's reading commands runs |
| `docker-cap` | 3600 s (hourly), killed at 2 h | cheap filesystem check; acts only above `DOCKER_CAP_HIGH_PCT` (default 80%), keeping its own caps, ages and pull-in-flight refusal |

The commands and environments are unchanged. The steps run in this order, except that
`gocache-cap` and `nvme-cache-cap` run first, and again alongside a long step (see "The cache
caps through a long pass" below). Each step keeps the `ConditionPath*` its own unit had.
Missing targets and minimum intervals that have not elapsed are recorded as `skipped`, with a
reason and a null exit. Neither changes its failure streak, last exit or last successful run. A
failure or 30-minute timeout is counted and the rest run.

`step_last_success` in `~/.local/state/box-cleanup/state.json` records each successful
completion in epoch seconds. A daily step is due on the first pass at least 86400 seconds
after that completion. Missing success state makes it due, including the first pass after
installing interval tracking. A failed attempt does not postpone a retry. `--only` selects
steps but does not bypass their intervals. The state of a step the script no longer has is
dropped at the next run, so its old failure streak holds back no alert.

## What one run records

A line per step and a summary line in the journal
(`journalctl --user -u box-cleanup.service`), and one JSON object per run appended to
`~/.local/state/box-cleanup/log.jsonl` with each step's `reclaimed` and `moved` bytes, seconds
and exit, or its skip reason, and every watched filesystem's free, total and floor. A cache cap
that ran beside another step also names that step in `alongside`.

**`reclaimed` is what the cleaner itself says it removed**, read from a `reclaimed-bytes: N`
line in its own output. A cleaner that prints no such line is reported as not having said, and
its step contributes nothing to the run's total: the total names the steps that did not report
rather than filling them in.

**`moved` is what that filesystem did while the step ran**, which is a different thing and is
labelled as one. Eighty sessions write to these disks throughout, so it can read negative, and
the log prints it as it is. **It is never attributed to the step.** On 2026-11-06 it was: the
run credited `session-tmp-reap`, which is report-only and deletes nothing, with freeing 192.9
GB, and charged `docker-cap`, which had just removed 28 images, with −40.5 GB. A df delta on a
shared mount bills every lane's writes to whoever reads the clock twice.

A cleaner that reports must report **zero when it did not delete**. In report-only mode its
candidate total is what *would* go, and a caller counting that publishes a deletion that never
happened.

The filesystems are found from the cleaners' own paths and keyed by device — on sami-devbox
`/home`, `/mnt/nvme` and `/var/lib/docker` are one disk, and 216 agentbox loop mounts are not
the cleaners' business.

## When it speaks, and when it does not

Two alerts, over Envoy, to `notifications.role.lead-box-health`, falling back to the SRE's
session when nobody holds the role — the route `unit-health-watch`, `load-swap-watch` and
`disk-fill-watch` use. Never to a person's email, never to Slack.

1. **A filesystem is under its floor after the run.** The floors are `disk-fill-watch`'s own
   (`scripts/disk-fill-watch`, `FLOORS`): 18 GiB on `/`, 84 GB on `/mnt/nvme`, 20 GiB elsewhere,
   each held to a tenth of its own filesystem so a small partition is not floored at a size it
   never has. This check still runs when some or all cleaners are skipped; the log says which
   ones were not due or had no target on this machine.
2. **Cleaning has stopped working.** Per-step failure streaks count attempted runs only, clear
   on success, and speak at three failures. Otherwise the freed-nothing rule speaks at three
   eligible daily observations with no positive per-step space gains. Only attempted work
   contributes: a pass with every selected step skipped does not increment the count or send
   that notice. `zero_checked_at` in state keeps observations at least 86400 seconds apart,
   including mixed passes and repeated `--only` passes. A positive gain on any pass clears
   the zero-gain streak, even if other steps were skipped or the net change was negative.

Both streak notices repeat only when their count doubles. `unit-health-watch` still reports
a unit whose runs fail or never end, using the unchanged `max_run=4h` in
`devbox/expected-timers.txt`.

## Running it by hand

```bash
box-cleanup --dry-run            # due/skipped steps and reasons, filesystems and floors; runs nothing
box-cleanup                      # due work on this pass
box-cleanup --only docker-cap    # select one cleaner, repeatable, still logged
box-cleanup --no-alert           # run and log, send nothing
box-cleanup --report             # the state and the last five runs
```

The seven scripts are untouched and still runnable on their own
(`devbox/docker-cap`, `devbox/gocache-cap`, …), which is what to reach for when a disk needs
clearing now rather than waiting for its next due pass.

## Overrides, for a test against a scratch tree

`BOX_CLEANUP_STATE`, `BOX_CLEANUP_LOG`, `BOX_CLEANUP_ENVOY_URL`, `BOX_CLEANUP_STEP_TIMEOUT`,
`BOX_CLEANUP_DF`, a command printing `<mount> <avail> <total>` lines, so a test can hand it
filesystems that are not this machine's, and `BOX_CLEANUP_CAP_EVERY`, the seconds between the
cache caps' runs alongside a long step (900 by default), so a test need not wait 15 minutes.

## Why one frequent schedule

A disk that fills by hundreds of GB per hour cannot wait for midnight: the observed image
growth left only 1 h 37 min before its floor. Fifteen-minute cap checks fit several passes
inside that window without adding a timer. They do not override a cleaner's decision to do
nothing. The temporary-file walks still run no more often than daily; in particular, the
409-828-second TMPDIR census is not repeated every quarter hour. The session-scratch reaper
runs every pass: it walks only the directories whose session is gone.

The service runs one pass at a time, with its existing 4-hour timeout: systemd does not start
another copy while one is active. A slow pass therefore delays the next pass, but not the cache
caps, which run alongside its long steps (next section).

## The cache caps through a long pass

On 2026-12-16 the pass that started at 03:30Z ran over an hour, and `gocache-cap` did not run
from 03:37Z to 04:29Z while `/mnt/scratch` filled. The other steps of a pass can take up to
28 minutes each (the daily walks) or 2 hours (`docker-cap`).

So `gocache-cap` and `nvme-cache-cap` run first in each pass. While any other step runs, they
run again whenever 15 minutes (`BOX_CLEANUP_CAP_EVERY`) have passed since they last started,
alongside that step. Only the caps that ran at the start of the pass run again, so a cap skipped
for a missing path is logged once. Running the caps only between steps would still leave them
idle for as long as the longest step, up to 2 hours.

A cap running beside another step is safe. Each cap deletes only inside its own caches, behind
its own guards: no Go build cache entry a running `go` command may hold, and no cache a process
holds or one of its readers uses. Builds write those caches and lanes remove them on every pass
already, and a cap takes an entry or a cache that vanishes under it as gone, not as an error.
The one other step that deletes there is `session-scratch-reap`, which removes a dead session's
whole directory, a cache inside it included. `session-scratch-reap` also runs every pass, but it
is a reaper with a 25-minute deadline, not a cap, so it keeps its place in the order.

Each such run is a journal line of its own, such as `gocache-cap (alongside docker-cap): removed
…`, and an entry of its own in the run's JSON object, with `"alongside": "docker-cap"`. The step
it ran beside says how many times the caps ran. That step's `moved` figure includes what the
caps freed meanwhile, as any df delta on a shared disk does. A cap run that starts just before
the long step ends lengthens the pass by that cap's own run, but not the step's `seconds` or its
`step_last_success`: the step records the second it ended itself, so its interval is not pushed
later by a cap that was still running.
