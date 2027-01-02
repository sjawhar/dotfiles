# unit-health-watch

Says when a timer-driven systemd unit on this box stops doing its job: its runs do not
complete, they are killed at their time limit, its timer stopped firing, or one run never ends.
It discovers user timers and also checks system timers named in the expected list. It only reports;
it restarts nothing and changes no unit.

Armed by `devbox/install.sh` as the `unit-health-watch` user timer
(`devbox/unit-health-watch.{service,timer}`), every 5 minutes.

```sh
unit-health-watch --report                          # every timer's reading now
unit-health-watch --report --at 2026-11-02T11:00Z   # the hour that ended then, from the journal
unit-health-watch --report --json
unit-health-watch --dry-run --print-alert           # decide and print; post nothing, write no state
```

The JSON report includes `user_scope.status` and `user_scope.error`, even when a failed read
prevents the watch from listing any user units.

## The incident it is built from

From 2026-11-01 16:00Z to 2026-11-02 13:49Z, systemd killed runs of
`envoy-role-holder-watch` at the unit's 25 s `TimeoutStartSec` while its timer fired every 30
seconds (fixed in dotfiles 2ec571e6 and f7359dd7): between 26% and 98% of each hour's runs, and
from 2026-11-02 10:00Z to 13:00Z not one run completed. Nobody saw it: the only witness was the
journal of the unit that had gone quiet. A role-holder alert came 7.5 hours late and a lane
stayed down for 37 minutes. The same unit's healthy hour, 2026-11-01 13:00Z, holds 119 runs
started and 119 completed.

`unit-health-watch --report --at 2026-11-02T11:00Z` reads the 10:00Z hour from this box's journal:

```
service                               every window start  done  kill  fail  run  ...  verdict
envoy-role-holder-watch.service         30s  60min   118     0   115     2    1  ...  NO RUN COMPLETED; RUNS KILLED AT THE TIME LIMIT
```

(The 118th run started at 10:59:51Z and was killed after the hour closed, so it reads as still
running. By systemd's timestamps of the kill, the hour holds 116 killed runs and 2 that failed on
their exit code.)

On 2026-12-20 a condition on a root cleanup service, since removed, skipped its runs for 19 hours
without an alert, even after the hold was ready to be removed. The system timer still fired, and
skipped jobs produced no start or failure for the old checks to count.

On 2026-12-21 at 13:21Z, empty user-manager reads made the watch report three enabled user
timers missing and clear an unrelated open service incident. The reads had failed under load.

## What one run does

1. **The list comes from the timers**: `systemctl --user list-timers --all`, plus every enabled
   timer unit file (which catches an enabled timer that was stopped or never loaded). The expected
   list adds its named system timers.
2. **The period comes from the timer**: `OnUnitActiveSec` or `OnUnitInactiveSec`, or the shortest
   gap between three elapses of `OnCalendar` (`systemd-analyze calendar --iterations=3`). A failed
   calendar calculation is UNKNOWN and does not clear an open condition. A timer with only
   `OnActiveSec`, `OnBootSec` or `OnStartupSec` fires once; it is listed and not judged.
3. **The counts come from systemd's own records about the unit**, never from what the unit prints.
   User-manager records have `USER_UNIT=`; expected system timers use the system journal's
   `UNIT=` records. Failed or malformed journal reads make that scope UNKNOWN and preserve its
   incidents and run-time cache. An empty read is accepted when no service start or failed condition
   is known in the window, and no timer fired except while its service was already active before
   the window. Runs are grouped by invocation id; a skipped job can retain an older id:

   | Count | journal record |
   | --- | --- |
   | started | `Starting X...` |
   | completed | `Finished X.` (`JOB_RESULT=done`) of a oneshot; any other type once it ended without a failure |
   | killed at the time limit | `Failed with result 'timeout'.` (`UNIT_RESULT=timeout`) |
   | failed otherwise | `Failed with result 'R'.` for any other R, or a failed start job |
   | still running | started, no outcome yet |

