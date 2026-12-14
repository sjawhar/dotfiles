# codegraph-watchdog

Stops CodeGraph CLI runs that run too long, tells the calling omp session why, and flushes the
write-ahead log that a stopped write leaves behind.

## Why it exists

- **Stopping.** CodeGraph calls on sami-devbox could run for hours, and the CodeGraph plugin had
  no deadline, so an agent's turn waited until a person pressed Escape
  ([INFRA-7470](https://dispatch.tail12ec1c.ts.net/issues/INFRA-7470)). It ran by hand from
  `~/.local/share/codegraph-watchdog/` from 2026-12-02 until it moved here. The plugin
  (`@bopstack/pi-codegraph`) now has deadlines of its own, 10 minutes for a read and 30 for a
  write; this half stays for omp processes that loaded the plugin before them.
- **Flushing.** On 2026-12-04 this watch stopped a `sync` of `~/src/legion` at its 30-minute
  limit. CodeGraph installs no SIGTERM or SIGINT handler for `sync`, `index` or `init`, so the
  process ended at the signal and left its log, `codegraph.db-wal`, at 456 GB. Each later process
  that opened the database had to read the whole log before its first query, ran out its own
  limit doing so, and was stopped in turn, so the next one started again: every CodeGraph call on
  that checkout stalled until 2026-12-14. The plugin's own deadline, Escape and a crash end a write
  the same way.

## What it does

Every 20 seconds it lists the CodeGraph CLI processes (`node …/lib/dist/bin/codegraph.js <action>`
from the mise install).

1. For each write run (`sync`, `index`, `init`) it records the databases the run has open
   (`codegraph.db` among `/proc/<pid>/fd`), with their device and inode, read through the
   descriptor. A run in an agent box can name a path that is another file on the host; the inode
   tells them apart, and such a path is skipped and logged.
2. A run under omp past its limit (600 s for a read, 1800 s for a write) gets SIGTERM, then
   SIGKILL after 15 s, through a pidfd after its start time and executable are checked. The
   session hears it over Envoy when its id is unambiguous.
3. When a recorded write run has ended, for whatever reason, and no other write run holds its
   database, and the log is over 4 MiB, a child process at idle IO priority (`ionice -c3 nice -n19`)
   runs `PRAGMA wal_checkpoint(TRUNCATE)` on the database, waiting up to 60 s on other connections'
   locks. A busy result is tried again on the next pass. Read runs are not waited for: in the
   failure above they were the ones stuck reading the log, and SQLite's locks keep a checkpoint
   safe beside them.

A run shorter than one poll is not seen; the next write on that database flushes its log.

## Files

- Log: `~/.local/state/codegraph-watchdog/log.jsonl`, one line per stop (`stop`) and per flush
  (`flush`: `checkpoint` with SQLite's `busy`, `frames`, `checkpointed`, the log's size before and
  after and the seconds taken; or `skipped` with the reason). The service's journal has the same
  lines.
- Databases still to flush: `~/.local/state/codegraph-watchdog/pending.json`, so a restart of the
  service does not forget them.

## Use

```
codegraph-watchdog --checkpoint <path>/.codegraph/codegraph.db   # the flush alone, as the watch runs it
CGW_MATCH=<checkout> CGW_WRITE_LIMIT=60 CGW_POLL=5 CGW_LOG=<file> CGW_PENDING=<file> codegraph-watchdog
                                                                  # a test instance for one checkout
```

The script's docstring lists every variable. `scripts/tests/test_codegraph_watchdog.py` holds the
rules; its fixture leaves a log the way a stopped write does and checks that the log is there first.

## Arm, and turn off

`devbox/install.sh` arms it (`arm_user_service devbox codegraph-watchdog`). Turn it off with
`systemctl --user disable --now codegraph-watchdog.service`; the installer then leaves it alone
(`user_unit_stopped_on_purpose` in `installers/lib.sh`).
