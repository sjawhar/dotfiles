# box-cleanup: seven cleaners, four passes, one timer each, one log

The seven disk cleaners run in four passes of one script, `devbox/box-cleanup`. Each pass has its
own systemd user unit and timer, which alone say when it runs:

| pass | unit and timer | when | steps |
| --- | --- | --- | --- |
| `daily` | `box-cleanup` | daily, at midnight in the box's time zone plus up to 10 minutes | `tmp-empty-prune`, `tmp-stale-reap`, `session-tmp-reap` |
| `hourly` | `box-cleanup-hourly` | hourly | `docker-cap` |
| `reap` | `box-cleanup-reap` | every 15 minutes | `session-scratch-reap` |
| `caps` | `box-cleanup-caps` | every 15 minutes | `gocache-cap`, `nvme-cache-cap` |

The 15-minute and hourly timers have up to a minute of random delay. Every timer catches up a run
missed while the box was down. All four passes write the journal as `box-cleanup` and append to
one log.

INFRA-993 folded the seven cleaners' timers into one
(dispatch://INFRA-993/ask/d44b73ba-3ac6-4307-9dd7-065cb035ec9b). Since 2026-12-16 each cadence has
its own timer, so that no long cleaner can hold back another (see "Why one timer per cadence"
below).

**This is a schedule and a log, not a new deletion policy.** Each cleaner runs as it stands,
with its own caps, ages, refusals and environment. What is new: when they run, that the run is
recorded, and that something speaks when the cleaning stops working.

## What each step does

| step | pass | reason and kept rules |
| --- | --- | --- |
| `tmp-empty-prune` | daily | walks temporary entries; empty `tmp*` entries older than two days in the big disk's TMPDIR |
| `tmp-stale-reap` | daily | walks the root-resident `/tmp`, with its own `TMP_REAP_RUN_SECONDS=1680` budget; never an entry a process holds (open file, cwd, exe, root, mapped file, command-line argument, `TMPDIR`), read by `devbox/proc-holds.sh` |
| `session-tmp-reap` | daily | costly TMPDIR census (409-828 s measured); still report only |
| `docker-cap` | hourly, killed at 2 h | cheap filesystem check; acts only above `DOCKER_CAP_HIGH_PCT` (default 80%), keeping its own caps, ages and pull-in-flight refusal |
| `session-scratch-reap` | reap, every 15 minutes | only scratch directories whose session is gone, with its own `SESSION_SCRATCH_RUN_SECONDS=1500` deadline; never one a process of this user holds, nor one holding another user's entry. Every 15 minutes because daily it met a whole day of dead sessions at once and ran into the 30-minute limit (2026-11-18 to 11-20), where a run with little to remove takes 3-15 s |
| `gocache-cap` | caps, every 15 minutes | every Go build cache at most three directories below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache` (Go's default included), and any other a running `go` command names in its `GOCACHE`, capped as one: entries unused for 3 h deleted past 25 GB in all, unused for 2 h past 50 GB, and, past 50 GB in a cache on a filesystem more than 90% used, unused for as little as 70 min (see "`gocache-cap` on a nearly full disk" below); never one the oldest running `go` command of any user may hold |
| `nvme-cache-cap` | caps, every 15 minutes | cheap usage checks; uv, cargo, Go module, Hugging Face, Playwright, mise, Puppeteer, pip and bun caches under their own caps; over a cap, a cache goes by a rename to a sibling, and only when no process holds it (`devbox/proc-holds.sh`) and none of its tool's reading commands runs |

The commands and environments are unchanged. A pass runs its steps in this order, every time its
timer fires; the script checks no interval. Each step keeps the `ConditionPath*` its own unit had:
a step whose target is not on this machine is recorded as `skipped`, with a reason and a null exit,
and keeps its failure streak and last exit. A failure or 30-minute timeout is counted and the rest
run.

Each pass keeps its own state, so passes running at once never write over each other's:
`~/.local/state/box-cleanup/state.json` for the daily pass, and `hourly-state.json`,
`reap-state.json` and `caps-state.json` beside it. The state holds each step's failure streak, last
exit and alert, and the daily pass's freed-nothing count. The state of a step the pass no longer
has is dropped at its next run, so its old failure streak holds back no alert.

## What one run records

A line per step and a summary line in the journal (`journalctl --user -t box-cleanup` for every
pass, or `-u` with one pass's unit), and one JSON object per run, naming its `pass`, appended to
`~/.local/state/box-cleanup/log.jsonl` with each step's `reclaimed` and `moved` bytes, seconds
and exit, or its skip reason, and every watched filesystem's free, total and floor. Passes can end
at once, so each appends its line under a lock on the log.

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

Over Envoy, to `notifications.role.lead-box-health`, falling back to the SRE's session when
nobody holds the role — the route `unit-health-watch`, `load-swap-watch` and `disk-fill-watch`
use. Never to a person's email, never to Slack. Each rule is judged by one pass:

1. **A filesystem is under its floor after the run**: the caps pass, which runs every 15 minutes,
   after the caps. The floors are `disk-fill-watch`'s own (`scripts/disk-fill-watch`, `FLOORS`):
   18 GiB on `/`, 84 GB on `/mnt/nvme`, 20 GiB elsewhere, each held to a tenth of its own
   filesystem so a small partition is not floored at a size it never has. This check still runs
   when the caps are skipped.
2. **A cleaner has stopped working**: every pass, for its own steps. Per-step failure streaks
   count attempted runs only, clear on success, and speak at three failures.
3. **The cleaning freed nothing for three days**: the daily pass. It speaks at three eligible
   daily observations with no positive per-step space gains. Only attempted work contributes: a
   run with every selected step skipped does not increment the count or send that notice.
   Observations count once per UTC calendar day (`zero_checked_at` in state), not 86400 s apart,
   so the timer's up to ten minutes of jitter skips no day and a second run by hand the same day
   does not count again. A positive gain clears the streak. The other passes free nothing for
   days when that is right: caches under their caps, Docker under its mark, no session gone.

Both streak notices repeat only when their count doubles. `unit-health-watch` still reports
a unit whose runs fail or never end, using each timer's `max_run` in
`devbox/expected-timers.txt`, which is its unit's `TimeoutStartSec`.

## Running it by hand

```bash
box-cleanup --dry-run                         # the daily pass's steps, filesystems and floors; runs nothing
box-cleanup                                   # the daily pass now
box-cleanup --pass caps                       # gocache-cap and nvme-cache-cap now; also hourly or reap
box-cleanup --pass caps --only gocache-cap    # one cleaner of the pass, repeatable, still logged
box-cleanup --no-alert                        # run and log, send nothing
box-cleanup --report                          # the pass's state and the last five runs of any pass
```

The seven scripts are untouched and still runnable on their own
(`devbox/docker-cap`, `devbox/gocache-cap`, …), which is what to reach for when a disk needs
clearing now rather than waiting for its next run.

## Overrides, for a test against a scratch tree

`BOX_CLEANUP_STATE` (the state file of the pass that runs), `BOX_CLEANUP_LOG`,
`BOX_CLEANUP_ENVOY_URL`, `BOX_CLEANUP_STEP_TIMEOUT`, `BOX_CLEANUP_STEPS` (stand-in step lines,
`<name>|<pass>|<paths>|<command>`), and `BOX_CLEANUP_DF`, a command printing
`<mount> <avail> <total>` lines, so a test can hand it filesystems that are not this machine's.

## Why one timer per cadence

A disk that fills by hundreds of GB per hour cannot wait for midnight: the observed image growth
left only 1 h 37 min before its floor. Fifteen-minute cap checks fit several runs inside that
window. They do not override a cleaner's decision to do nothing. The temporary-file walks still run
once a day; in particular, the 409-828-second TMPDIR census is not repeated every quarter hour.

systemd starts no run of a unit while one is active. With every cleaner in one unit, a long one
held back the rest: on 2026-12-16 the pass that started at 03:30Z ran over an hour, and
`gocache-cap` did not run from 03:37Z to 04:29Z while `/mnt/scratch` filled. The daily walks take
up to 28 minutes each and `docker-cap` up to 2 hours. A timer per cadence is the standard way to
keep a 15-minute job running beside hourly and daily ones, and it replaces the minimum intervals
the script used to check against each step's last success, which were a second scheduler. The
reaper has a unit of its own rather than the caps': its 25-minute deadline would hold the caps
back, as `docker-cap`'s 2 hours would hold it. This changes INFRA-993's one timer to four, with
one script and one log.

Each unit's `TimeoutStartSec` fits its steps: 2 hours for the daily pass (three steps, each killed
at 30 minutes), 2 h 15 min for the hourly pass, 45 minutes for the reaper and 75 minutes for the
caps.

A cap running beside another pass is safe. Each cap deletes only inside its own caches, behind its
own guards: no Go build cache entry a running `go` command may hold, and no cache a process holds
or one of its readers uses. Builds write those caches and lanes remove them all the time. The one
other step that deletes there is `session-scratch-reap`, which removes a dead session's whole
directory, a cache inside it included; `gocache-cap` takes a cache gone under it as gone, not as an
error.

## Updating a dev box

`scripts/dotfiles-sync`, which moves a dev box's `~/.dotfiles` onto main, and
`scripts/dotfiles-publish`, which runs its tools step, run `installers/expected-timers.sh` on a dev
box after every update: it reloads the user manager and arms every timer
`devbox/expected-timers.txt` names. An update that adds a pass or changes a timer therefore takes
effect without running `devbox/install.sh` again.

## `gocache-cap` on a nearly full disk

Past its 50 GB cap, `gocache-cap` deletes entries unused for 2 h. If the caches are still over
the cap after that, it asks `df` how full each cache's filesystem is. In each cache on a
filesystem more than 90% used (`GOCACHE_LOW_USED_PCT`; Datadog's disk alert fires at 90% used),
it then deletes every entry that no running `go` command may hold, whatever its age. With no
`go` command running, that is every entry unused for 70 minutes. A running `go` command moves
that line back by as long as it has run. The line is never closer than 70 minutes: Go refreshes
an entry's mtime only when it is over an hour old, so a build can be using an entry whose mtime
is up to an hour old. The run logs each filesystem's use and which floor applied: 2 h, or the
line in minutes. A cache whose filesystem `df` does not report keeps the 2 h floor.

Why: on 2026-12-16, `/mnt/scratch` on sami-devbox, a disk of about 20 TB, fell from 990 to
416 GiB free overnight, about 98% used. The shared Go build cache `/mnt/scratch/sami/gocache`
held 392 GiB at 04:14Z, and every entry in it had been used within 6 hours: 180 GiB 1-6 h
earlier and 149 GiB within the hour. `gocache-cap` deleted 25.5 GB at 03:23Z and 17.7 GB at
03:37Z and still could not reach its cap, because that night's builds kept about 330 GiB used
within 2 hours. At 03:18:54Z that day Sami wrote in #fleet-alerts: "Can we please stop deferring
cleanup on the devbox? It’s kind of a joke. We are obviously not actively using all of that disk
space, but nobody is willing to cleanup files that nobody else is claiming". Go rebuilds any
entry it cannot find in its cache, so a deleted entry costs only the time to rebuild it. The
line the running builds draw still keeps a build from losing an entry it has already looked up,
which is how `go clean -cache` broke builds on 2026-11-15 and 11-16 (dispatch://INFRA-3905).
