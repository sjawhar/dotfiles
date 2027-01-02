# devbox-offbox-watch

A watch of sami-devbox that runs **off sami-devbox**, never on it. Today it runs on
sami-rocqperf, armed by `installers/devbox-offbox-watch.sh`, which refuses to arm on the machine
it watches. sami-rocqperf is being shut down, so the same watch is moving into a CronJob in the
dispatch cluster (agent-infra `monitoring/offboxwatch.go`, dispatch://INFRA-993).

Five files, all in `scripts/`:

| File | Where it runs |
| --- | --- |
| `devbox-offbox-watch` | sami-rocqperf, and the cluster's pod. Decides everything; sends every message. |
| `devbox-offbox-probe` | sami-devbox. Read-only: the stall signals, the merge train's state, the registry. |
| `devbox-offbox-act` | sami-devbox. `live`, `restart`, `await`, and `probe` under the forced command. Kills nothing. |
| `devbox-offbox-shadow-compare` | anywhere. Reads two watchers' pass logs and says where they differ. |
| `installers/devbox-offbox-act-host.sh` | sami-devbox. Installs the pinned acting half the forced command runs. |

## The two transports

**Over ssh stdin, from sami-rocqperf.** The remote halves travel on stdin instead of being called
from the box's `~/.dotfiles`, so the watch can never run against a copy of itself that is a
publish behind.

**Under a forced command, from the dispatch cluster.** A pod has no way to ship a script: its key
in sami-devbox's `~/.ssh/authorized_keys` carries
`restrict,command="<pinned path>/devbox-offbox-act --forced"`, and a forced command gets no stdin
of its own. `--forced-command` makes every call a verb instead: `probe`, `live <uuid>…`,
`restart <uuid>`, `await <uuid>`, at most 256 ids in one call. The pinned copy on the host parses
`SSH_ORIGINAL_COMMAND` itself, refuses everything else with one line on stderr, and reads a
restart's tmux stream target, title, cwd and **resume line from that session's own registry
entry** — never from the caller, so the key cannot ask for an arbitrary `agentbox new`. What the
key cannot do at all, because sshd refuses it before the command runs, is a shell, a port
forward, an agent forward, X11 and a tty: that is the `restrict`. `installers/devbox-offbox-act-host.sh`
installs the pinned copy, records the commit it came from, and prints the `authorized_keys` line;
it never edits `authorized_keys`, and an update of the copy is a deliberate run of that installer,
not a publish.

Update the host's pinned acting half first. The forced-command protocol is still `restart
<uuid>`, so an older watcher can use the new actor, which reads `tmux` from the registry itself.
For the stdin transport, update both adjacent scripts together: the restart's second argument
is now a stream, not a title. A new watcher with an older actor would still create loose
windows. A new actor with an older caller treats an unrecognised title as `chief`.
Editing these files arms no watcher and does not update the host's pinned copy.

**`from=` is one node's addresses or nothing.** `devbox-offbox-act-host.sh --from <addresses>`
puts them in the printed line, normalised to the comma-separated list sshd reads; `--no-from`
leaves `from=` out and says what is then left — `restrict`, the forced command, and that nothing
but this job holds the key. The tailnet is **not** a second boundary in that case:
`tag:offbox-watch`'s grant is the only *tag's* route to the box's 22, but every device of the
box's own owner reaches it as well (`autogroup:member` → `autogroup:self` in the policy).
Every element of a `--from` is parsed, in both families, and must be a single address — a bare
address or its `/32` or `/128`. A range is refused however it is spelled, the tailnet's own
`100.64.0.0/10` and `fd7a:115c:a1e0::/48` included, as are `0.0.0.0/0`, a pattern, a host name and
a placeholder: the first gate compared one spelling of one range and accepted every other way of
writing the same thing (agent-infra#2194, 2026-11-05;
`scripts/tests/test_devbox_offbox_act_host_installer.py`). One address exists to name at all only
because the cluster job's Tailscale sidecar is a **persistent** node — an ephemeral one has a new
address every pass — and it is read once with `tailscale ip -4 <the node name>`.

**Every message is also a log line.** Each alert and each refusal prints
`OFFBOX-ALERT <json>` (kind, targets, the watched host, the text) on stdout as well as going to
its targets. In the cluster there is no Envoy client in the pod at all and its state directory dies
with the pass, so that line is the only thing that leaves a finished pod; a log monitor on the
marker posts to `#fleet-alerts` and to the box-health role, and the job needs no second credential
for it (agent-infra#2194). That monitor is agent-infra's `monitoring/offboxwatch.go`. Today it opens
an incident for each kind of line it matches and sends a notification for it, at most one per
300 s, to #fleet-alerts and, through the alert sink's box-health route, to INFRA's Legion controller
(the Envoy role `legion-infra-controller`); the whole line stays in the pod's log. The targets this
script names do not change it.

## Why it exists

On 2026-11-04 sami-devbox stalled from about 16:40Z and needed a cloud reset at 18:05:53Z. Every
session on it, every loop inside a session, and every watcher armed on it died at the same
moment, and nothing off the box noticed. Sami called the box a single point of failure
(dispatch://INFRA-993/ask/d13b86a5). A standing job that watches a machine has to run on another
machine; that is the only thing this script does differently from its siblings in `omp/`.

## The registry

`/mnt/durable/sami/restart-registry/sessions/<session-id>.entry` on sami-devbox, plain
`key=value` lines. Its own `README.md` has the format, a worked example, and the rule that each
owner writes and updates its own file. The watch reads it and never writes it.

The owner sets `tmux=agents:<stream>`, where the stream is `chief`, `ossv`, `linux`, `tasks`,
`grader`, `infra`, `rocq` or `cicd`. A bare `tmux=agents`, `tmux=dev` or any `dev:<suffix>` uses
`agents:chief`. An unrecognised stream suffix is reported and also uses `chief`; placement is
never inferred from a title or directory. There is no separate window key or placement map.

## What it does each run

1. One ssh probe. Two failures in a row alert the box's owner and the chief of staff.
2. The writeback-stall test: a process in state D running `umount` or `fusermount3`, or
   `/proc/pressure/io` full avg10 above 5. A stall that holds for 10 minutes is its own alert, and
   while one holds **no session is restarted** — a resume into a stalled box hangs, as 87 did on
   2026-11-04. `--remote-proc` points the test at a private procfs, which is how it is tested
   without stalling anything.
3. The merge train, `/mnt/nvme/sami/tmp/verified-linux/redesign/merge-train`: its operator (the
   `agent` in `runner.lock`) and LINUX's Legion controller hear when the queue holds work and
   `events.tsv` has not moved for 30 minutes, when `runner.lock` names a pid that is not
   running, when `gate.lock` does, and when any of the three standing train processes
   (`operator/revert_watch.py`, `operator/nightly_accept_load.py`, `operator/snapshot.sh
   --loop`) is not running — one alert per episode naming the whole missing set, one line when
   they are all back. The train's own README states no stall threshold of its own — only the
   "Taking over" procedure, which the alert quotes — so those conditions are this watch's brief,
   and each alert says so; the restart advice is the train's HANDOFF.md, "restart it in its
   `agents:*` tmux window", and this watch starts nothing.

   **Three states per fact, never two.** Each of the five — runner.lock, gate.lock and the three
   processes — is running, gone, or **unreadable**: no procfs, a missing or unparseable
   `gate.lock`, a train directory that is there and cannot be read. An unreadable fact gets its
   own alert naming what could not be read; it is never silence and never counted as alive. A
   train directory that is not there at all is silence, which is how the watch runs where there
   is no train. The process scan reads `--remote-proc`'s procfs (one `awk` over every
   `<pid>/cmdline`, each file through `getline` so a process that exits mid-scan is not a fatal
   error) rather than calling `pgrep`, which always reads the real `/proc` and so could not be
   tested at all.

   These four checks came off the box on 2026-11-09. Until then `operator/train_alive.sh`, the
   `merge-train-alive` stream job armed **on** sami-devbox, made them every 4 minutes — a
   watcher that dies with the machine it watches, which is the whole reason this one runs off
   it, and agent timers on that box are going (dispatch://INFRA-2022/ask/4badbed6).
4. Liveness, for every entry with `auto_restart=yes`. **The file is the test that works**, and a
   session is alive on any one of these readings:
   - a process holding its transcript open **for writing**, on the host or inside a box, from the
     box's own view (`docker exec`, which runs as root there and can read fds the host cannot).
     Each side reads its omps' descriptors in one `find` pass: a `readlink` forked per descriptor
     took 21.7 s of a 30.8 s `devbox-offbox-act live` on 2026-11-17, and up to 7.0 s of one
     box's 25 s (`scripts/tests/test_devbox_offbox_act_live.py`);
   - its transcript written in the last 120 seconds;
   - a host process, a process in a box, or `omp-session-live`, naming it.

   The last three are hints, never the only test. At 21:26Z on 2026-11-04 session `01a1a7fc` was
   writing its transcript and sending Envoy messages while **no** process on the host and none
   inside any of the 111 running boxes carried its id on a command line: it had been started from
   a transcript path through a wrapper, and every command-line test is blind to that, however its
   path rule is written. An `lsof` on a transcript path is still never used: a reader is not a
   writer, and on 11-03/04 that mistake "restored" a working lead four times.

   A session with no reading at all is a candidate, not a verdict, and only when every agent box
   answered. One box that will not answer makes the whole run restart nothing.
5. A dead one is restarted in a detached pane of its existing tmux stream window, from its
   `cwd`, and the window is tiled. If the named window is missing, the pane goes to `chief`.
   No session or window is created, renamed or reordered. If `chief` is missing too, the restart
   fails with a report: rebuild the layout before retrying. When omp-session-live says it is
   live, its `after` message is sent.

## The six refusals

* **A writeback stall.** Nothing is restarted while one holds.
* **3 restarts in 10 minutes, 10 in an hour**, across every session. Past that it reports and
  stops, and starts again on its own once the windows empty.
* **A live process that RUNS the session**, even where `omp-session-live` does not see it: an
  omp process whose `--resume` or `--session-id` is that id, or whose command line names an
  absolute transcript path of it. It can therefore never make a duplicate, and it never
  restarts or moves a live box. A process that merely MENTIONS the id is not it. A headless
  `omp -p` carries its whole prompt in its arguments, and a prompt names other sessions: the
  Verified Linux drift checker is told to report to its lead, so its command line holds the
  lead's id for the hour it runs. Under the older rule — any command line holding both `omp`
  and the id — that made the lead unrestartable while the checker ran, and on 2026-11-05 at
  04:28Z the post-reboot restart skipped the lead, SPEEDCOACH and PIPE as live while all three
  were dead. `scripts/tests/test_devbox_offbox_act_live.py` holds both sides.
* **A session that died again within 30 minutes of its restart.** Reported once, then blocked
  until omp-session-live sees it live.
* **A box whose omp is being relaunched right now.** `agentbox restart` hangs omp up and spawns a
  fresh one in the same container, and for those seconds the session holds no transcript open,
  runs no process and registers nowhere — it is dead by every reading this watch has. At 10:10Z on
  2026-11-05 a pass read exactly that and asked the host to restart a session UTIL was restarting
  in place; only `agentbox new`'s own duplicate guard stopped there being two of it, and a guard
  should not be the only thing between us and a duplicate. `scripts/agentbox-run.ts` writes
  `~/.cache/omp/agentbox/restarting-<session>` before the hang-up and removes it once the new omp
  registers (a mounted path, so the host reads what the box wrote); `devbox-offbox-act live`
  prints it as a `restarting <id> <age>` reading, and this watch refuses while the age is under
  180 s. It **expires**: this machine's box logs hold 8 relaunches, 0.2 s to 4.1 s from the
  hang-up to the new omp (median 0.6 s), and a registration the marker waits for does not always
  come, so a relaunch that died must not make a session unrestartable for ever.
  `scripts/tests/test_devbox_offbox_watch_refusals.py` holds a fresh marker refusing and an
  expired one not.
* **An answer omp-session-live could not give.** `devbox-offbox-act live` prints
  `live <id> unknown <why>` when omp-session-live exits other than 0 or 1 (3: a box, or the SQL
  session leases, it could not read). An omp on SQL storage started from a prompt names its
  session nowhere but its lease in `public.omp_session_leases`, so on a failed lease read a live
  session looks dead to every other reading. Such a session is refused, reported once, and judged
  again on the next run. `scripts/tests/test_devbox_offbox_watch_refusals.py` holds it.

Every one of them goes, deduped to one per condition, to the box's owner and over Envoy to the
holder of the session's role. Every restart names the full `--dir` list its resume gave the box: a
box with too few of them looks healthy and fails hours later at one path (CURL, 2026-11-04).

## When a notice comes

The line in #fleet-alerts says what the watch saw on the watched box. When a box that was down or
stalled works again, the same post says so, and nothing is left to do. The whole text is in the
watch's own log, on the machine that runs the watch and not on the watched box:

```sh
journalctl --user -u devbox-offbox-watch --since -1d -g fleet-alerts
```

- **The box is down or stalled:** look at the machine first. The watch restarts no session while the
  box is down or its disks stall.
- **A session was not restarted:** the text says why. When its box is starting again by itself, wait:
  the session looks dead until it is back. Else first run
  `~/.dotfiles/scripts/omp-session-live <session-id>; echo $?` on the watched box: the watch also
  refuses when it cannot tell whether the session runs, and a resume then makes a second copy. Only
  the status 1 says that the session is dead. Then repair what the text names, or resume the session
  by hand with the `resume=` line of its entry in the restart registry.
- **The merge train:** the text names the process that is gone and the file that says how to start it.

## Where notices go

The box's owner hears its notices in Slack's #fleet-alerts: `--owner` (or `BOX_HEALTH_OWNER`)
defaults to `fleet-alerts`, which posts each one through `scripts/fleet-alert` beside the script,
as program `devbox-offbox-watch`. dispatch://INFRA-7300's approved R2 has alerts reach each fan
through Slack, and no alert route names a fan's role; `superfans/alert-areas.yaml` in
theorem-labs/agent-infra gives the program its fan. The alert sink posts the first 200 characters of
the message with a link to "When a notice comes", one line per key and UTC day. The key is
`devbox-offbox-watch/<watched host>/<kind>`, with `/<about>` after it for a notice about one process
of the train or about sessions: the process, the session's id for a notice about one (its restart, a refusal of it alone, its after message
sent), and for a notice about several (`refuse-untestable`, `refuse-stall`, `refuse-limit`,
`refuse-box-restart`) their set, the one id or `<n>-sessions-<digest of the sorted ids>`, so an
episode for other sessions the same day is a post of its own. `report-only` and `defer-budget`,
which speak every pass, take the run's UTC stamp instead, `run-<YYYYmmddTHHMMSSZ>`, so every pass
posts. An end goes out as `cleared` under the key of the notice that it ends, so the sink closes that
post: `box-up` ends `box-down`, `stall-over` ends `stall`, `train-gate-back` ends `train-gate-gone`,
and `train-proc-back/<process>` ends `train-proc-gone/<process>`. The same fault later that day opens
the post again, with a reply. An end comes only for a notice that #fleet-alerts took, and only on a
reading: a pass that could not read the fact changes nothing. A restart and its after message ask
nobody for anything, so they go out as `record`: the sink counts them and posts nothing.

The route is fleet-alert's own default, so the machine the watch runs on needs nothing installed
for it beyond `gcloud`, `jq` and `timeout`; `FLEET_ALERT_TOPIC` and `FLEET_ALERT_PUBLISHER` in the
service's environment override it. The log says `told #fleet-alerts: <message>`, or `COULD NOT
POST to #fleet-alerts: fleet-alert exited <n>: <its last line>: <message>`. Each post has up to 120 s.

A role topic or a session id given with `--owner` or `BOX_HEALTH_OWNER` hears the box's notices
over Envoy instead, as before. The merge train's alarms are not box notices: they go to LINUX's
Legion controller, `notifications.role.legion-linux-controller` (`--merge-train-owner`, or
`OFFBOX_MERGE_TRAIN_OWNER`), which holds the Verified Linux lane's work
(dispatch://INFRA-2700/spec, R2), and to the box's owner. The chief of staff (`--chief`) hears the
box go down and its writeback stall. Neither default is a fixed session id: a role passes to its
next holder. Until this change the box owner's notices went to the retired box-health lead's role,
and the merge train's to the Verified Linux lead's, roles that no session held
(dispatch://INFRA-2397).

## When a notice does not reach its target

Envoy's hub runs on a node of its own, off sami-devbox, so an alert about a dead sami-devbox still
goes out; the installer prints which host the hub is and warns if it ever becomes sami-devbox. A
post fleet-alert could not make, and a message Envoy refuses, is written to
`~/.local/state/devbox-offbox-watch/undelivered/<time>-<kind>.txt` on sami-rocqperf, and the
journal says so. A notice that #fleet-alerts did not take counts as not said: while its cause holds,
the next pass says it again.

A role is read before it is told: `envoy role --json <role>`, Envoy's own role record, as the fan
watch reads it. A holder whose `holder_state` is `live` hears the notice. A role that no live
session holds (the listener's 404 `unclaimed` or `holder_lapsed`, or a holder in another state)
sends it to the holder of `superfan-cloud`, the cloud fan, which owns this watch and the box's
health (dispatch://INFRA-2397), and the journal says so in one line:
`role <role> has no live holder (<why>); its notice goes to superfan-cloud instead`. A session that
two targets resolve to hears the notice once. A role read that fails, and a `superfan-cloud` that
nobody holds live, are an undelivered message as above. On 2026-12-20 every one of the 24 roles the
registry's entries named was unheld, standing leads' among them, so until then each notice for
one of those sessions reached nobody.

## Report-only

It restarts nothing while `DEVBOX_OFFBOX_REPORT_ONLY` is set (the drop-in
`~/.config/systemd/user/devbox-offbox-watch.service.d/report-only.conf` on sami-rocqperf) or
`--report-only` is given. Every run then logs what it would have restarted and sends the box's owner one
message naming each session with its tmux stream target, cwd, `--dir` list and resume line. The
target uses `chief` if absent on the server. Alerts and refusals
go out as usual. That is how it runs until a person says automatic restarting is live; removing
the drop-in and `systemctl --user daemon-reload` is the switch.

## Shadowing another watcher

`--shadow-log PATH` appends one JSON line per pass: what it watched, what it called live and
dead, what it would have restarted and what it refused. Every pass writes one, the quiet ones
included. `--shadow-log -` prints the line as `SHADOW-PASS <json>` instead, which is how a pod's
pass reaches a reader — a finished pod's log is all there is of it.

That is how the cluster watcher is judged before it is armed: it runs in report-only mode beside
the sami-rocqperf one for a day, and `devbox-offbox-shadow-compare` pairs the two files pass by
pass (within 150 s) and prints a line per pair, `AGREE` or `DISAGREE` with the difference, plus a
summary and an exit status.

```sh
kubectl --context gke_theorem-agent-infra_us-west1_dispatch -n devbox-offbox-watch \
    logs --since=25h -l app=devbox-offbox-watch --all-containers --prefix >cluster.log
ssh sami-rocqperf cat .local/state/devbox-offbox-watch/shadow.jsonl >rocqperf.jsonl
devbox-offbox-shadow-compare --window 24 --min-passes 288 cluster.log rocqperf.jsonl
```

## Why a run is short

`Type=oneshot` with a timer, the shape of every other watch in `omp/`. systemd starts no second
run while one is active, so a run that outlives the 5-minute period makes the timer look stopped:
at 19:46:31Z on 2026-11-04 one run waited 180 s for each of three restarts, stayed `activating`
past three periods, and `unit-health-watch` reported "TIMER STOPPED FIRING". So a run is bounded
instead — one ssh probe, one liveness call (about 0.75 s per `auto_restart=yes` entry), and at
most 3 restarts that wait 45 s each. A session slower than 45 s is not abandoned: the next run
sends its `after` message as soon as `omp-session-live` sees it. `TimeoutStartSec=240` kills a run
that goes long, so systemd is free before the next start.

## Running it by hand

```bash
devbox-offbox-watch --dry-run          # everything it would do; starts nothing, sends nothing
devbox-offbox-watch --report-only      # restart nothing, report what it would restart
journalctl --user -u devbox-offbox-watch -n 100
```

A dry run takes about half a minute: one `omp-session-live` per `auto_restart=yes` entry, about
0.75 s each on sami-devbox.

It never kills, signals or stops any process.
