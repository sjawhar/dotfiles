# Cleaning the dev box's disks

Two timers clean this box's disks: `box-cleanup.timer`, which runs the daily temporary-file sweeps
below, and `cache-reap.timer`, which removes build caches nothing can use every hour. `devbox/session-scratch-reap`
removes the session directories no process holds when an agent runs it by hand
(`devbox/session-scratch-reap.md`).

## The daily sweeps (`box-cleanup.timer`)

`devbox/box-cleanup` runs three cleaners once a day, at midnight in the box's time zone plus up
to 10 minutes, one after another. The timer catches up a run missed while the box was down.

| step | what it removes |
| --- | --- |
| `tmp-empty-prune` | empty `tmp*` entries at the top of the big disk's `TMPDIR`, unchanged for two days |
| `tmp-stale-reap` | stale top-level entries of the root-resident `/tmp`, within its own `TMP_REAP_RUN_SECONDS=1680` budget; never an entry a process holds (open file, cwd, exe, root, mapped file, command-line argument, `TMPDIR`), read by `devbox/proc-holds.sh` (`devbox/tmp-stale-reap.md`) |
| `session-tmp-reap` | nothing: `devbox/session-scratch-reap --tmp` reports what it would remove from the hand-made working directories (`devbox/session-scratch-reap.md`) |

Each step is killed at 30 minutes. A step whose paths are not on this machine is recorded as
`skipped`. A step that fails is counted and the rest run; the run then exits non-zero.

### What one run records

A line per step and a summary line in the journal (`journalctl --user -t box-cleanup`), and one
JSON object per run appended to `~/.local/state/box-cleanup/log.jsonl`, with each step's
`reclaimed` and `moved` bytes, seconds and exit, or its skip reason, and each watched
filesystem's free and total bytes.

**`reclaimed` is what the cleaner itself says it removed**, read from a `reclaimed-bytes: N` line
in its output. A cleaner that prints no such line is reported as not having said, and its step adds
nothing to the run's total. **`moved` is what that filesystem did while the step ran**: every
session writes to these disks, so it can read negative, and it is never attributed to the step.

The state, `~/.local/state/box-cleanup/state.json`, holds each step's failure streak, last exit and
alert, and the freed-nothing count. The state of a step the script no longer has is dropped at the
next run.

### When it speaks

**Where notices go.** The daily sweeps post in Slack's `#fleet-alerts` through
`scripts/fleet-alert`, as program `box-cleanup`: dispatch://INFRA-7300's approved R2 has alerts
reach each fan through Slack, and no alert route names a fan's role. The alert sink posts a notice
as `agent-infra alert from <program>: <message>`, once per key and UTC day.
`superfans/alert-areas.yaml` in theorem-labs/agent-infra gives each program its fan: the box's
owner, the cloud fan, whose area is the infrastructure that agents run on, VMs among them, and which
holds the reset of the dev box (dispatch://INFRA-7300/spec, approved at version 13).

The route is the helper's default: the alert sink's topic, published as the account the sink lets
publish, the two values theorem-labs/agent-infra's `omp-session-sql/failed.sh` names, so a box
posts with nothing installed. `FLEET_ALERT_TOPIC` and `FLEET_ALERT_PUBLISHER` override them for
another deployment. The helper counts each notice it could not post in its user's refusal log,
`~/.local/state/fleet-alert/refusals.log` (one line each: when, the program, the key and why), and
its `NOT POSTED` line names the count.

Until this change the daily sweeps sent over Envoy to `notifications.role.lead-box-health`, the
role of a standing lead that ended (dispatch://INFRA-2397), which no session held, and then to a
fixed session that had ended: the hub answered the one 202 and the other 404, so their notices
reached nobody.

In `#fleet-alerts` (above), as program `box-cleanup`, through `scripts/fleet-alert` beside it with
the message on its stdin, under the key `box-cleanup/<host>/step-<step>` for a cleaner that has
stopped working (each such step's, joined with `+`, when several are said at once) or
`box-cleanup/<host>/freed-nothing` for the cleaning that freed nothing. What came of a notice is
said, and is one of two:

- **Posted**: Pub/Sub took it (the helper exited 0): `told #fleet-alerts: <message>`.
- **COULD NOT POST**: it was not posted (no access token, a refused publish, or the helper cut off
  after 120 s), said as `COULD NOT POST to #fleet-alerts: fleet-alert exited <n>: <its last stderr
  line>: <message>`. When the helper itself refused (no route, no token, a refused publish), that
  line names the count in its refusal log (above); a helper cut off by the timeout counts nothing.

It speaks:

1. **A cleaner has stopped working**: a step has failed three attempted runs in a row.
2. **The cleaning freed nothing for three days**: three daily observations in a row in which the
   cleaners reported removing nothing. A run whose steps were all skipped, or none of which
   reported, does not count. Observations count once per UTC day, so the timer's jitter skips no
   day and a second run by hand the same day does not count again.

Both notices repeat only when their count doubles. A notice that could not be posted does not count
as said, so the next run that qualifies says it again. `unit-health-watch`
reports a run that fails or never ends, using the timer's `max_run` in
`devbox/expected-timers.txt`, which is the unit's `TimeoutStartSec` (2 h).

### Running it by hand

```bash
box-cleanup --dry-run                      # the steps and the filesystems; runs nothing
box-cleanup                                # the sweeps now
box-cleanup --only tmp-stale-reap          # one cleaner, repeatable, still logged
box-cleanup --no-alert                     # run and log, post nothing
box-cleanup --report                       # the state and the last five runs
```

For a test against a scratch tree: `BOX_CLEANUP_STATE` (the state file), `BOX_CLEANUP_LOG`,
`BOX_CLEANUP_STEP_TIMEOUT`, `BOX_CLEANUP_STEPS` (stand-in step lines, `<name>|<paths>|<command>`),
`BOX_CLEANUP_NOW` (the run's clock, in epoch seconds) and `BOX_CLEANUP_DF`, a command printing
`<mount> <avail> <total>` lines. `scripts/fleet-alert` reads its own: `FLEET_ALERT_TOPIC`,
`FLEET_ALERT_PUBLISHER` and `FLEET_ALERT_REFUSALS` (a refusal log in place of its default).

### Updating a dev box

`scripts/dotfiles-sync`, which moves a dev box's `~/.dotfiles` onto main, and
`scripts/dotfiles-publish`, which runs its tools step, run `installers/expected-timers.sh` after
every update. It arms every timer `devbox/expected-timers.txt` names, and disarms every timer still
linked, however the link is written, to a unit file the repository no longer has, so an update that
adds or deletes a timer takes effect without running `devbox/install.sh` again. Nothing arms the
removed `box-cleanup-caps.timer` again.

## Build caches every hour (`cache-reap.timer`)

`devbox/cache-reap` removes a Bazel output base whose workspace is gone, once no Bazel command holds its
lock, and a CodeGraph index nothing wrote or read for 3 days (7 days of no writes where the disk records no
reads, as the noatime big disk does). On 2 January 2027 the big disk fell to 109 GB free while such indexes
held 1,297 GB. It prints each removal and the free space before and after to the journal
(`journalctl --user -u cache-reap`), and fails with UNKNOWN when it finds no cache at all.
`devbox/cache-reap --dry-run` prints what it would remove.
