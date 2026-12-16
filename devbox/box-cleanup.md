# box-cleanup: seven cleaners, two passes, one timer each, one log

The seven disk cleaners run in two passes of one script, `devbox/box-cleanup`. Each pass has its
own systemd user unit and timer, so neither holds the other back:

| pass | unit and timer | when | steps |
| --- | --- | --- | --- |
| `caps` | `box-cleanup-caps` | every 15 minutes, up to a minute of random delay | `gocache-cap`, `nvme-cache-cap`, `docker-cap` (in the first pass of each UTC hour), `session-scratch-reap`, all at once |
| `daily` | `box-cleanup` | daily, at midnight in the box's time zone plus up to 10 minutes | `tmp-empty-prune`, `tmp-stale-reap`, `session-tmp-reap`, in this order |

Both timers catch up a run missed while the box was down. Both passes write the journal as
`box-cleanup` and append to one log.

**The caps pass keeps to its 15 minutes.** Its steps start together, each in a session of its own,
and each is killed, with whatever it left running, at the end of the pass's 14 minutes
(`PASS_SECONDS`): TERM, then KILL 10 s later. So the pass lasts as long as its longest step and no
step waits for another. `docker-cap` and the reaper also get 30 s less as their own budget
(`DOCKER_CAP_BUDGET_SECONDS`, `SESSION_SCRATCH_RUN_SECONDS`), at which each stops by itself and
keeps what it freed. `docker-cap` runs each `docker` call under what is left of its budget, so a
phase that would start after the budget does not start, and a phase still running at the budget
is stopped there. The reaper resumes where it stopped. `docker-cap` runs once per UTC hour: in the
first caps pass of the hour that reaches it, and again in each later pass of that hour until a run
of it works.

The steps delete in different places, so they can run at once: no two caps share a cache, the
reaper removes only dead sessions' directories, and `gocache-cap` and `nvme-cache-cap` take an
entry gone under them as gone. Each step's output goes to files of its own, and the script reads
those files and writes the journal, the state and the log only after every step has ended.
`docker-cap`'s prunes run in the Docker daemon, which takes neither the unit's `Nice=19` nor its
idle I/O class.

