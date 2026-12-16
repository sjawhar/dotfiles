# box-cleanup: eight cleaners, one schedule, one log, two alerts

The eight disk cleaners share one timer and one log
(dispatch://INFRA-993/ask/d44b73ba-3ac6-4307-9dd7-065cb035ec9b). The timer fires every
15 minutes, with up to a minute of random delay. Costly sweeps remain daily; cheap cache caps
check their own usage thresholds on every pass.

**This is one schedule and one log, not a new deletion policy.** Each cleaner runs as it stands,
with its own caps, ages, refusals and environment. What is new: when they run, that the run is
recorded, and that something speaks when the cleaning stops working. One cleaner never had a
timer of its own: `devbox-reclaim`, added on 2026-12-16, whose rule is in its script and below.

## What it runs, in order

| step | minimum interval | reason and kept rules |
| --- | --- | --- |
| `tmp-empty-prune` | 86400 s (daily) | walks temporary entries; empty `tmp*` entries older than two days in the big disk's TMPDIR |
| `tmp-stale-reap` | 86400 s (daily) | walks the root-resident `/tmp`, with its own `TMP_REAP_RUN_SECONDS=1680` budget; never an entry a process holds (open file, cwd, exe, root, mapped file, command-line argument, `TMPDIR`), read by `devbox/proc-holds.sh` |
| `session-scratch-reap` | 0 s (every pass) | only scratch directories whose session is gone, with its own `SESSION_SCRATCH_RUN_SECONDS=1500` deadline; never one a process of this user holds, nor one holding another user's entry. Every pass because daily it met a whole day of dead sessions at once and ran into the 30-minute limit (2026-11-18 to 11-20), where a pass with little to remove takes 3-15 s |
| `session-tmp-reap` | 86400 s (daily) | costly TMPDIR census (409-828 s measured); still report only |
| `gocache-cap` | 0 s (every pass) | every Go build cache at most three directories below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache` (Go's default included), and any other a running `go` command names in its `GOCACHE`, capped as one: entries unused for 3 h deleted past 25 GB in all, unused for 2 h past 50 GB, never one the oldest running `go` command of any user may hold |
| `nvme-cache-cap` | 0 s (every pass) | cheap usage checks; uv, cargo, Go module, Hugging Face, Playwright, mise, Puppeteer, pip and bun caches under their own caps; over a cap, a cache goes by a rename to a sibling, and only when no process holds it (`devbox/proc-holds.sh`) and none of its tool's reading commands runs |
| `devbox-reclaim` | 86400 s (daily) | the top-level folders of this user's workspace roots on the big disks (worktrees, `~/src` entries, caches, session temp dirs, test data) that nothing holds, no live Envoy session stands in and nothing changed in for 48 hours, git work no remote has saved first; its own `DEVBOX_RECLAIM_RUN_SECONDS=1500` deadline. [Below](#the-stale-folder-step-devbox-reclaim) |
| `docker-cap` | 3600 s (hourly), killed at 2 h | cheap filesystem check; acts only above `DOCKER_CAP_HIGH_PCT` (default 80%), keeping its own caps, ages and pull-in-flight refusal |

The existing step order, commands and environments are unchanged. Each step keeps the
`ConditionPath*` its own unit had. Missing targets and minimum intervals that have not elapsed
are recorded as `skipped`, with a reason and a null exit. Neither changes its failure streak,
last exit or last successful run. A failure or 30-minute timeout is counted and the rest run.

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
and exit, or its skip reason, and every watched filesystem's free, total and floor.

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

The eight scripts are still runnable on their own (`devbox/docker-cap`, `devbox/gocache-cap`, …),
which is what to reach for when a disk needs clearing now rather than waiting for its next due
pass. `devbox/devbox-reclaim` deletes only with `--apply`; without it, it says what would go.

## Overrides, for a test against a scratch tree

`BOX_CLEANUP_STATE`, `BOX_CLEANUP_LOG`, `BOX_CLEANUP_ENVOY_URL`, `BOX_CLEANUP_STEP_TIMEOUT`, and
`BOX_CLEANUP_DF`, a command printing `<mount> <avail> <total>` lines, so a test can hand it
filesystems that are not this machine's.

## The stale-folder step (`devbox-reclaim`)

Sami, on 2026-12-16 in #fleet-alerts, at 03:18Z: "Can we please stop deferring cleanup on the
devbox? It's kind of a joke. We are obviously not actively using all of that disk space, but
nobody is willing to cleanup files that nobody else is claiming". At 03:20Z he declined to choose
the folders: "This is not for me to decide. […] i don't care about any particular folder on the
box, its your workspace". His owner proxy and the SRE agent agreed the rule below that night, and
the proxy's sweep of that night is this script's first form.

**What it judges.** Each child of: `/mnt/scratch`, `/mnt/scratch/<user>`, `/mnt/nvme`,
`/mnt/nvme/<user>`, the `session-tmp` directory under either user directory,
`/mnt/nvme/<user>/worktrees`, `/mnt/scratch/tmp` and `/mnt/scratch/var-tmp` (without their hidden
entries and the sockets and private trees of systemd, snap, tmux, ssh, dbus and gpg), `~/src`,
`~/src/.workspaces/*`, `~/src/*/.worktrees` and `~/.cache`. Never Docker's, containerd's, sysbox's
or agentbox's trees, the home tree on the NVMe disk, or `reclaimed-git`. A child that is itself one
of these roots is judged child by child.

**It deletes an entry only when every one of these holds**, and a check that cannot read its
answer keeps the entry, logged as UNKNOWN:

- it is a plain directory or file, and it and everything in it is this user's;
- nothing in it, itself included, changed (mtime or ctime) in the last 48 hours;
- no process holds it, in any mount namespace: no cwd, root or exe, open file, mapped file, bound
  unix socket, command-line argument, or `TMPDIR` or `AGENT_SESSION_SCRATCH` at or under it;
- no mount in any namespace has its source or its mountpoint at or under it (a container's bind
  mount, a filesystem mounted inside it), and no swap file or loop device's backing file is in it;
- it is not, and does not contain, the directory of a live Envoy session on this machine
  (`envoy ps --json --local --sub-agents`), or a Legion daemon's state directory or config checkout
  (`~/.local/state/legion/legions.json`, the paths the disk-hygiene skill's check-in protects); a
  list that cannot be read deletes nothing and fails the step;
- it holds no git store whose linked worktree outside it stays.

It runs as this user, like every step here, so another user's process (a container's included)
shows it only its mount table and its command line. A container's bind mount keeps its source; the
owner gate and the age window cover the rest, as in `tmp-stale-reap`.

**Git work is saved before the entry goes**, in `/mnt/nvme/<user>/reclaimed-git`: a
self-contained `git bundle --all` of each store with commits no remote has (of a linked worktree
whose store lives elsewhere, only the commits no branch or remote holds), and a tar of the modified
and untracked files, not the ignored ones. A save that fails, a jj-only repository, or over 2 GiB of
uncommitted files keeps the entry. Restore with `git clone <bundle>` and `tar -xzf <tar>`. Nothing
prunes `reclaimed-git`.

**Pacing.** The scan walks four entries at a time. Deleting goes one entry at a time, after a fresh
look at the processes and the sessions and a second look at what changed since the scan, and stops
while the IO pressure (`full avg10`) is over 20 or once the run's 1500-second deadline passes. An
entry is renamed to a `.devbox-reclaim-removing.*` sibling first, so it vanishes whole, and what a
cut removal leaves the next run removes. It reports `reclaimed-bytes: N`, the allocated size of
what it deleted, and 0 when it deleted nothing. Every entry's verdict goes to
`~/.local/state/devbox-reclaim/<stamp>.tsv`; the newest 30 are kept.

Docker is not its business: `docker-cap` owns Docker's pruning.

## Why one frequent schedule

A disk that fills by hundreds of GB per hour cannot wait for midnight: the observed image
growth left only 1 h 37 min before its floor. Fifteen-minute cap checks fit several passes
inside that window without adding a timer. They do not override a cleaner's decision to do
nothing. The temporary-file walks still run no more often than daily; in particular, the
409-828-second TMPDIR census is not repeated every quarter hour. The session-scratch reaper
runs every pass: it walks only the directories whose session is gone.

The service remains a single sequential run with its existing 4-hour timeout. systemd does
not start another copy while it is active, so a slow daily pass can delay the next cap check.