4. **The window** is the last hour (`--window`), or two periods and the timer's
   `RandomizedDelaySec` + `AccuracySec` when that is longer, so an hourly or daily unit always
   has a run inside it. A `max_run=` on the unit's line (below) widens it to one full run plus a
   period, so a unit whose owner says a run may take that long is not read as NO RUN COMPLETED
   while a run is legitimately still inside its `max_run` (box-cleanup, `max_run=4h`, caught 17.6 min in).

## The four conditions judged from a discovered user unit

Each is judged on its own, opens and clears on its own, and is said once.

- **NO RUN COMPLETED**: at least one run ended in the window and none completed, whatever the
  failure was: killed, exit code, signal.
- **RUNS KILLED AT THE TIME LIMIT**: more than 25% of the runs that ended were killed at the
  limit (`--killed-share`), and at least 2 (`--min-killed`). This is the one that carries the
  incident: `envoy-role-holder-watch` completed a few runs in most of its bad hours (36 of 102 at
  18Z, 22 of 113 at 00Z), so "none completed" held only at 06Z and 10Z-12Z on 2026-11-02, while
  the killed share was over 25% in every hour from 2026-11-01 16Z to 2026-11-02 13Z (26% to 98%).
  It also speaks before the hour is gone: at a 30 s period, all-killed crosses 25% of the window
  after about 15 minutes. One run in four killed is a unit whose limit no longer fits the box.
  It clears at half the bar (`--clear-factor`), so it never flaps on 25%.
- **TIMER STOPPED FIRING**: an enabled timer that is not active, or an active one that has not
  fired for two periods + its slack + 2 min while its service is not running. For
  `OnUnitInactiveSec` the clock starts when the service last went inactive. A disabled timer that
  is stopped is someone's choice and is not reported. A dead timer is the same silence as a unit
  that never completes, and leaves nothing in the journal to count.
- **RUN NEVER ENDS**: one run has lasted longer than its limit. The floor is two periods + slack
  + 2 min, and at least 15 min (`--stuck-after`). When twice the p99 of the unit's own completed
  runs of the last two days is longer, that is the limit. For a oneshot the limit is never past
  `TimeoutStartSec` + `TimeoutStopSec`, even below the floor: by then systemd itself should have
  ended the run. The p99 is at most the longest completed run, so the raise never passes twice
  the longest. An `active (exited)` service has no running main process and is not judged stuck. A run
  that never ends holds the unit, so its timer cannot start the next one.

  Why the p99: replayed over this box's user journal (2026-11-01 10:50Z to 11-03 03:46Z, 41 h),
  the floor opened this 13 times, and every one of those runs ended by itself: transcript-import
  (every 10 min, floor 22 min) ran 32-45 min, omp-transcript-offload (15 min, 33 min) 36-40 min,
  a repository mirror (5 min, 15 min) 20-41 min, agent-files-archive (20 min, 43 min) 69 and 88 min.
  Twice the p95 left 12 of them: taken from the runs before each one, as the watch must, the
  p95 was 8-19 min. Twice the p99 leaves 5, each a run past twice the p99 of that unit's runs
  before it: the mirror's first long runs, agent-files-archive's first two, one offload run.
  Tried as well, replayed the same way: max(2 x p95, 1.25 x the longest) left 6; twice the
  longest left 4, but one long outlier would then hide a hang for two days. The history is read
  only for a unit already running past the earliest its limit can be, in one `journalctl` read
  of the last two days (45,000 records, 1-5 s here), and kept for an hour in the state file
  (`run_times`). Only a oneshot's `Finished` ends a run, so other service types keep the floor,
  and their `TimeoutStartSec` bounds only their start (infra977-trial-feed: `Type=simple`, 2 min,
  runs for hours).

  A unit may be given its own limit instead, with `max_run=` on its line in the expected list
  below. That replaces everything here, including `TimeoutStartSec` + `TimeoutStopSec`: it is
  the owner's own statement of how long a run may take. `agent-files-archive` is the first one
  (`max_run=3h`): it fires 20 min after each run ends and normally takes 5-7 min, but after
  the reset of 2026-11-04 one run took 47 min, because the shared request budget of its
  tracker client sleeps while every lane re-downloads at once, and this watch opened RUN NEVER
  ENDS at 43 min on a run that was working.