INFRA-993 folded the box's timers into about four
(dispatch://INFRA-993/ask/d44b73ba-3ac6-4307-9dd7-065cb035ec9b). These two timers, with
`unit-health-watch` and the distribution's `launchpadlib-cache-clean`, make four; the caps have a
timer of their own (see "Why two timers" below).

**This is a schedule and a log, not a new deletion policy.** Each cleaner runs as it stands,
with its own caps, ages, refusals and environment. What is new: when they run, that the run is
recorded, and that something speaks when the cleaning stops working.

## What each step does

| step | pass | reason and kept rules |
| --- | --- | --- |
| `tmp-empty-prune` | daily | walks temporary entries; empty `tmp*` entries older than two days in the big disk's TMPDIR |
| `tmp-stale-reap` | daily | walks the root-resident `/tmp`, with its own `TMP_REAP_RUN_SECONDS=1680` budget; never an entry a process holds (open file, cwd, exe, root, mapped file, command-line argument, `TMPDIR`), read by `devbox/proc-holds.sh` |
| `session-tmp-reap` | daily | costly TMPDIR census (409-828 s measured); still report only |
| `gocache-cap` | caps | every Go build cache at most three directories below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache` (Go's default included), and any other a running `go` command names in its `GOCACHE`, capped as one: entries unused for 3 h deleted past 25 GB in all, unused for 2 h past 50 GB, and, past 50 GB in a cache on a filesystem more than 90% used, unused for as little as 70 min (see "`gocache-cap` on a nearly full disk" below); never an entry the oldest running `go` command of any user that may use its cache may hold |
| `nvme-cache-cap` | caps | cheap usage checks; uv, cargo, Go module, Hugging Face, Playwright, mise, Puppeteer, pip and bun caches under their own caps; over a cap, a cache goes by a rename to a sibling, and only when no process holds it (`devbox/proc-holds.sh`) and none of its tool's reading commands runs |
| `docker-cap` | caps, once per UTC hour until a run works, with what is left of the pass as its budget | cheap filesystem check; acts only above `DOCKER_CAP_HIGH_PCT` (default 80%), keeping its own caps, ages and pull-in-flight refusal; removes a tag only when its repository names a registry host, its image holds a digest from that repository (pulled from or pushed to it), no container uses the image and it is over 7 days old, never a local build. The one risk left: a registry may have deleted a pulled image since, and then it cannot be pulled again |
| `session-scratch-reap` | caps, with what is left of the pass as its deadline | only scratch directories whose session is gone; never one a process of this user holds, nor one holding another user's entry. Every 15 minutes because daily it met a whole day of dead sessions at once and ran into the 30-minute limit (2026-11-18 to 11-20), where a run with little to remove takes 3-15 s |

The commands and environments are unchanged. A pass runs its steps every time its timer fires,
except that `docker-cap` runs only until a run of it works in that UTC hour and a budgeted step
with under 2 minutes left waits for the next pass. Each step keeps the `ConditionPath*` its own
unit had: a step whose target is not on this machine is recorded as `skipped`, with a reason and a
null exit, and keeps its failure streak and last exit. A failure is counted and the rest run: a
daily step killed at its 30 minutes, or a caps step killed at the end of the pass, counts as one.
When a caps step fails, the others still run to their end, and the pass then exits non-zero.

Each pass keeps its own state, so passes running at once never write over each other's:
`~/.local/state/box-cleanup/state.json` for the daily pass and `caps-state.json` beside it for the
caps pass. The state holds each step's failure streak, last exit and alert, the daily pass's
freed-nothing count, and when a run of `docker-cap` last worked. The state of a step the pass no
longer has is dropped at its next run, so its old failure streak holds back no alert.

## What one run records

A line per step and a summary line in the journal (`journalctl --user -t box-cleanup` for every
pass, or `-u` with one pass's unit), and one JSON object per run, naming its `pass`, appended to
`~/.local/state/box-cleanup/log.jsonl` with each step's `reclaimed` and `moved` bytes, seconds,
exit and `phases` (where the cleaner reports them), or its skip reason, and every watched
filesystem's free, total and floor. The caps pass's steps run at once, so what the filesystems did
can only be said for the whole pass: there a step's `moved` and `gained` are null, and the run's
`gained` is the pass's. Passes can end at once, so each appends its line under a lock on the log.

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
   once its steps have ended. The floors are `disk-fill-watch`'s own (`scripts/disk-fill-watch`,
   `FLOORS`): 18 GiB on `/`, 84 GB on `/mnt/nvme`, 20 GiB elsewhere, each held to a tenth of its
   own filesystem so a small partition is not floored at a size it never has. This check still
   runs when the caps are skipped.
2. **A cleaner has stopped working**: every pass, for its own steps. Per-step failure streaks
   count attempted runs only, clear on success, and speak at three failures.
3. **The cleaning freed nothing for three days**: the daily pass. It speaks at three eligible
   daily observations with no positive per-step space gains. Only attempted work contributes: a
   run with every selected step skipped does not increment the count or send that notice.
   Observations count once per UTC calendar day (`zero_checked_at` in state), not 86400 s apart,
   so the timer's up to ten minutes of jitter skips no day and a second run by hand the same day
   does not count again. A positive gain clears the streak. The caps pass frees nothing for days
   when that is right: caches under their caps, Docker under its mark, no session gone.

Both streak notices repeat only when their count doubles. `unit-health-watch` still reports
a unit whose runs fail or never end, using each timer's `max_run` in
`devbox/expected-timers.txt`, which is its unit's `TimeoutStartSec`.

## Running it by hand

```bash
box-cleanup --dry-run                         # the daily pass's steps, filesystems and floors; runs nothing
box-cleanup                                   # the daily pass now
box-cleanup --pass caps                       # the caps pass now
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
`<name>|<pass>|<paths>|<command>`), `BOX_CLEANUP_NOW` (the run's clock, in epoch seconds),
`BOX_CLEANUP_PASS_SECONDS` (`PASS_SECONDS`), and `BOX_CLEANUP_DF`, a command printing
`<mount> <avail> <total>` lines, so a test can hand it filesystems that are not this machine's.

## Why two timers

A disk that fills by hundreds of GB per hour cannot wait for midnight: the observed image growth
left only 1 h 37 min before its floor. Fifteen-minute cap checks fit several runs inside that
window. They do not override a cleaner's decision to do nothing. The temporary-file walks still run
once a day; in particular, the 409-828-second TMPDIR census is not repeated every quarter hour.

systemd starts no run of a unit while one is active, so with every cleaner in one unit a long one
holds back the rest. The daily walks take up to 28 minutes each, so they have a unit of their own,
and the caps pass kills each of its steps at the end of its own 14 minutes. Its timer, not a
minimum interval checked against each step's last success, says when a step runs; the one gate
left is `docker-cap`'s calendar hour. That makes two timers for the cleaners where INFRA-993 had
one, and four on the box, within the "about 4" Sami chose.

Each unit's `TimeoutStartSec` is the bound if every step ran to its own kill: 2 hours for the daily
pass (three steps, one after another, each killed at 30 minutes), and 20 minutes for the caps pass
(its steps at once, each killed at the end of its 14 minutes, KILL 10 s later, and what it left
running 10 s after that).

A cap running beside another step or the daily pass is safe. Each cap deletes only inside its own
caches, behind its own guards: no Go build cache entry a running `go` command may hold, and no
cache a process holds or one of its readers uses. Builds write those caches and lanes remove them
all the time, and `gocache-cap` and `nvme-cache-cap` take an entry gone under them as gone, not as
an error. The reaper removes a dead session's whole directory, a Go build cache inside it
included, while `gocache-cap` may be walking it; `gocache-cap` takes that cache as gone.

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
`go` command reaching the cache, that is every entry unused for 70 minutes. A running `go` command
that can reach the cache moves that line back by as long as it has run. The line is never closer
than 70 minutes: Go refreshes an entry's mtime only when it is over an hour old, so a build can be
using an entry whose mtime is up to an hour old. The run logs each filesystem's use and which floor
applied: 2 h, or the line in minutes. A cache whose filesystem `df` does not report keeps the 2 h
floor.

Each cache has its own line, drawn only where it is certain which caches a running `go` command
uses. A `go` command in the box's own mount namespace, with its environment and working directory
readable, uses the cache named by `GOCACHE` in its environment or, with none there, by the one
`GOCACHE` line of its go env file, and only when all of these hold:

- its executable is `<root>/bin/go` of a toolchain listed at the start of the pass (`/usr/local/go`,
  `/usr/lib/go*`, `~/sdk/*`, downloaded toolchains in the module caches, mise's Go installs;
  `GOCACHE_CAP_TOOLCHAINS`), and `GOROOT`, if set, is that root;
- that root's `go.env` is there, unchanged since the command started, and names no `GOCACHEPROG`;
- its go env file is unchanged since the command started, or was not there then, and has no
  `GOCACHEPROG` or `GOROOT` line, and `GOCACHEPROG` is not in its environment;
- the cache's path is absolute with no symlink in it.

Each config file is read once, and must have the same device, inode and mtime after the read as
before; one with a symlink in its path, a NUL or a carriage return counts as unreadable. An
environment record, a link target or a `ps` field that cannot be read whole (a newline in it, a pid
that is not a number) counts as unreadable too. A cache whose path, or real path, holds white space
or a control character is left alone, and a cache is checked to be one again just before its
entries go. Only files named as Go names its entries (`<2 hex>/<64 hex>-a` or `-d`) are deleted,
never through a symlink and never on another filesystem. Per-cache lines also need each cache's
entry storage to be its own: if an entry directory is a link or on another filesystem, a
filesystem is mounted at or in a cache, two caches' entry directories are one directory, an entry
is not a regular file, or a cache is on a filesystem other than ext2/3/4, XFS, Btrfs, tmpfs, ZFS
or F2FS (an overlay or a FUSE filesystem can show one file at two devices and inodes), every `go`
command holds every cache. A `go` command in an agent box or another container uses the caches
below the directories its mounts show it, and those in or under its overlay's layers, read from
its `/proc/<pid>/mountinfo`. A layer counts only when its path, as mountinfo shows it, is its own
real path in the cleaner's namespace, where the container runtime made the overlay: the kernel
keeps the directory a path named at the mount, so a link in it may name another directory now.
It is then placed on a filesystem by the cleaner's mount table. A layer that is relative, holds an
escaped character or a quote, is not its own real path, or cannot be placed means every cache.
Anything else is not worked out, and that command holds every cache, as every command did before.
A `go` command
that starts while the cleaner walks the caches needs nothing of this: what it writes is new, and an
entry it uses that is over an hour old gets a new mtime first, so all of it is newer than any line.

When the caches stay over the cap and a running `go` command's line kept entries the floors would
otherwise have deleted, the run names that command (pid, user, start time, working directory) and
the bytes it holds, the command holding most first. Stopping that workload frees them;
`gocache-cap` never deletes what a running build may still open. On 2026-12-16 at 05:28Z, with
`/mnt/scratch` 99% used, one `go test -timeout 0` started at 02:42Z held every trim back, and the
log gave only its pid and age.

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
