# Cleaning the dev box's disks

An agent cleans this box by hand, with `devbox/agent-clean`. This file says what it removes, what it
keeps, and how to run it, biggest first. Two timers run on their own: `agent-clean.timer`, which
runs seven of its steps as root every 6 hours, and the daily temporary-file sweeps, both at the end
of this file. Nothing else cleans the disks.

## How to run it

```bash
sudo /usr/local/sbin/agent-clean all                # what each step would remove, and why it keeps the rest
sudo /usr/local/sbin/agent-clean --apply go-caches  # remove; one step or several, in the order given
```

`/usr/local/sbin/agent-clean` is the root-owned copy the timer runs.

Without `--apply` it removes nothing. A run prints `df -h` of `/mnt/nvme` and `/mnt/scratch` before
and after it, and a line `removed <path>` for each directory it removes: a `du` of these trees does
not finish in minutes, and `df` answers at once. It exits 0 when every
check it ran had an answer and every removal worked, 1 otherwise, and 2 on a step it does not know.

It needs root: `--apply` refuses to run without it, and every step that removes reads `/proc` as
root first, but for `gocache-trim` and the Docker steps (below). Without root, `session-tmp`,
`scratch-mktemp`, `stale-tmp` and `docker-volumes` refuse to run, and exit 1. A dry run of
`gocache-trim` needs no root. A dry run of the other steps reads only this user's processes, and
stops, exiting 1, while a container runs or `docker ps` fails: an agent box's processes run as
other users, so only root reads them and what is bound into the box.

## What it keeps