## The timers that must be there: devbox/expected-timers.txt

The four conditions above are judged from a unit, so a timer that is simply **gone** is
invisible to all of them.

The expected list, `devbox/expected-timers.txt` (`--expected`), holds timers this box must have:
one name per line, a `#` owner comment, and optional `owner=`, `max_run=`, `scope=system`, and `skip_ok=yes`
fields. The default scope is user; `scope=system` reads the system manager and system journal
with `sudo -n`. A failed or empty user-manager read, or a `show` response missing a requested
unit or a required judgment field, makes user timer readings **UNKNOWN**; it opens and clears
no user incidents. A failed system read similarly freezes system incidents without preventing
user findings. Four conditions come from the list, each said once and cleared on its own:

- **EXPECTED TIMER MISSING**: the appropriate manager has no such timer (`LoadState=not-found`), or
  it is masked. Nothing starts its service and nothing else would ever say so.
- **EXPECTED TIMER NOT ENABLED**: the unit file is there but it is not enabled, so the next
  reset of the box loses it, even if it happens to be running now.
- **EXPECTED TIMER HAS NOT RUN**: it is enabled and has not fired for more than three of its
  own periods. Three, not the two of TIMER STOPPED FIRING, because this is the coarse net for
  a timer that came back wrong, not the fine one for a timer that stops.
- **NO RUN COMPLETED IN 3 PERIODS**: an enabled, periodic expected timer has no completed run in
  three periods plus its `max_run` (zero when not specified). Failures do not count as completions.
  A condition skip counts only when that timer has `skip_ok=yes`, for example the distribution's
  cache cleaner, which skips when there is no cache to clean. The notice gives the newest skip
  condition or failure; if no skip line is present, `ConditionResult=no` and its timestamp can
  supply the reason. This condition is also judged for a service with an `OnFailure=` handler,
  because a skipped job does not start that handler.
  The window starts no earlier than the timer's activation, or its first observation when
  activation is unavailable; the watch remembers that observation in its state. It waits for
  the full window, and gives a first running service its `max_run`, before opening this condition.
  An open condition is not cleared while waiting. For a non-oneshot service, `Started` or a
  reset inactive state alone does not prove completion; an ambiguous state is UNKNOWN.

The watch reads a journal window twice as long to find an earlier observation; it counts
completions only inside the allowed window. A `--report --at` replay uses the journal up to
that time, but the timer's enabled state and service state are current, not reconstructed.

`installers/expected-timers.sh` links and `enable --now`s user timers in the list; it skips
system-scope lines and says so. Its `--check` reports what is unarmed and changes nothing.

## Units with their own failure handler

A unit whose `OnFailure=` names a handler (omp-session-sql-sweep and transcript-mirror here)
says its own failed runs, so NO RUN COMPLETED and RUNS KILLED are not
judged for it: each failure gets one message, from the handler. Its timer stopping and a run
that never ends fail nothing and start no handler, so those two are still said. The list comes
from each service's `OnFailure=` property, not from a list in this script; `--report` marks these
units `(failed runs told by <handler>)`.

What it gives up: a unit whose handler is broken, or says nothing, has its failed runs said by
nobody.

## When a notice comes

The line in #fleet-alerts names the machine and the first condition. Nothing is repaired by itself:
this watch only reports.

1. On that machine, read the whole text and the report's path:

   ```sh
   journalctl --user -u unit-health-watch --since -1d -g 'fleet-alerts|condition:|report:'
   ```

2. For a timer or its service, open the report. The log lists each condition, and for each the
   report gives the counts, the last error, the command that shows more, and the advice. Repair the
   unit. If the timer should be gone, take its line out of `devbox/expected-timers.txt`. With no
   report, run `~/.dotfiles/scripts/unit-health-watch --report`.
3. For `SESSION GONE AND NOT RESTARTED`, open the entry file that the text names. It has the resume
   command and what the session had promised. Run
   `~/.dotfiles/scripts/omp-session-live <session-id>; echo $?`: only the status 1 says that the
   session is dead. Then resume it, or delete the entry when nobody needs the session again.

The condition ends by itself once it is repaired, and no second line says so.

## What a notice says

All of one run's news is one line of at most 200 characters:

- `UNIT RUNS NOT COMPLETING on <host>:` and one item per new condition,
  `<service> <CONDITION> - <why>`; items that do not fit are counted (`N more in the log.`);
  conditions that cleared in the same run follow as `also <service> <CONDITION> cleared after
  <time>`;
- when the run found nothing about a unit's runs and only something about the expected list,
  the first words are that condition instead, so the reader is not sent to the
  journal of a unit that is not there: `EXPECTED TIMER MISSING on <host>: <timer> EXPECTED TIMER
  MISSING - <timer> (owner <who>) is in <list> but this user manager has no such timer`.

The line's link opens "When a notice comes" above. The log has each item of a run
that posts, `condition: <item>`, and names the run's report, `report: <path>`.

A run that only clears posts nothing: one post can hold several conditions, so the end of one of
them is not the end of the post, and a clear posted alone in #fleet-alerts reads as a new alert
there. Its `-clear.txt` report below keeps it.