For the steps that remove dead directories, what a directory holds never keeps it: a dead directory
goes whole, unpushed commits, uncommitted changes, ignored files and `OWNER` files included
(`cache-dirs` keeps a cache directory for what is in it: a repository's records, or a recent change).
Whatever its age, it keeps:

- **anything a running process holds**: a path that is, or is under, the working directory or root
  (of any of its threads), executable, an open file (in any thread's fd table) or a mapped file of a
  process, or a path in its arguments or environment (a `TMPDIR`, an `AGENT_SESSION_SCRATCH`). An
  argument or environment value is held whole, and in its pieces split at `=`, `:` and `,`, so a name
  with a space or a comma counts; a piece of 4,096 bytes or more, which the kernel refuses whole, is
  only walked a directory at a time, as `mkdir -p` follows it. A process whose main thread has
  exited, or is exiting, is read through its other threads, the next one when the one read starts
  exiting during the read, and a live thread that cannot be read makes the scan incomplete. Its maps
  are read even when its fds or directories are already held: a file can stay mapped after its fd
  closes, and it can belong to another candidate (`test_mapping_only_hold_is_not_skipped_after_other_process_paths`);
- **a live unix socket's directory**: the path every bound socket in `/proc/<pid>/net/unix` shows (an
  ssh-agent's `ssh-XXXX/agent.N`), since a process's fds show a socket only as `socket:[inode]`. The
  table of every network namespace any thread is in is read through a thread the scan saw in it,
  checked to be in the namespace before and after the read. A thread that left gives way to the next
  one; so does a thread gone by then (exited, exiting, or its id taken by a later thread, which may
  be in another namespace), which holds nothing. When every thread the scan saw in a namespace is
  gone or has left it (dockerd's threads go back from a container's namespace), a pass over every
  thread on the box looks for one now in it (a child that inherited a bound socket, a joiner by
  `nsenter` or `docker exec`) and reads the table through it the same way; while the threads a pass
  found are gone or have left before the read, another pass follows, up to 3 in all. As root, the
  scan also takes a handle on each such namespace when it first sees a thread in it (an fd on
  `/proc/<tid>/ns/net`, one per namespace, closed when the scan ends, so it keeps the namespace
  alive only for the scan). When no thread is in the namespace now, or a pass cannot finish, or the
  table is still unread after the 3 passes, a child of the run joins the namespace through that
  handle (`setns`) and reads `/proc/self/net/unix`; the scan is incomplete when that read fails.
  A namespace observed during a retried mapped-file read is still checked: its sockets can
  outlive the thread that moved or exited (`test_map_retry_retains_network_namespace_socket_obligations`).
  Without root, or with no handle, a namespace no thread is in now is passed over when every thread
  the scan saw in it is gone, since nobody is left to hold a socket there (a short-lived container
  that exits during the scan), and the scan is incomplete when a live thread seen in it left it,
  since a namespace kept alive only by a socket's handle or a bound nsfs can hold a bound path no
  thread can show; so it is when the table is still unread after the 3 passes, or a pass cannot
  finish: it cannot list `/proc` or a process's threads, or cannot read a live thread's namespace or
  state. If a thread's network namespace link returns `EACCES`, `ENOENT` or `ESRCH`, the scan and
  the pass check that thread's state. The scan does the same for a mount namespace link. They skip
  the thread only if it is gone, a zombie, dead, or has the kernel's `PF_EXITING` flag
  (`test_a_gone_thread_with_a_denied_namespace_link_does_not_stop_the_scan`,
  `test_a_gone_thread_with_a_denied_mount_namespace_link_does_not_stop_the_scan`,
  `test_an_exiting_thread_with_a_denied_namespace_link_does_not_stop_the_scan`,
  `test_a_live_thread_with_a_denied_namespace_link_still_stops_the_scan`,
  `test_a_namespace_pass_skips_a_zombie_with_a_denied_namespace_link`,
  `test_a_namespace_pass_fails_closed_when_a_live_thread_has_no_namespace_link`).
  The pass still skips permission errors without root, when another user's thread may be unreadable.
  A live thread whose socket table cannot be read makes the scan incomplete too;
- **anything an agent box uses**: a path bound into a running container, or held by a process inside
  one in the same ways, both as the box names it and as the host path its mount namespace gives it
  (with the host's `/mnt/scratch/sami` bound at `/workspace`, the box's `/workspace/used` is the
  host's `/mnt/scratch/sami/used`). Each mount of a box is held, one another is stacked on too,
  and so is the directory it is mounted on. A path is on the mount the kernel's own walk of the
  box's mount tree reaches; a path a process holds where its view hides a mount of a filesystem a
  step cleans (stacked over, or on one stacked over) is held by its inode. Every path the kernel
  names for a process on such a filesystem must be on a mount its view shows, and be the very file
  (device and inode) at the host path it was taken to; one that is not, like everything a process
  whose fd table or executable kept changing was seen to hold, is held by the device and inode its
  `/proc` link gives. Before its `rm` a candidate is walked on its own filesystem and kept when it
  is, or holds, such an object; a link whose inode cannot be known makes the read incomplete. A
  chrooted process's paths are taken from under its root, and one outside it is held by its inode
  (a later range of a mapped file, which has no link of its own, adds nothing). A process in another
  root or pid namespace (every box's, Chrome's sandbox) is read as any other, its arguments and
  environment walked from its threads' roots and working directories; other names that cannot be
  placed on the host hold nothing more and do not stop the read.
  An overlay's lower, upper, work and data directories are held as its options name them and at
  their host paths. A box that has a parent of the path
  bound (every box has all of `~/src`) does not hold the path by that alone;
- **anything with a filesystem mounted in it**;
- **Docker images tagged `:pin` or `:keep`**, and the tags of a local build, which no registry can
  give back;
- **a named Docker volume**, and an anonymous one that a container, running or stopped, uses.

**Unreadable checks fail closed.** A check that fails, or an answer it cannot read whole, keeps the
thing it was about, and the run exits 1. A process whose maps race on every attempt is handled as
unsettled below. What processes hold is read for this user's processes from `/proc`; run as root,
that one read covers every process in every container too. A container's
process names its paths as its mount namespace sees them, so each is also held at the host path that
namespace's `mountinfo` gives it, and each mount of such a namespace is held as in use. A thread
that changes view during its mount table read gets up to three attempts. If it still changes,
the scan keeps paths reached by any of the observed views and continues elsewhere. It can make
one final read to place the last view. If a view cannot be placed, is in the cleaner's own mount
namespace, or the read is for staging recovery, the scan is incomplete and the step removes
nothing. It also removes nothing if a separate error prevents reading the process whole after a
view changed.
The cleaner keeps mounts it verified in the earlier view even if the retry succeeds: an open
namespace handle can keep those mounts alive after the thread leaves the view. If the cleaner
cannot tell what an earlier view reaches, the scan is incomplete even after a successful retry.

A path a process names is looked up through its own root, except for its file descriptor names:
`/dev/fd/<n>`, `/proc/self/fd/<n>`, `/proc/thread-self/fd/<n>`, and `/dev/stdin`, `/dev/stdout`, or
`/dev/stderr`. The scan ignores a `#` suffix such as `#asset` and holds the object through the
process's file descriptor table (`test_named_fd_in_argv_keeps_a_staged_directory`,
`test_named_fd_in_environment_keeps_a_staged_directory`). A closed descriptor holds nothing
(`test_named_fd_that_is_closed_holds_nothing`); an unreadable live descriptor follows the same
rules as any other open file (`test_named_fd_that_is_unreadable_makes_the_scan_incomplete`).

Every `openat2` lookup the kernel answers with
`EAGAIN` (a rename or mount raced a `..` on the way, as in an npm bin's relative link or a Bazel
linux-sandbox, which mounts for each action) is tried again at once, up to 200 tries, then every
10 ms, until 2 s have passed since its first `EAGAIN` (`OPENAT2_EAGAIN_SECONDS`). Time waiting for
the shared retry lock counts toward those 2 s; if the lock is still held when that time expires, the
lookup fails without retrying (`test_eagain_lookup_times_out_while_the_shared_retry_lock_is_held`).
In a live Bazel sandbox, `EAGAIN` comes in bursts that clear within milliseconds (the worst of 2,000
lookups needed 94 tries in a row over 11.07 ms). A read of `/proc` spends 60 s on retrying `EAGAIN`
in all (`OPENAT2_EAGAIN_SCAN_SECONDS`); it counts time holding the retry lock, not overlapping waits.
After that a lookup that meets it fails. An exhausted `openat2` lookup raises `EAGAIN`.
`stat_in_root` (a path a process names, looked up in its own root) passes it
to the scan, which makes the read not complete for a live thread: as root always, and without root
unless the lookup was the check of a held object whose name the scan does not already doubt.
`walk_from` (an argument or environment path walked from a thread's root or working directory)
falls back to its part-by-part walk, which does not use `openat2`, and only that walk's own failure
makes the read not complete. A
network namespace's unix sockets are read as the list above says. A process found to have exited
before the map retry limit, or begun to (the kernel's `PF_EXITING`, set before it releases memory,
files and working directory), needs no further read. Its already observed holds remain: it may have
passed one to a process the scan read earlier. A process's open files and maps are read one at a
time, so a handle can move while they are read. The kernel's maps rows are split on line-feed bytes,
and its filename bytes are decoded without loss (`test_maps_rows_preserve_kernel_filename_bytes`).
Each nonzero inode in either maps snapshot is held by device and inode, even without a pathname and
before its link is looked up (`test_mapped_inodes_from_each_snapshot_survive_handoff_and_exit`). A malformed maps row
makes the read incomplete (`test_malformed_maps_rows_fail_closed_and_anonymous_rows_hold_no_inode`).

A mapped link's device and inode must match its maps listing. ENOENT, ESRCH, an inode mismatch or a
changed maps comparison makes the current read incomplete. After a link races, the scan checks every
remaining link, even for an already anchored mapping, and reads the closing maps snapshot before
retrying; another link's read error still fails closed
(`test_map_exhaustion_holds_a_replacement_seen_in_the_final_listing`,
`test_a_raced_map_does_not_hide_a_later_permission_error`). It then starts the process again whole,
including its working directories and fds. Every positive hold from every attempt remains in the
scan; none substitutes for a fresh read. The retry drops the previous mount view before it picks a
live thread and reads the new view. An unreadable start time does not stop the fresh read; if that
read fails, its current view scopes the failure, or the whole host stays when that view cannot be read
(`test_retry_failures_never_use_an_abandoned_mount_view`).

After three map races, the process is counted as read but remains unsettled: every device and inode
from every maps snapshot and every verified mapped link stays held, and the scan continues. This
decision is made before another live-thread or mount lookup, even if the process just exited. The
existing `unsettled:` journal line gives its pid, comm, attempt count and objects held; `log.jsonl`
records `map_retry_exhaustions` next to `map_retry_successes`, counting distinct pid/start-time
pairs per run. Occurrences without a start time are deduplicated by pid and can also count beside
an occurrence with a known start time.
An unreadable comm is reported there as `comm=?` with its error, without stopping the scan. Errors
in counting or formatting the report do not change the outcome. The `map_files retries:` journal
line still counts successful retries
(`test_three_changed_maps_reads_keep_the_second_snapshot_and_continue`,
`test_map_exhaustions_are_reported_once_per_process_per_run`,
`test_map_exhaustion_continues_when_comm_disappears`,
`test_map_exhaustion_bookkeeping_errors_do_not_block_cleanup`,
`test_third_map_race_reports_unsettled_before_any_retry_lookup`).

Only map-race exhaustion gets this treatment. Unreadable maps, root link errors outside the device
rules below, unreadable thread or fd tables, and errors while deciding holds or scope still fail closed
(`test_unreadable_third_maps_read_remains_incomplete`,
`test_map_retry_hold_failure_is_logged_even_after_another_scan_problem`).
Mounts observed in any attempt remain held,
even if a process pins its old mount namespace and moves to another
(`test_a_map_retry_keeps_mounts_from_a_namespace_the_process_left`,
`test_a_map_retry_keeps_the_process_mounts_in_the_final_read`). A mapping whose name ends in
`(deleted)` is held by inode (`test_a_deleted_map_name_is_held_by_its_inode`).

A root read fails closed on other link errors, including EPERM, even if a later map link races,
except for the device rules below; a non-root dry run passes over a permission error it cannot inspect
(`test_a_map_file_permission_error_remains_fail_closed`,
`test_a_map_race_does_not_discard_an_earlier_permission_error`,
`test_a_users_dry_run_passes_over_a_link_it_may_not_stat`).

`read_whole` reads arguments, environment and their thread-root walks before maps, so a map race
does not skip those holds or their errors (`test_map_exhaustion_reads_environment_and_fails_closed_on_other_errors`).
A mapping added after the final maps comparison can still escape if no other path or handle names it.

After an fd table is read it is checked again by device and inode. An open file gone at its look,
or a table that changed, reads the process again whole. On its last read what differs is read and
checked again, until 3 checks in all its reads have found it changed. A process that has not
settled then (a busy build or database, opening thousands of files a second) fails closed for itself
only: everything any read of it showed is held by its inode, with what its arguments and environment
reach, the run names it on an `unsettled` line, and the scan goes on
(`test_a_table_that_never_settles_holds_what_any_read_of_it_showed`). Only a handle that escaped
every read of it, which takes a process timing its moves against the reads, is not held. A container's process that
cannot be read blocks only the directories at, under or above the host paths its namespace's mounts
show: each is kept, logged with what blocked it, and the rest go on. A host process that cannot be
read, or one whose namespace's mounts cannot be read, keeps everything its step would remove.

Processes are read in bounded batches, with at most 32 workers and one worker per eight available
CPUs, rounded down (at least one). Their results are merged before the network namespace tables are
read. A batch that returns without reading all its assigned process IDs makes the read incomplete.
A mount table is published only after the process's namespace and root are checked again; a changed
view makes the read incomplete. A read that reaches its existing deadline is incomplete, including
when workers are still running (`test_a_short_process_batch_makes_the_guard_refuse_the_read`,
`test_a_view_that_changes_while_mountinfo_is_read_makes_the_scan_incomplete`,
`test_deadline_with_process_reads_in_flight_makes_scan_incomplete`).

The kernel does not let this user inspect some processes: another user's outside a container, and
one of this user's that holds capabilities this user lacks or is not dumpable. Of those, only the
paths in their arguments are read and held. The run names each such process of this user, so you
can stop it or leave what it may hold. Run as root, `agent-clean` reads every process whole.
For an unreadable kernel-held path, `bazel` and `bazel-orphans` can pass over the error if the object's mount ID
appears in that thread's `/proc/<tid>/mountinfo` on a filesystem outside the Bazel roots. If
looking up an argument or environment path through the thread's root gets a permission error,
any root scan can pass it over after walking the whole path from that root, following symlinks,
and finding the resolved object's mount ID on a filesystem outside that step's roots. A bind
mount of a root's filesystem, an overlay, an unknown device, or an unreadable table still makes
the scan incomplete. Failures reading whole processes or file descriptor tables are not covered
(`test_bazel_map_pass_over_uses_the_live_threads_mount_view`,
`test_scratch_mktemp_passes_over_a_denied_view_lookup_on_another_device`).

## What it removes, biggest first

| step | what goes | and only when |
| --- | --- | --- |
| `go-caches` | each Go build cache marked by `trim.txt` and Go's `README`, at most four levels below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache`. The shared top-level `gocache` directory is excluded. The box launcher removes private AgentBox caches with the box. | no `go`, `compile`, `link`, `asm`, `cgo` or `vet` process runs on the box, for any user (read again before each cache), and nothing holds the cache |
| `gocache-trim` | in the shared top-level `gocache` only (the `GOCACHE` every session builds in, at the top of `/mnt/scratch/<user>`, `/mnt/nvme/<user>` or `~/.cache`), each entry Go's own trim would pick, removed in place: a file, or a cached executable's directory, whose name ends in `-a` or `-d`, in a subdirectory `00` to `ff`. First each entry unused for 25 hours (`AGENT_CLEAN_GOCACHE_HOURS`); then, while the entries left take over 400 GiB on disk (`AGENT_CLEAN_GOCACHE_CAP_GIB`), the oldest. Never the cache, a subdirectory, `README`, `trim.txt`, `testexpire.txt` or `fuzz` (below) | Go has not marked the entry used for 3 hours (`AGENT_CLEAN_GOCACHE_FLOOR_HOURS`), so nothing used in the last 2 hours goes: Go refreshes an entry's mtime only once it is an hour old. No process check: Go takes a missing entry for a miss and builds it again |
| `bazel` | each Bazel output base under `~/.cache/bazel/_bazel_<user>`; the repository cache (`cache`) and the unpacked releases (`install`) there | its server is not running: its `server/server.pid.txt` is absent or names a process that is gone, and a pid file it cannot read keeps it. For `cache` and `install`, no Bazel server (`A-server.jar`) runs at all. Write access is given back first, since Bazel makes parts read-only |
| `bazel-orphans` | Bazel output bases only; never `cache` or `install` | the `bazel` guards pass and the absolute workspace path in `DO_NOT_BUILD_HERE` is confirmed missing. An absent, empty or unreadable marker, or a workspace lookup that fails for any reason other than a missing path or non-directory path component, keeps the base (`test_bazel_orphans_keeps_a_base_with_a_missing_or_empty_marker`, `test_bazel_orphans_keeps_a_base_when_workspace_lookup_is_denied`) |
| `buck2` | each `buck-out` directory, at most four levels below `~/src`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt` | nothing holds it: a running daemon keeps files in it open |
| `cache-dirs` | each cache directory, whole: a directory holding a `CACHEDIR.TAG` that is a regular file beginning with the [Cache Directory Tagging](https://bford.info/cachedir/) signature, `Signature: 8a477f597d28d172789f06886806bc55` (Cargo's `target/`, uv's `.venv`, `.pytest_cache`, `.ruff_cache`, Buck2's `buck-out`), at most five levels below `~/src`, `~/.worktrees`, `~/Code`, `/mnt/nvme/<user>/{worktrees,omp-worktrees,wt}` and `/mnt/scratch/<user>/wt` (`AGENT_CLEAN_CACHE_ROOTS`). The search never enters `.git`, `.jj`, `node_modules`, a staging directory (`.agent-clean-staging`) or a cache directory it found, and never takes a directory of those names; a cache directory found inside another, through a root inside it, stays, counted as `nested`. A tag without the signature at its start, a symlink or a FIFO marks nothing. A uv `.venv` goes too: `uv run` or `uv sync` makes it again | nothing holds it, and nothing in it changed in the last 7 days (`AGENT_CLEAN_CACHE_DAYS`, at least 1): the mtime and ctime of the directory and of every entry under it, read by `lstat`, since a build writes deep down (`target/debug/...`) and not in the cache directory itself. Never a root, nor a cache directory that holds one; roots and cache directories are told apart by device and inode, so a second spelling through a bind is the same directory, looked at once. A cache directory that holds a repository's records (`.git`, `.jj`, or a git directory as git tells one: `objects` beside a `HEAD` and a `refs`, or a `commondir` beside a `HEAD`, each of any kind, since git follows a symlink for any of them) stays, and a root inside `.git`, `.jj`, `node_modules` or a staging directory is refused. Before staging and at the final guard, the directory at its path must still be the one the step read (device and inode) and still carry its tag; right before staging its own mtime and ctime are read again, and once more through its parent right before the rename, with its device and inode, and the one walk of the staged directory reads every entry's age again, so a change since the first read keeps it. Moving one back sets its ctime, so a cache directory staged and moved back waits `AGENT_CLEAN_CACHE_DAYS` more. A staged copy whose name a new cache directory took meanwhile is discarded by recovery only as the step would take it: still tagged, no repository in it, unchanged for `AGENT_CLEAN_CACHE_DAYS`; a discard whose `rm` began is finished, and one that stops before its `rm` starts (refused, an error, the time budget, `rm` that could not start, a SIGTERM) loses its mark. A dry run of any step that stages counts only what a removing run could stage: a path too long to carry in a staged name, or one whose staging directory cannot be found, could not be made (its parent is not a directory) or is one a removing run would refuse, is kept and fails the step (a dry run takes a staging directory of its caller's as well as root's, as a removing run as root takes root's); after a wait on memory pressure in a directory's walk, or a slow walk, the dry run reads `/proc` again before it counts the directory, as a removing run would: it keeps the directory when the time budget is spent first, held when that read finds a holder, and stops the step when that read, with none, is too slow for the guard age; and it does not count one whose walk ends past the time budget. On 2026-12-27 the 135 clean, pushed clones under `/mnt/nvme/sami/worktrees` took 550,542 MiB, nearly all of it Cargo's `target/` |
| `worktrees` | each linked git worktree directly under `~/src/<repo>/.worktrees`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt`, whole, with `rm -rf --one-file-system`, then its record in its repository (the record's own directory, `<git dir>/worktrees/<name>`, removed as the repository's owner, never the path it names), so its branch can be checked out again; never `git worktree prune`, which passes over a locked record, and every worktree an agent session adds is locked (`shims/git`, AGENTC-431). Remove your own worktree with `agent-workspace rm <path>` or `git worktree remove <path>`, never `rm -rf`, which leaves its locked record for good (on 2026-12-19 two clones held 1,122 such records), and make a temporary worktree under `$TMPDIR`, not `/tmp` | nothing holds it, whatever it holds: a change, an untracked or ignored file and a commit on no branch go with it |
| `session-tmp` | as root: each top-level directory of `/mnt/{scratch,nvme}/<user>/session-tmp` and of `~/src/.gotmp` (where sessions make scratch folders with `mktemp`), whole, with the record of each linked git worktree in it, as for `worktrees`; anything else there (a file, a symlink) is left and counted | it is dead, below |
| `scratch-mktemp` | as root: each directory directly under `/mnt/scratch/<user>`, `/mnt/nvme/<user>` or `/mnt/nvme/<user>/scratch` named as `mktemp -d` names one: a name, a dot, then 6 to 10 letters and digits with a lowercase letter, a capital and a digit among them (`review18r3.wL54sS`, `ci5r15.azZ292`), whole, with the record of each linked git worktree in it, as for `worktrees` | it is dead, and, for a folder that is itself a Go build cache (Go's `README` and `trim.txt` in it, as `go-caches` judges one), no Go build runs: Go can name its cache in its configuration file, which no process's arguments, environment or open files need show. Left alone: the folder named exactly `gocache` (the shared `GOCACHE` every session uses), a name the pattern does not match (`infra-6269-sweep`, `cargo-targets`, `agentbox`, `project.backup`, `project.Backup`, `project.backup2026`, `name.20261216`, and the mktemp names whose suffix lacks one of the three, about 4 in 10), and anything not a directory (a swap file). A chosen name that the pattern matches (`project.v1Test`) is a candidate like a mktemp name |
| `stale-tmp` | as root: each regular file of the box user's under `/tmp`, `/mnt/scratch/<user>/tmp` and `/mnt/nvme/<user>/tmp`, in batches of 5,000 with the count and bytes of each | its mtime and ctime are both over 2 days old, and no process may reach it: it is not a file a process holds, not beside a file a process has open or mapped, and not below a process's working directory, root or tool directory (the parent of its executable's `bin`), or a directory its arguments or environment name. A working directory at a root keeps only the root's own files. It never enters a repository, a folder with an `OWNER` file, another filesystem or a service's private `/tmp` (`systemd-private-*`, `snap-private-tmp`), whose processes name what they hold there as `/tmp/...`. Each directory is opened without following a symlink and checked to be the one listed, and each file is unlinked relative to it, so a directory swapped for a symlink never leads out of the root. Directories stay |
| `docker` | build records unused for 7 days (`docker builder prune`), untagged images over 7 days old (`docker image prune`), and the tags of each image no container uses that is over 7 days old and that a registry can give back: the tag's repository names a registry host (`gcr.io/...`, `localhost:5000/...`) and the image holds a digest from that repository | the image is tagged neither `:pin` nor `:keep`, and no container, running or stopped, uses it. A local build's tags stay. A failed Docker query removes no image; `docker image rm` without `--force` refuses one a container started since |
| `docker-volumes` | as root: each anonymous Docker volume (label `com.docker.volume.anonymous`), one at a time, with `docker volume rm`, never `-f` (below) | no container, running or stopped, uses it (`docker volume ls --filter dangling=true`, asked again right before its removal), and nothing in its mountpoint has changed (mtime and ctime) for 2 days. Never a named volume |

**A dead directory** (`session-tmp`, `scratch-mktemp`): no process holds it (no working directory,
root, open or mapped file, or path named in arguments or environment at or under it, on the host or
in a box), no filesystem is mounted in it, and the directory itself has not changed for 2 days (its
own mtime and ctime: an entry made, renamed or removed directly in it changes them; the disk is
mounted `noatime`). What it holds does not count. A dead directory goes whole, root's and other
users' files included, with `rm -rf --one-file-system`, one directory at a time.

Before staging a directory, the cleaner waits out memory pressure. It checks for process holds
and mounts, runs the step's own check (such as checking for a Go build or Bazel server), and verifies
that the directory resolves under its configured root without following symlinks. After staging,
it checks the original and staged paths for holds and mounts again, then checks memory pressure
before removal. If it waited on memory pressure since the process scan began, or the scan is older
than its guard age, it scans and checks again. The guard age is 60 s, or one and a half times the
step's first scan plus 10 s when that is longer. A later scan that took longer than the step's age gets
an age of its own by the same rule, so its own time does not use up its age, and the journal says so
("a read of /proc took 239.9 s; the final guard takes that read at most 370 s old"); a scan that took
nearly the step's age keeps that age, and can still be too old when it is handed over. A scan's
time runs from its start to the end of the read itself, as the reader returns (a pause after that
is not in it), before the cleaner logs what it found, so a
stalled log line never lengthens an age; a scan more than 10 minutes old as it is handed over, every
log line included (the check runs again after the last one), is still stale and stops its step,
unless the run's time budget ran out first. The
step's age stays as it was. A scan's age may follow its time because it decides no holder: no
non-root process can look a path up through the root-only staging directory (host root can, as below), a reference a process made before the
move shows in any scan begun after the move however long that scan takes, and mounts are read
from the mount table at the final guard. When none of three scans clears the directory for removal, the cleaner tries to
move it back: the step fails when the last scan was too old (a scan exactly its guard age old is too
old), also when the run's time budget ran out after the scan's age did (a budget stop of the wait, the
walk or the Bazel workspace check does not hide it), and not when that scan was still in time when
memory pressure made the run wait (the wait's start is read from the clock: a sleep can last longer
than it asked for; the pressure's own limit fails the run when it lasts) or when the budget ran out first.
A read that fails its floors or freshness stops the step, and so does a scan already older than its
guard age when it is handed over, also when the budget ran out after that age did, even before the
scan was handed over; a hold (by name, by inode or by its Bazel workspace) still keeps the directory
without that failure. A scan's age is judged again as the checks that use it end, from one reading
of the clock, since a check can stall: before staging, after the step's own check, so a guard age
that ran out while a Bazel workspace or server check ran stops the step even when the budget ran out
after it; for a resumed (marked) removal, after its hold checks, which scan again and check again
while the scan is past its guard age; and in `stale-tmp`, after each file's hold checks and its
check that the file is still where it was listed, which scan again and check that file again while
the scan is more than 10 minutes old or the run waited on memory pressure since it began
(`test_take_s_budget_keep_after_its_guard_age_ran_out_first_is_too_slow`,
`test_a_marked_removal_s_hold_checks_end_within_its_read_s_guard_age`,
`test_stale_tmp_unlinks_only_by_a_read_within_its_age_after_its_checks`). A relative root or a directory that no
longer resolves under its root fails the step. `--one-file-system` stops `rm` at another filesystem.
The mount check also keeps a directory that contains a bind mount on the same filesystem.

Every removal ends in one final check, and a new scan leads back to the same check. Before an unlink
(`stale-tmp`, `gocache-trim`), the cleaner looks at the name again through its directory's handle
without following a link and compares its device, inode, type, owner and age with what it judged
(`gocache-trim` judges no owner, as Go's own trim judges none); in `stale-tmp` the file's folder
must be where it was listed both before and after that look, and the folder's own mtime and ctime
must not change in between; then it looks at the file once more, the last look before the unlink
(a replacement within one tick of a coarse clock leaves the folder's times as they were). Then it checks the
run's budget and, in `stale-tmp`, the scan's age (of the two that have run out, the one that ran out
first decides); it unlinks only when all of them agree, else it leaves the file for the next run. A
lookup that fails other than with "not found" fails the step. `stale-tmp` reads `/proc` again when
the run waited on memory pressure after its scan, and at most 3 times: a file no scan stays fresh
for fails the step. A cached executable in `gocache-trim` (a directory) is walked for mounts first,
removing nothing (none once the budget is spent), and its final check comes after that walk, right
before the walk that removes it; one replaced as that walk began is kept by the check, failing
nothing. Before `rm` of a staged directory, the step's checks run at the final guard, and the guard
age and the budget are checked right before `rm` and again in `rm`'s own child just before it
starts. The budget is a soft limit: the cleaner stops an `rm` still running at the budget's end, as
main did, so a cleaner that stalls lets it run that much longer. An `rm` that failed is a failure
even when its path is gone afterwards, or when the cleaner's wait for it ran out as it ended
(`test_stale_tmp_checks_each_file_once_more_right_before_its_unlink`,
`test_stale_tmp_s_final_check_fails_loudly_keeps_its_folder_and_orders_its_deadlines`,
`test_gocache_trim_checks_an_entry_once_more_right_before_its_unlink`,
`test_gocache_trim_checks_a_cached_executable_after_its_mount_walk_and_sizes_no_link`,
`test_an_rm_s_result_is_what_it_did_whatever_its_parent_does`).

A directory marked as possibly partially removed stays quarantined. Before resuming removal,
the cleaner checks for mounts and uses a recent process scan that covers staging to check for
holders, including files held by inode. Root-only staging blocks new opens by path for other users,
but a process can still write through a file descriptor it opened before staging. A holder keeps
the item staged and is logged without failing the run. Once the hold checks pass, the scan's
deadline does not stop a resumed removal. The run's time budget still applies. The cleaner
checks for a running Bazel server before changing permissions and again before removal. If the
scan passed over an unreadable path, the cleaner also rechecks the staged entry's identity and
mounts at both points.
The scan can miss a file descriptor received after it ran, up to the start of `rm`.
The staged name records which step owns the directory and, for a Bazel output base, the location
of its server PID file within the directory. Recovery uses that record even if the configured roots
change. For an older name without that record, recovery checks only the directory's own
`server/server.pid.txt`, if present. An unreadable or invalid PID file keeps the directory
quarantined without blocking recovery of other directories. Only steps that stage what they remove
can appear in a name the cleaner writes. Recovery leaves a marked entry in staging if its name says
`gocache-trim`, `stale-tmp`, `docker` or `docker-volumes`
(`test_recovery_validates_the_step_in_marked_staging_names`).
When a tree needs write access before removal, the cleaner changes only directories. It does not
change file permissions, because a file in the tree can also be linked from another output base
(`test_bazel_removal_does_not_chmod_files_linked_outside_the_staged_copy`).
`bazel-orphans` checks the workspace after changing permissions, then marks the base immediately
before `rm`. Recovery can put an unmarked base back, or finish a marked removal even if `rm`
already deleted the workspace marker (`test_bazel_orphans_restores_a_base_interrupted_during_chmod`,
`test_bazel_orphans_recovery_finishes_a_partial_removal_without_its_marker`). A marked base whose
`DO_NOT_BUILD_HERE` still names a workspace that exists stays staged, and the run logs
`keep <path> staged at <name>: its workspace <workspace> exists (DO_NOT_BUILD_HERE names it), so its
rm may never have begun; it stays until a person removes it` without failing: a mark the guard
refused after, which could not be taken off, leaves a whole base marked. Only the workspace probe,
which runs apart from the cleaner, decides that the marker is gone, and only when it is not there
(ENOENT). Any other error reading it keeps the base and fails recovery
(`test_recovery_keeps_a_marked_orphan_whose_workspace_exists`,
`test_recovery_keeps_a_marked_orphan_whose_marker_lookup_fails`).

If the original name is free, a restore moves the staged directory back. If a different live
entry now takes that name, the cleaner does not rename over it, change it, or remove it. It
checks the staged copy instead, even if its Bazel workspace has returned. A fresh process scan
must cover staging. A hold by name or by inode, a mount that uses the staged tree, a Go build
or a Bazel server can keep it. Overlay mount options can still name an old path after staging;
such a name does not prove that only the replacement is in use. The cleaner logs why a held
or unreadable copy stays staged without failing the step for the collision. A process scan that
fails during that check fails the step and stops it, even when the run's time budget ran out while
it went: it puts back what it has not decided and checks no further collision
(`test_a_failed_read_in_collision_recovery_fails_its_step_and_the_step_removes_nothing_more`,
`test_a_failed_read_as_the_budget_runs_out_still_fails_recovery`).
If the step is stopping, a Bazel removal worker of the step is still running, or another guard has
already refused removal, the next run checks the copy
(`test_a_collision_waits_for_the_next_run_while_a_removal_worker_runs`). Only an entry whose staged
name records which step staged it can be discarded
(`test_bazel_orphans_collision_checks_the_staged_copy_not_the_replacement`,
`test_bazel_orphans_recovery_checks_the_staged_copy_not_the_replacement`,
`test_bazel_recovery_keeps_a_layer_named_by_an_overlay_before_staging`,
`test_bazel_recovery_keeps_a_tree_bound_outside_staging`).

Recovery can reuse its scan until the guard expires, unless it waits on memory pressure. A file
descriptor received after that scan can escape the check. The cleaner checks the replacement and
the staged copy's mounts again before changing permissions and before deletion. It logs the
discarded copy's allocated size. An interrupted discard stays quarantined and must pass the same
checks on the next run. A process scan that fails during the recovery at a run's start fails the
run, budget or not, and that recovery removes nothing more
(`test_a_failed_read_in_duplicate_recovery_fails_recovery_and_it_removes_nothing_more`). A scan the
budget alone cut short fails nothing: the copy waits for the next run.

Docker dates an image by when it was built, not by when it was pulled or last used. An image with no
`RepoDigests` exists only on this box and cannot be pulled again: tag it `:keep` if it matters. Each
`docker builder prune` walks every build record and takes tens of seconds even when it frees nothing.

**Anonymous Docker volumes** (`docker-volumes`). Docker makes an anonymous volume for each `VOLUME`
of a container's image, such as Postgres's data directory, and keeps it after the container goes
unless the container was run with `--rm` or removed with `-v`. On 2026-12-19 `/mnt/nvme` held 1,336
volumes that no container used, 638.9 GiB: 1,324 anonymous ones (579.2 GiB), most of them left by
agents' Postgres test containers, and 12 named ones (59.6 GiB). 333 of the anonymous ones (85.6 GiB)
had not changed for over 2 days. So the step removes an anonymous volume once nothing in it has
changed for 2 days (`AGENT_CLEAN_VOLUME_DAYS`, in `devbox/agent-clean`'s header; under 1, the step
refuses and removes nothing). It reads every entry of the volume's mountpoint with `lstat`, never
following a symlink, at the unit's idle priority, and takes the newest mtime or ctime; it stops at
the first entry under 2 days old. An entry on another filesystem keeps the volume (`mount`). After
that walk, right before each `docker volume rm`, it asks `docker volume ls --filter dangling=true`
again, so a container made since keeps the volume, and reads the mount table: a mount at or under
the volume's directory (the parent of `_data`, which Docker's local driver removes whole), a bind
mount of the same filesystem too, keeps it (`mount`). `docker volume rm` without `-f` refuses one
that a container takes after that. It removes one volume at a time and logs each with its size and
how long it stood unchanged. A volume removed by someone else since it was listed, which Docker
then answers "no such volume" for, counts as gone (`gone`). A removal that fails for any other
reason is counted (`failed`), the rest go on, and the run fails; so does a failed `docker volume
ls` or `docker volume inspect`, which removes nothing. A volume whose mountpoint is missing or
cannot be read is kept and logged with its name (`unreadable`), and, unlike the rest of this file's
checks, does not fail the run: one odd volume would otherwise fail every run, and alert, every 6
hours. A named volume is never removed: give a volume worth keeping a name (`docker volume create`,
`-v NAME:/path`). Neither is a volume of another driver, or one made with driver options (`--mount
...,volume-opt=...`), whose data is not in its mountpoint.

**The shared Go build cache** (`gocache-trim`). Go trims its cache itself only of entries unused
for 5 days, at most once a day. Without `-trimpath`, Go keys each package's compile by its absolute
directory, so every worktree adds its own copy of each package: on 2026-12-25 the shared cache on
`/mnt/scratch` held 1,193 GiB in 2,607,647 entries, every one used in the last 24 hours. The step
opens each configured root, and each cache, a part at a time from `/` with no symlink on the way
(a root with one on its path is refused, and said; roots are not resolved), checks Go's `README`
and `trim.txt` through the cache's handle (regular files, opened without blocking, so a FIFO in
place of one holds nothing up), refuses a cache with a filesystem mounted at or under it when it
starts (`/proc/self/mountinfo`; a mount made after needs root in the host's mount namespace, which
no session or agent box has), and after that works only through the handle. Each directory it opens after that (each subdirectory, and each
inside a cached executable) is opened by `openat2` with `RESOLVE_NO_XDEV`, so the kernel refuses a
mount crossed at the open, and checked by its handle to be on the cache's own mount (`mnt_id` in
`/proc/self/fdinfo`): a bind mount of the same filesystem is caught with no path to compare, and a
directory on another mount is kept, counted (`mount`) and fails the step. `gocache` itself is opened from its
root's handle the same way and must be on the root's mount, so a cache bound there from elsewhere
is refused, and said. Every entry of a cached executable, files too, is opened and checked, removing
nothing, before any of it goes, so a mount anywhere in one, a bound file too, keeps it whole. A
directory that becomes another mount after that walk (a bind moved in by a rename) stops the
removal: the entry is kept, counted as a mount, and said "kept whole" when nothing had gone yet,
or "partly removed" with how many entries went before it; a bound file moved in shows as an unlink
that fails with EBUSY, and counts the same. Go makes the entry again, and nothing outside the
cache is touched. The line names what it met, a file or a directory. A first pass reads every
entry. Then passes remove entries, oldest first: each entry unused for 25 hours, picked as Go's
`trimSubdir` (`cmd/go/internal/cache`) picks one (its mtime before the cutoff, so one at the cutoff
stays), a day past the limit at a time; then, judged from what those passes left, while the
entries would take more than the cap on disk (`st_blocks`), an hour of the oldest at a time, up to
the minute of mtimes that brings the cache under the cap. So a run
stopped at its budget has removed no entry while an older one stays, but within a day for the age rule's
passes, which are a day wide, and within an hour for the cap's. Neither
rule removes an entry Go marked used within the 3-hour floor; when the rest is inside it, the cache
stays over its cap, and the step says so (`floor` in the log's keeps) without failing. It also says
so when entries were used again, or removed by another, after its first pass, and the next run goes
on. A dry run's figures for the cap are an estimate: it cannot see an entry used later. And when
the oldest cap candidates vanish before their pass, a run can remove less than it could; it says
the cache is still over its cap, and the next run takes the rest. Unlike Go's `trimSubdir`, which judges an `-a` or `-d` symlink by its target's age and unlinks
it, the step keeps a symlink: Go makes none there, and a cleaner run as root follows no link a
session could plant.

Right before it removes an entry, the step reads its mtime again through its directory and keeps
one a go command has used since (`refreshed` in the log's keeps). That leaves the window Go's own
trim has: a go command that looks an entry up in the moment between that read and the removal
loses it and fails once, and run again it builds the entry anew. Each pass works with 16 processes
at once, one subdirectory each (`AGENT_CLEAN_GOCACHE_WORKERS`): on 2026-12-25 an unlink there waited
on XFS's deferred inode inactivation, and one at a time ran at about 23 files a second, 16
processes at about 3,000. Once the budget is spent no worker starts another entry, and one still in
a removal 5 seconds later is killed and reaped; each worker also dies with the run
(`PR_SET_PDEATHSIG`). A file entry goes in one `unlink`; a cached
executable's directory goes by a walk of handles that removes its files and then it, refuses a
directory on another device, and keeps one that is not the directory its listing read (`moved`),
so a run killed in that walk can leave that one entry part removed,
which Go reads as a miss. It never removes a subdirectory: `go clean -cache` does, and Go makes
them only when it opens the cache, so the builds that wrote entries during that 33-minute delete
on 2026-12-17 failed. A subdirectory it cannot open (a symlink in its place) is kept and fails the
step, and so does a worker that fails or exits with a status other than 0. A floor under 3 hours,
an age limit under the floor, a negative cap or no workers is refused, and the step removes
nothing. For each cache it says what the age rule removed, what the cap removed and how long ago
the newest of those was used, and what the entries take after.

For `session-tmp`, `devbox/session-scratch-reap` removes a session's directory sooner: by whether
the session is still alive, not by age. Run it with `--dry-run` first.

A `--disk_cache` directory a repository's `.bazelrc` names, or an output base it moves with
`--output_user_root` or `--output_base`, is outside the roots above: point `AGENT_CLEAN_BAZEL_ROOTS`
at it. Each step's roots can be set the same way (`devbox/agent-clean`'s header names the settings).

Use `--bazel-workers=N` with `--apply bazel` or `--apply bazel-orphans` to set how many separate Bazel directories can be
removed at the same time (1–16, default 1). Bazel removal workers run at nice 19 and I/O scheduling
class idle; if either priority cannot be set, the run logs it once and continues. Use
`--bazel-batch=N` to set how many directories are staged before each batch's first process scan
(1–200; the default is the shared batch setting). Workers check the process scan's age and the
Bazel server again before changing permissions or removing a directory. The cleaner puts back a
directory the worker refuses before removal. The workers share the run's lock and deadline. If the
deadline expires, the cleaner sends `SIGKILL` to each worker group and waits at most one second for
the workers to exit. It leaves partial removals quarantined. A command still in the kernel keeps the
lock until it exits.
If the cleaner cannot track a worker, it stops without running later cleanup steps.
When using these options, the cleaner reports how many directories it staged or resumed and removed
in each batch. Neither option changes the dry run.

`bazel-orphans` bounds each workspace check to two seconds, and a check cut by that timeout keeps
the base and fails the step, before staging, after it and at the `rm`, in a removal worker too: the
lookup hung, and the next run's would too (`test_bazel_orphans_keeps_a_base_when_the_workspace_probe_stalls`,
`test_a_workspace_check_its_own_timeout_cut_fails_the_run_at_each_check`); a check the run's time
budget cut is the budget's. It checks again just before
removal (`test_bazel_orphans_rechecks_the_workspace_after_chmod`). The full `bazel` step stays by hand:
it can discard reusable outputs of workspaces that still exist, and it can remove the shared Bazel caches.
`all` uses the full `bazel` step rather than running both.

## Every 6 hours, as root (`agent-clean.timer`)

`agent-clean.timer`, a system timer, runs `agent-clean docker-volumes gocache-trim session-tmp
scratch-mktemp stale-tmp bazel-orphans cache-dirs --apply` as root at 00:00, 06:00, 12:00 and 18:00 in the box's time zone, plus up to 10
minutes, and catches up a run missed while the box was down. Each run may take 5 hours
(`TimeoutStartSec`), and stops itself at 4 (`AGENT_CLEAN_BUDGET_SECONDS=14400`, set in the unit): past
its budget it starts nothing new (no step, folder, volume, file, walk, read of `/proc`, `chmod`, `rm`
or git call), a walk, read of `/proc` or `rm` under way stops, the cleaner tries to restore what a step
staged and has not decided, each step says what it left ("session-tmp: time budget reached; 12 folders left for the
next run"), and the run exits 0 unless a check failed (a guard that ran out before the budget did is
such a failure, and so is an `rm` that failed or could not start, whenever it came back: only an
`rm` the budget stopped, or one not started because the budget was spent, is the budget's;
`test_a_removal_s_outcome_is_told_by_what_happened_not_by_the_clock_after`). A `chmod` or `rm` starts
only before the budget ends, and the cleaner stops one still running at the budget's end; the budget
is a soft limit, so a cleaner that stalls lets it run that much longer, as before
(`test_a_removal_s_commands_start_and_run_only_within_the_budget`). What can still run past the budget is a Docker call (10 minutes at
most), moving back what was staged, and the run's record and notice. A read of `/proc` runs in a
child process, in a process group of its own, which is killed at 10 minutes
(`AGENT_CLEAN_GUARD_SECONDS`) or at the budget, the namespace readers it started too: the read is
then not complete, its step removes nothing more and tries to restore what it staged, and past the 10
minutes the run ends, failed. The budget is checked between operations; a single directory read or a
single process's thread scan may finish past it, bounded by the unit's `TimeoutStartSec`. A run
interrupted in between (a SIGTERM, an error) tries to restore each undecided staged folder.
On 2026-12-19 a run with no budget walked one session-tmp folder of about 217,000 directories for
3.5 hours, saying nothing, and systemd stopped it at 5 hours. While a run says nothing for 60 s
(`AGENT_CLEAN_PROGRESS_SECONDS`), it says what it is doing and how far it has got ("still session-tmp:
walking ..., staged, for the inodes processes hold: 600 s, 81234 entries"). `docker-volumes` runs
first, and `gocache-trim` second: a later step that pauses out on memory pressure, or runs out of
the budget, would otherwise keep them from running at all. `cache-dirs` runs last: it walks each
cache directory it may remove, and what it leaves at the budget waits for the next run.

**One walker at a time, and never at others' expense.** A run's steps go one after another, and an
`--apply` run takes an flock on `/run/agent-clean/run.lock`, in a directory only root may write: a
second one, the timer's or one by hand, says so and exits 0. A run with a lock file of its own
(`AGENT_CLEAN_LOCK`, another file by device and inode, whatever its path spells) takes
`/run/agent-clean/run.lock` too, unless it also has a staging directory of its own
(`AGENT_CLEAN_STAGING`): the staging directories hold every run's entries. On 2026-12-25 a
fixture run with only its own lock moved back four Bazel output bases that the timer's live run had
staged (`test_a_run_with_a_lock_of_its_own_takes_the_shared_lock_too_while_it_uses_the_shared_staging`,
`test_a_lock_spelled_like_the_shared_one_that_opens_another_file_still_takes_the_shared_one`). Each
`rm` the run starts as root, of a staged tree, and each Bazel removal worker keeps the run's lock
until it exits, so a run killed during an `rm` leaves the lock held while that `rm` runs on
(`test_every_rm_a_run_starts_keeps_the_runs_lock`). The `rm` of the git record of a worktree the run
removed does not get the lock. It runs as the repository's owner, from a `PATH` that user controls,
and a program holding the run's open lock file could release the run's flock (`LOCK_UN`) while the
run still held it (`test_a_command_run_as_a_repositorys_owner_gets_no_fd_of_the_runs_lock`). As
root, every command a run starts (`rm`, the Bazel workers and their `ionice`, `docker`, `runuser`)
finds its program in `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, the `PATH` the
unit sets, never on a `PATH` the run inherited: a run by hand can inherit one with a directory a user
writes (`test_a_run_as_root_finds_its_commands_in_the_system_directories_alone`). A process of uid 0
reads no setting for that `PATH`: `AGENT_CLEAN_PATH` counts only in a test process that is not root
(`test_a_process_of_uid_0_never_takes_its_commands_path_from_agent_clean_path`). The script runs on
`/usr/bin/python3`, never on a `python3` the caller's `PATH` finds
(`test_the_script_runs_on_the_system_python_whatever_python3_a_path_names`), and that interpreter runs
isolated (`-I`), so a module of the caller's `PYTHONPATH` or user site directory, a `sitecustomize.py`
of theirs included, is not loaded (`test_a_direct_run_loads_no_module_from_the_callers_python_path`).
`gocache-trim` starts no commands. It removes cache entries in place in forked workers. In a root
run, `command_env()` supplies that `PATH` to commands started through `run()`, including in a worker
(`test_gocache_trim_starts_no_command_so_none_can_take_a_path_the_run_inherited`,
`test_gocache_trim_worker_command_env_uses_the_runs_fixed_path`). Each worker runs in a fork of the
isolated interpreter, using the standard library alone
(`test_gocache_trim_runs_isolated_and_the_script_imports_only_the_standard_library`). A dry
run removes nothing and takes no lock. A run reads `full avg10` from `/proc/pressure/memory` before
removing each staged directory, before walking each Docker volume it considers for removal, before
walking each cache directory, before `cache-dirs`' search, every 500 entries that `stale-tmp`, `docker-volumes` and `cache-dirs`
walk (the walk of a staged cache directory too; a wait makes the read of `/proc` a removal
would rest on stale, so it is read again and the walk's inodes checked against it), every 500 looks of `cache-dirs`' search
(two for each entry: as it is listed and as it is looked at), and before each subdirectory `gocache-trim` starts in a pass. While pressure is over 10, or
the run cannot read it as a finite share from 0 to 100,
the run sleeps 15 s and reads again, up to 20 minutes in all for the run. Past that the step
stops, logs "paused out on memory pressure", and keeps everything it had not yet decided, and the
run ends: no later step runs, and the run fails and posts in `#fleet-alerts`. The unit runs at
`Nice=19`, `IOSchedulingClass=idle` and `CPUSchedulingPolicy=idle`, with `MemoryHigh=8G`, so the
page cache and slab its walks and removals fill are reclaimed before any other process's memory. The lock,
the thresholds and the cap are settings (`devbox/agent-clean`'s header).

Root runs a root-owned copy: `installers/agent-clean-timer.sh` copies `devbox/agent-clean` to
`/usr/local/sbin/agent-clean` and the units to `/etc/systemd/system`, with a drop-in naming the box
user, through `sudo -n`, on a box with `/mnt/scratch/<user>` only. `devbox/install.sh` runs it, and
so does every update (below). To stop the timer, mask it (`sudo systemctl mask --now
agent-clean.timer`); the installer leaves a masked timer alone, and arms a disabled one again. It
also writes `/etc/needrestart/conf.d/60-agent-clean.conf`, so needrestart, which unattended-upgrades
runs after each upgrade, lists `agent-clean.service` and never restarts a run: on 2026-12-25 one
did, mid-step. A run reads everything again when it starts, so it takes a new library at its next
start.

Each step but `docker-volumes`, which goes by Docker's record of which container uses which volume,
and `gocache-trim`, which removes single cache entries Go builds again when they are missing, reads
`/proc` once as root before it removes anything, and stops, removing nothing more,
when that read did not finish, read fewer than 1,000 processes or 10,000 open files (blind), or took
longer than 10 minutes (stale). Before its `rm`, a directory is staged: moved, never over anything,
into `.agent-clean-staging` at its filesystem's root mount. Root owns this directory and sets mode
`0700`. Non-root processes cannot open staged entries by path through it, but can receive file
descriptors through a socket. A descriptor queued on a Unix socket (`SCM_RIGHTS`) is invisible to any
`/proc` scan while in flight. Ordinary removals and recovery can both miss a descriptor received
after their last scan. Host root processes can still enter staging by path between the scan and
removal and lose their working directory. `scratch-mktemp` stages up to 200 directories per batch;
`session-tmp` and the other directory steps stage up to 20.
`AGENT_CLEAN_QUARANTINE_BATCH` overrides these limits. Each name carries its whole old path, and the
run that staged it: its pid and that process's start time, in base 36. The start time takes its room
from the name's random part, so the name is no longer than one without it, and every path that fit
before still fits (`test_a_staged_name_carries_its_run_and_takes_every_path_a_name_without_it_took`).
One `/proc` read begins after the last move and decides the whole batch: which directories to
remove and which to move back. The read per batch limits `scratch-mktemp` throughput, so the larger
batch shares that cost across more directories without increasing the run's time budget or the
guard age. `stale-tmp` unlinks files in place; its 5,000-file batches count removals for logging,
not for `/proc` reads. Each staged directory is walked once in a run, after the judging read, for
an object a process holds by its inode. Later reads are checked against the inodes that walk kept,
with no new walk. A walk that passes 10 minutes
(`AGENT_CLEAN_WALK_SECONDS`) leaves its directory staged, its walk where it stopped, and the step
decides the rest of the batch and goes on; at the step's end that walk goes on from where it
stopped, with what is left of the budget (it holds no handle in the folder while it waits: the
directory it stopped in is listed again, the names it had looked at passed over). A newly staged
directory is cleared for removal only against a read begun after its move, with no wait on memory
pressure since it began, and still within its guard age: 60 s, or the step's first read's time and
half again plus 10 s when that is longer, or the same for a later read that took longer than that.
Each removal of a directory a step judged, by a Bazel removal worker or not, checks the guard age
again right before `rm`, after any permission change and after the rename that marks a
`bazel-orphans` removal as begun (a mark the guard refuses after is taken off again), and once more,
with the run's time budget, in the `rm` child right before it runs `rm`. A directory whose guard
expired by then goes back, and the step fails, with "the removal guard of <path> expired before its
rm began" in the journal
(`test_a_directory_whose_guard_expires_before_its_rm_goes_back_and_its_step_fails`,
`test_a_bazel_worker_whose_guard_expired_fails_its_step`,
`test_a_bazel_orphans_worker_whose_guard_expires_in_its_mark_puts_it_back`,
`test_an_rm_whose_guard_runs_out_as_it_starts_does_not_start`,
`test_an_rm_does_not_start_past_the_run_s_budget_either`). When the guard and the run's time budget
have both run out, the one that ran out first decides, from one reading of the clock: the budget
alone fails nothing, a guard that ran out first fails the step, also when a server or workspace
check stops for the budget, and when a Bazel removal worker is stopped at the budget before its
`rm` began, and when a staged duplicate's walk in recovery stops at the budget after a read that was
past its guard age as it came; a hold on what a walk listed, finished or parked, still keeps it
(`test_a_guard_that_expires_before_the_budget_fails_its_step_at_the_rm`,
`test_a_read_stale_before_the_budget_runs_out_fails_recovery`,
`test_a_check_s_budget_stop_after_its_guard_ran_out_fails_for_the_guard`,
`test_a_worker_stopped_at_the_budget_after_its_guard_ran_out_fails_its_step`,
`test_a_duplicate_s_read_stale_as_it_came_fails_recovery_when_its_walk_meets_the_budget`,
`test_a_hold_a_parked_walk_listed_keeps_a_candidate_past_its_guard`).
A run stopped in between (systemd's SIGTERM, an error) tries to restore each undecided directory.
A collision leaves the copy in staging for recovery. Before removal the cleaner adds `removing-` to
the staged name, or `discard-` if a replacement already exists. Every mark and every rollback of one,
in every step, serial or in a Bazel removal worker, and in recovery's discard, goes through one record
of where the directory is (`Mark` in the script): under its mark, its `rm` started or may have, its
mark off, or its mark unable to come off. A directory whose `rm` never starts (a refusal, the guard
run out before `rm`'s exec, the time budget spent, `rm` that could not start, a SIGTERM), serial in
every step, or in a Bazel removal worker that refused, moves back from where that record says, and
one whose `rm` may have started keeps its mark: its exec got past the kernel's point of no return,
which the run reads in the child's flags (`PF_FORKNOEXEC`), even if it then failed before `rm`'s
code ran, as that cannot be told apart. The mark comes off in staging before the directory moves
back. A way back that is taken (its name made again, as Bazel makes an output base again) is a
collision: the whole tree stays at its staged name, unmarked, with no failure of its own, and
recovery checks it as a duplicate. A way back blocked by a part its owner replaced with a file or a
symlink keeps the whole tree at its staged name, unmarked, said, with no failure of its own; it is
never discarded for that, nothing moves through the symlink or over the file, and a later run moves
it back once the way is clear
(`test_a_refused_removal_whose_parent_was_replaced_stays_unmarked_for_the_next_run`,
`test_a_removal_the_budget_stops_before_its_rm_whose_way_back_is_blocked_fails_nothing`,
`test_recovery_keeps_a_leftover_whose_way_back_its_owner_blocked_until_it_is_clear`). One whose mark
cannot come off there (an I/O error, its staged name taken) fails the step and moves back from its
marked name, and one that cannot move back from there either stays marked
(`test_a_refused_removal_whose_mark_cannot_come_off_in_staging_still_goes_back`). A Bazel removal
worker's parent cannot see the worker's mark: when the worker refused, the parent looks for the mark
(one it cannot look up counts as there unless the staged name is), takes it off and moves the
directory back (`test_a_worker_s_parent_that_cannot_look_up_its_mark_still_takes_it_off`). As on
main, a worker that ends otherwise before its `rm` (killed at the budget or by a stop, or its `rm`
could not start), and a SIGTERM between its parent's mark and the worker's start, leave the
directory where it is: under its mark, which the next run finishes under a current guard, or staged,
which the next run moves back. One table test meets each of these removals with each failure: the
mark's rename failing or a stop as it returns, the mark not coming off (an I/O error, its staged
name taken) after `rm`'s child refused, a stop as `rm`'s child is to exec, before `rm`'s exec, and
after it (a stand-in for `rm` having taken part of the tree), a refusal, a refusal after the
directory's name was made again, and an `rm` that cannot start; in each the step fails, no whole
tree stays marked but in those worker cases, and the next run, with a discard's replacement there
and with it gone, leaves each whole, finishes it, or discards it as a duplicate
(`test_no_rollback_leaves_an_intact_tree_under_a_removal_mark`). A SIGTERM's stop is held back from
before the mark until `rm` starts or the directory is back, for a serial `bazel-orphans` removal too
(its mark comes right before `rm`), but not while a Bazel tree's `chmod` runs, then raised; as on
main, it is not held back for a Bazel removal worker. A stop held back when the run last looks,
right before `rm` starts, starts no `rm`, takes the mark off, and the step's failure is the stop,
with its sender. A stop that
comes after that look lets `rm` start when `rm`'s child passes its own last check right before exec
(one that refuses is a refusal, and the stop is raised once the directory is back), then kills it,
and the mark stays, also when the stop is raised as the run lets it through
(`test_recovery_keeps_the_mark_of_a_discard_whose_rm_ran_when_a_stop_comes_as_it_starts`,
`test_a_serial_bazel_orphans_removal_a_stop_meets_before_its_rm_leaves_no_mark`). A stop that comes
while any command starts waits until it has started, then kills and reaps it. SIGTERM is taken from
before staging recovery: one sent during it stops
recovery, which takes back the `discard-` mark it wrote on a staged duplicate before its `rm`, and no step runs. Recovery
takes that mark back, for every step, whenever the discard's `rm` never starts (a refusal, the guard run out before
`rm`'s exec, the budget, an `rm` that could not start, a stop, also one as the rename that marks it returns), so the
next recovery judges the staged directory again
(`test_recovery_takes_back_the_mark_of_a_discard_whose_rm_its_guard_refuses_to_start`). The one exception: a
`discard-` mark that cannot come off (an I/O error, its staged name taken) stays, the recovery fails, and the next
run finishes that discard under its other guards, without the tag and age checks a cache directory's discard has
before its mark, while its replacement is there (see the known limits below). A later run checks these entries
again before resuming removal and never restores a possibly partial tree. For unmarked entries it
tries a restore and checks any collision as described above. Recovery touches no entry of a run
still going, marked or not, whatever lock that run holds: a live process other than the recovering
run, with the pid and start time in the name, keeps the entry staged. One that has exited does not,
whether or not its parent has reaped it. A process whose state cannot be read keeps the entry too,
and fails the run; the run's notice gives the pid and the error whole, also in its short form when
many steps fail too, and shortens a long path in its middle to fit
(`test_a_notice_shortens_the_path_of_a_long_recovery_cause_and_keeps_its_pid_and_error_whole`,
`test_a_notice_cut_short_for_many_failed_steps_keeps_the_pid_and_error_of_a_failed_recovery`). An older name with the pid alone
has only the lock (`test_recovery_leaves_what_a_live_run_staged_whatever_lock_it_holds`,
`test_recovery_tells_a_gone_run_from_a_later_process_with_its_pid`,
`test_recovery_moves_back_what_a_run_staged_once_it_has_exited_though_nothing_reaped_it`). The step
logs the age limit on its process scan. The floors and limits are settings (`devbox/agent-clean`'s header).

Known limits. Besides the Bazel worker cases above that are as on main, the removal marks hold for
what happens on a box in ordinary use: agents making, writing, holding, removing and making again
their own trees (Bazel making an output base again at the same path), a SIGTERM from systemd at any
moment, and the time budget running out. The staging directory is root's, mode 0700 (`staging_for`
makes it so, and `staging_trusted` refuses any other), and every name in it carries the run that
made it and a random part, so only that run's own renames make or take its names. Past that, these
sequences are out of scope, as each needs a disk fault, a broken system or a root process other
than `agent-clean` writing into staging; what each leaves is said, and nothing whole is removed
without a current guard:
- An I/O error as a Bazel removal worker's parent looks up the marked name after the worker refused,
  with another entry at the staged name: the parent moves that entry back and leaves the tree under
  its mark; the next recovery removes it under a current guard.
- A `bazel-orphans` worker whose mark finds its marked name taken: the parent moves the entry there back,
  and the tree stays staged; recovery discards it as a duplicate.
- A refused removal whose mark cannot come off (an I/O error, its staged name taken) and whose way back
  is taken too, or a recovery discard whose mark cannot come off: it stays under `removing-` or
  `discard-`, said, and the step or recovery fails; the next recovery removes it under a current guard,
  or, for a discard whose replacement is gone, fails until that name is taken again.
- A staged tree removed from staging by another process while its worker runs, which then refuses:
  its rollback fails once (the tree is gone).
- An `rm` that cannot start, then a discard mark that cannot come off: as the third item.
- `pidfd_open` failing (too many open files) after a worker started: the run kills and reaps it, and
  the tree stays under its mark; the next recovery removes it under a current guard.

Each run appends one JSON line to `/var/lib/agent-clean/log.jsonl`, but one that finds the lock held,
or cannot take it, writes none and says so in the journal. The line has each step's removals, bytes,
keeps by reason (`held`, `recent`, `unknown`, `mount`, ...) and first failure (`error`, or `null` if
there was none). For `bazel` and `bazel-orphans`, `passed_over` lists the unreadable paths the scan proved were on
other filesystems; the run prints them too. The line also records which directories `stale-tmp`
did not enter and why, the free and total bytes of `/mnt/scratch` and `/mnt/nvme` before and after,
what came of the run's notice (`told`), and whether the run reached its time budget (`budget_reached`).
`journalctl -u agent-clean` has every line it printed.

A step that raises, or a run systemd stops at its time limit, tries to restore what it staged and had not decided, still writes its line with the error, and sends a notice; the run exits 1.

It speaks only when the run fails or either disk has under 300 GiB free after it, as the removed
15-minute pass did for a disk under its floor: it posts in `#fleet-alerts` (below), as program
`agent-clean`, under `agent-clean/<host>/failed/<run>` for a failed run and
`agent-clean/<host>/disk-low` for low disk. The run is systemd's `INVOCATION_ID`, or the run's start
time when systemd did not provide one. The sink posts separate failed runs separately, and
deduplicates repeated low-disk notices and retries published on the same UTC day. It sends nothing
to the box's sessions. It posts through the box user's own copy
of the helper, `~/.dotfiles/scripts/fleet-alert`, with the message on its stdin. Root runs the
helper as the box user, through `runuser` in a clean environment of that user's whose `PATH` holds
`/usr/bin`, where `gcloud` is, never as root, so it takes the default route (below) and publishes
with that user's Application Default Credentials. What came of a notice is said, as for the daily
sweeps (below), and the log's `told` is the message, or starts `COULD NOT POST: ` when it was not
posted. No notice fails the run.

**Where notices go.** Both timers post in Slack's `#fleet-alerts` through `scripts/fleet-alert`,
each as its own program (`agent-clean`, `box-cleanup`): dispatch://INFRA-7300's approved R2 has
alerts reach each fan through Slack, and no alert route names a fan's role. The alert sink posts a
notice as `agent-infra alert from <program>: <message>`, once per key and UTC day.
`superfans/alert-areas.yaml` in theorem-labs/agent-infra gives each program
its fan: the box's owner, the cloud fan, whose area is the infrastructure that agents run on, VMs
among them, and which holds the reset of the dev box (dispatch://INFRA-7300/spec, approved at
version 13).

The route is the helper's default: the alert sink's topic, published as the account the sink lets
publish, the two values theorem-labs/agent-infra's `omp-session-sql/failed.sh` names, so a box
posts with nothing installed. `FLEET_ALERT_TOPIC` and `FLEET_ALERT_PUBLISHER` override them for
another deployment. The helper counts each notice it could not post in its user's refusal log,
`~/.local/state/fleet-alert/refusals.log` (one line each: when, the program, the key and why), and
its `NOT POSTED` line names the count.

Until this change both timers sent over Envoy to `notifications.role.lead-box-health`, the role of a
standing lead that ended (dispatch://INFRA-2397), which no session held, and then to a fixed
session that had ended: the hub answered the one 202 and the other 404, so their notices reached
nobody.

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
adds or deletes a timer takes effect without running `devbox/install.sh` again. Last it runs
`installers/agent-clean-timer.sh`, which copies the script and units an update changed and arms
`agent-clean.timer`. Nothing arms the removed `box-cleanup-caps.timer` again.