The report, `reports/<UTC YYYYmmddTHHMMSSZ>-open.txt` or `-clear.txt` beside the state file
(kept 7 days, pruned by each run), holds what the message used to: for each new condition the
journal counts for the window (started, completed, killed at the unit's `TimeoutStartSec`,
failed otherwise by result, still running), the timer and when it fires next, the last error
systemd logged for the last failed run, the last line the unit printed in that run, what to read
(the `journalctl` command, `systemctl --user status`, the unit's `Documentation=`) and the
advice; then the clears, and the `--report` table of every timer.

A condition that still holds is no new fact and is not said again; a new unit or a new condition
of a unit already open is. A unit whose timer is gone (removed, or a transient timer stopped) has
its conditions closed with that said. An older expected-timer incident without a recorded scope
uses its timer's current list scope, or user scope if the timer is no longer listed.

An earlier version was replayed every 5 min over the user journal (2026-11-01 10:50Z to 11-03
03:46Z, 41 h; timers' run starts, ends and stops rebuilt from it, a stopped timer taken as
disabled). It sent 45 messages, 26 a day, against the version before it sending 81, 48 a day: 13 → 5
RUN NEVER ENDS, 17 → 8 NO RUN COMPLETED and 7 → 6 RUNS KILLED (units with an `OnFailure=` handler:
omp-session-sql-sweep, transcript-mirror), and no repeat after 2 h (7 before). In 2026-11-02 14:29Z
to 11-03 01:50Z, while the previous version ran on the box, the replay gives it 33 messages against
the 34 the SRE session received, and this one 20. The rest is mostly TIMER STOPPED FIRING (10 in the
replay, 7 of them in one stall at 2026-11-01 17:25-17:40Z) and the clears. What it gives up: a run
that hangs in a long unit is said later (transcript-import at twice its p99, at most at 51.5 min,
its TimeoutStartSec + TimeoutStopSec, where the floor said 22 min), and a condition that lasts for
days is said once.

## Where notices go

Slack's #fleet-alerts, through `scripts/fleet-alert` beside the script, as program
`unit-health-watch`: dispatch://INFRA-7300's approved R2 has alerts reach each fan through Slack,
and no alert route names a fan's role. `superfans/alert-areas.yaml` in theorem-labs/agent-infra
gives the program its fan. The alert sink posts one line per key and UTC day. A run's message has the
key `unit-health-watch/<short host>/<UTC run stamp>`, so every message the watch decides to send is
posted: it says each fact once by itself. A gone session's has
`unit-health-watch/<short host>/session-gone/<id>`.

The route is fleet-alert's own default, so a machine needs nothing installed for it;
`FLEET_ALERT_TOPIC` and `FLEET_ALERT_PUBLISHER` in the service's environment override it.
fleet-alert needs `gcloud`, `jq` and `timeout` on the unit's `PATH`. One post has up to 120 s.

**Every notice of a run is delivered by 150 s after the run starts**, 30 s inside the unit's 180 s
`TimeoutStartSec`: a run that systemd kills there writes no state, so its next pass would post the
same notices again and could be killed the same way. The run's message goes first, and the state is
written right after it. The gone sessions follow, each in what is left of the 150 s, and each is
written to the state file the moment it is posted, so a later kill does not post it again. A post
gets at most what is left, and is not started with less than 10 s left: the log says `COULD NOT
POST to #fleet-alerts: not tried, <n> s are left of the run's 150 s for its notices, under the 10 s
it needs, so the next pass says it: <message>`.

A notice that was not tried waits for a later pass: a gone session is not recorded as said, and a
run's message is kept in the state file with its key (`pending_alerts`), since its news is already
recorded, and the next pass tries it before its own message, oldest first, inside its own 150 s.
A run that only clears has no message, so nothing waits for it.

The log says what came of each notice that was tried: `told #fleet-alerts: <message>`, or `COULD
NOT POST to #fleet-alerts: fleet-alert exited <n>: <its last line>: <message>`, and fleet-alert
counts the refusal in its own log. A run's message that was tried and not posted (a failed `gcloud`
or Pub/Sub call) stays in `pending_alerts` under its own key with a count of failed tries, and is
tried again on up to three more passes, as one not tried is; a pass that has no time to try it
counts no try. After its fourth failed try it is dropped, and the log says `dropped the run's
message <key> after 4 failed tries: <message>`. A post that is taken removes it. A retry under the
same key is normally not posted twice: the alert sink claims each post as
`agent-infra/<key>/<UTC day of the Pub/Sub publish time>` and skips one whose claim is done
(agent-infra's `envoy-cluster/alertsink.go`, `programPost` and `own`). It can post twice when a try
fleet-alert called failed had reached Pub/Sub and the retry is published on another UTC day, or when
the sink could not save a claim as done or lost Slack's answer. A gone session's
notice is not counted as said, so the next pass tells it again.

There is no other route. `BOX_HEALTH_OWNER` is no longer read by this watch: a session it named got
every notice over Envoy, whose send could not be bounded by the run's 150 s, and a box notice goes
to no Envoy role and no session (dispatch://INFRA-7300's R2). A drop-in that still sets it changes
nothing, and the watch makes no Envoy request at all.

Until this change the notices went to the Envoy role of the retired box-health lead, which no
session held, and then to that lead's own session, which had ended (dispatch://INFRA-2397).

## What it will not catch

- **Its own silence.** Its timer is in the list it reads, but a watch that does not run cannot
  say so. Its 180 s limit is far above its pass (about 7 s at load 100), and it runs at `Nice=5`,
  above the lanes, for that reason. A pass that reads the two-day run time history takes ~5 s
  more.
- **A unit with no timer**: a long-running service, or work started by hand or by another unit.
- **A run that completes and does nothing useful.** It counts what systemd recorded, not what
  the unit was for; that is each unit's own business.
- **Repeated condition skips on a timer marked `skip_ok=yes`.** Those skips count as expected
  outcomes even if the underlying condition later becomes a problem.
- **System timers not in the expected list.** Only user timers are discovered automatically.
- **A manager or journal that cannot be read.** The affected scope is UNKNOWN until its reads
  work again. System reads need passwordless sudo.
- **The journal's horizon.** If old records have expired, the watch cannot establish an older
  completion; a timer can be reported as having no recent completion when its journal is incomplete.

## Sessions nobody will restart

This reports sessions that are gone and will not be restarted automatically.
**It never starts anything.**

Every pass, **every** entry in the restart registry is judged — not only the ones that say
`auto_restart=yes`. CHIEF, 2026-11-04: a `no` means "do not bring me back", not "do not tell
anyone I am gone", and a session that will not come back by itself is exactly the one whose
promises are most likely to be inherited by nobody. His near-case that day was a build-trial
session that died about 11:28Z with one of Sami's measured reruns due at 18:00. The first run
of this rule found two such sessions on sami-devbox (TRACKB, HOSTOP), both `auto_restart=no`,
both of which the narrower rule would have passed over in silence.

A registered session is gone when both hold:

- its transcript has not been written for `--dead-silence`, 15 minutes by default. A live
  session writes a line per tool call. The transcript is the `--resume <path>.jsonl` of the
  entry's `resume=` line where there is one, and otherwise the file whose name carries the
  session's id under `--transcripts` (`~/.omp/agent/sessions/*/<stamp>_<id>.jsonl`) — only 12
  of this box's 78 entries name a path, 66 resume through `agentbox new … -- omp`, and the id
  resolves 73 of the 78. The index costs one `scandir` per tree, 0.01 s for 976 trees;
- no process holds that transcript open. The test is `sudo -n fuser` **on the host**, which
  sees a holder inside an agent box as well as one outside it (proved 2026-11-04 21:52Z on
  01a1a292, 01a1a688 and 01a170e0). The mtime test runs first, so a box with 78 registered
  sessions makes a handful of `fuser` calls, not 78.

`auto_restart` decides nothing here; it decides only whether anything would restart the
session, and the message says which it was.

Each newly gone id is **one notice naming its id, title, its own role and the `lead=` its entry
names, its last transcript write and its `owner_note`** — the promise about to be inherited by
nobody — and the entry file with the resume command. It is posted in #fleet-alerts like every notice
here, under its own key: the first 200 characters, with the whole text in the log. The role and the
`lead=` are named so that whoever reads it can hand it on, and neither is where it goes: `role` is
the dead session's *own* role, so sending there reaches the session that just died, and a `lead=`
names a standing lead's role, and those leads are retired (dispatch://INFRA-2397). A notice that
could not be posted is not counted as said, so the next pass tells it again. The sink posts one line
per key and UTC day, so a session that dies twice in one day is posted once.

An id that comes back — written again, or held again — clears, so a later death is said again.
A `fuser` that cannot run (no passwordless sudo, no binary, a timeout) answers nothing and no
session is called gone on it: a sudo that stopped working must not announce 78 deaths.

**The planned-reboot window.** While `--reboot-window` exists
(`/mnt/durable/sami/restart-registry/reboot-window` by default), the deaths are counted, logged
and never said — not during the window and not after it, since a reboot that takes 60 sessions
down must not arrive as 60 messages an hour later. A session that dies after the file is
removed is new again. It is a file rather than a time range so that forgetting to remove it
shows in every run's log line:

```
restart registry: 11 session(s) with auto_restart=yes judged, 0 gone, 0 newly said
```

## Turning it off

`systemctl --user disable --now unit-health-watch.timer`; nothing re-arms it until someone runs
`devbox/install.sh` again. Deleting the state file
(`/mnt/nvme/sami/tmp/unit-health-watch/state.json`, or `$XDG_STATE_HOME/unit-health-watch/`
without that disk) forgets every open condition, so each one still true is said again, and the
run time cache, which the next long run reads again. Reports sit in `reports/` beside it.
