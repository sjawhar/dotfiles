# Cleaning the dev box's disks

An agent cleans this box by hand, with `devbox/agent-clean`. This file says what it removes, what it
keeps, and how to run it, biggest first. Two timers run on their own: `agent-clean.timer`, which
runs eight of its steps as root every 6 hours, and the daily temporary-file sweeps, both at the end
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
- **a Docker image a container, running or stopped, uses, as its image or mounted (`--mount
  type=image`), one tagged `:pin` or `:keep`, and the newest image of each repository**, whatever its
  age (a repository is a reference without its tag or digest: `agentbox`, `localhost:5000/x`; an
  image with references in several repositories stays while it is the newest of any one), an image
  whose references have changed in the last 7 days of the step's own record, an image that is no
  longer superseded when the step reads it again right before its removal, one whose records the step
  does not take as one group (`records`, a conservative filter) and one Docker refuses, every image not
  yet removed once a
  container mounts one by any name but its full ID (alone, or in a digest name `r@sha256:<ID>`), a name
  Docker shows for two repositories is there (below), or Docker gives an answer the step cannot take
  whole, and every image where Docker keeps its images in its classic store;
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
| `docker` | build records unused for 7 days (`docker builder prune`); then, only where Docker keeps its images in containerd, each superseded image and each image with no reference, by its full ID, with `docker image rm --no-prune`, never `--force`, and never `docker image prune` (below) | no container, running or stopped, uses it, as its image or mounted, it is tagged neither `:pin` nor `:keep`, in each of its repositories another image comes after it (first seen there later, or first seen with it and built later by Docker's `Created`), Docker takes it by its ID (its records are of one repository, with one tag at most), and its references have been as they are for 7 days or more, all by the step's own record (`/var/lib/agent-clean/docker-images.json`), never Docker's tag times. Never the newest image of a repository, whatever its age. A failed Docker query, or an answer or record its strict reader cannot take whole (below), fails the step: no more image goes in that run and nothing of that read is written to the record, as with a mount whose image cannot be told; an image no longer superseded when it is read again right before its removal stays, and so does one Docker refuses, with Docker's words |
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
before removal. If it had to wait or the process scan is older than its guard age (60 s, or one and
a half times the first scan's duration plus 10 s when that is longer), it scans and checks again.
A read that fails its floors or freshness stops the step. A relative root or a directory that no
longer resolves under its root fails the step. `--one-file-system` stops `rm` at another filesystem.
The mount check also keeps a directory that contains a bind mount on the same filesystem.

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
`test_bazel_orphans_recovery_finishes_a_partial_removal_without_its_marker`).

If the original name is free, a restore moves the staged directory back. If a different live
entry now takes that name, the cleaner does not rename over it, change it, or remove it. It
checks the staged copy instead, even if its Bazel workspace has returned. A fresh process scan
must cover staging. A hold by name or by inode, a mount that uses the staged tree, a Go build
or a Bazel server can keep it. Overlay mount options can still name an old path after staging;
such a name does not prove that only the replacement is in use. The cleaner logs why a held
or unreadable copy stays staged without failing the step for the collision. If the step is
stopping, or another guard has already refused removal, the next run checks the copy. Only an entry
whose staged name records which step staged it can be discarded
(`test_bazel_orphans_collision_checks_the_staged_copy_not_the_replacement`,
`test_bazel_orphans_recovery_checks_the_staged_copy_not_the_replacement`,
`test_bazel_recovery_keeps_a_layer_named_by_an_overlay_before_staging`,
`test_bazel_recovery_keeps_a_tree_bound_outside_staging`).

Recovery can reuse its scan until the guard expires, unless it waits on memory pressure. A file
descriptor received after that scan can escape the check. The cleaner checks the replacement and
the staged copy's mounts again before changing permissions and before deletion. It logs the
discarded copy's allocated size. An interrupted discard stays quarantined and must pass the same
checks on the next run.

**Superseded Docker images** (`docker`). Each build of `agentbox` or a worker image, and each pull
of a new tag of one, leaves the image before it behind. On 2026-12-27 at 19:57Z `docker system df`
read 1,027 images, 1.253 TB, 833.4 GB of it reclaimable, and a dry run at 19:58Z of the rule before
this one, which went by Docker's times, selected 237 of the 1,004 images it lists: no container used
them, Docker said they were last pulled or tagged over 7 days before, and none was the newest image
of its repository. Their sizes add to 871.2 GB by Docker's size of each, which counts a layer two
images share in both; the layers no other image shares come to 231.4 GB by Docker's estimate
(`docker system df -v` at 20:00Z), so what the disk gets back is likely between the two, and only
`df` before and after can say.
A dry run that day of the rule before that one selected 70 tags of 65 images: it removed only the
tags a registry could give back, and kept every tag of a local build, a rule carried over from the
retired docker-cap. Now the step removes a superseded image whether a registry can give it back or
not, and keeps the newest image of each repository, whatever its age, a registry's too: the current
`agentbox` or worker image is never built or pulled again for this step.

The step removes images only where Docker keeps them in containerd (`docker info`'s DriverStatus
`driver-type io.containerd.snapshotter.v1`, Docker's default store since 29, and this box's): how
`docker image rm` of an image ID treats an image's records was read in Docker's source and probed
there only (Docker 29.9.3, 2026-12-27). In the classic store (a DriverStatus without containerd's, or
none at all, as the `vfs` driver gives) the step says so and removes no image;
`docker builder prune` still runs.

**The step's own record, not Docker's tag times.** Docker's times do not tell when a tag came to an
image: its classic store dates no pull or load that moves a tag (a rollback among them), it gives an
image one `LastTagTime` for all its tags, and an image's `Created` is what its configuration says, a
year ahead or Go's zero time as readily as the truth. So the step keeps its own record,
`/var/lib/agent-clean/docker-images.json` (`AGENT_CLEAN_DOCKER_RECORD`; mode 0644, in the unit's
state directory, so a user's dry run reads it): for each image ID, its references and when the step
first saw the image with exactly those, and in each of its repositories, when the step first saw it
there with no reference there it has gained since; and the ID of the Docker engine whose images it
saw (`docker info`'s, kept in its data root). A record of another engine (another `DOCKER_HOST`, a
new data root) gives no age: each image is first seen now, and the record becomes this engine's. An
image's references are its records in Docker's store, `RepoTags` (an image pulled by digest has that
record there too); Docker 29.9.3 makes `RepoDigests` of them, and the step checks that it did. An
image's references in a repository leave out its `:pin` and `:keep` tags, so pinning an older image,
or tagging it in another repository, does not reorder the repository, and a repository where an
image has only pins is none of its. A pull or a tag that moves a reference changes the references of
each image it touches, whose clock starts again; in a repository, only the image that gained a
reference there is first seen there anew, so the image a tag left does not come after the one it
moved to: a rollback is first seen now, the newest of its repository and too recent to go.

A run with `--apply` writes the record, whole, after its first read, after each read right before a
removal, and after each removal; a read that fails writes nothing, so the record stays as the last
whole read left it. An image Docker no longer has leaves the record, so one loaded again (the same ID
and references) is first seen anew; and only then: an image the listing leaves out that Docker still
has (`docker image inspect` of each recorded image the listing does not show must say "No such image"
of it, asked of each listing before inspect) fails the step, as Docker's CLI lists no row of an image whose only record is a digest record
it cannot read the index of (`imageFormatTaggedAndDigest`, Docker 29.9.3), and such an image, dropped
and listed again, would be first seen anew, the newest of its repository. Before Docker is asked to remove images, they are first seen
then, their first sightings in their repositories as they were, so a run stopped before Docker's
answer (a SIGTERM, the time budget) leaves no age to an image Docker may have taken; one Docker
refuses keeps that, as Docker checks a container's use before each record it untags, and may have
untagged one before it refused. A removal that never starts (the time budget spent, `docker` that
could not start or failed before its exec, as in `run`'s own setup of the child, or the run's SIGTERM) leaves each image the age it had: the SIGTERM is held back
from before the clocks start again until `docker image rm` has started, and one held back when the
run last looks, right before the start, starts none, puts the ages back, and is then the step's
failure (Sol's review of b6732f6d: one that came in between left an image Docker never touched to
wait its days again). The ages come back with a second write of the record; where that write fails
(a full disk, say), the record on disk keeps the clocks started again, and the step fails and says
so: each of those images waits its whole age anew (Sol's review of e363d1a0). A dry run reads the
record and writes none. A record that is not
exactly what the step writes, or holds a time after now (the clock went back, and which image came
first cannot be told), removes no image and fails the step, as does any clock the final read takes
(when Docker answered it, or the clock read last of all) that is earlier than a time in the record,
and a clock read after Docker answered a read (right before the first read's write, or last of all
in the final read) that is earlier than when it answered: no image goes then, and nothing of that
read is written; at the first read the step keeps and counts no image, and at the final read the
images not yet removed count as `unread`.
Removing the file starts the record again. Remove it holding the run's lock, which each `--apply` run
holds until it exits, so the removal falls between runs: `sudo mkdir -p -m 0755 /run/agent-clean &&
sudo flock /run/agent-clean/run.lock rm -f /var/lib/agent-clean/docker-images.json`. A removal without
the lock is seen too, but in the moment between the step's last read of the file and its rename over
it: the step reads the record again right before it writes it (one removed while the first read asked
Docker about an image, in Sol's review of f5429d8d, got its ages back), and at the final read; when it
is not as the run read or left it (removed, or changed by hand, since), the step writes none, no more
image goes in that run, and the step fails. The next run starts from the file as it then is.

In each repository, an image comes after another when the record first saw it there later, or first
saw both there at once and Docker built it later (`Created`). `Created` orders only images first seen
together: those already on the box when the record starts, and those that come between two runs. A
`Created` that is missing, empty, Go's zero time, of 1970-01-01 (a reproducible build's fixed time) or
more than 60 seconds after the read does not tell when the image was built: among the images first
seen with it, such an image neither comes after another nor has another come after it, and it stays
(`no-created`; where none of those first seen with it has a `Created` either, none of them is known
the newest, and each is `no-created`). An image first seen there later still comes after it, and it
still comes after an image first seen there before it: the reproducible builds of `agent-session`,
`bb-storage`, `buck2-client` and `legion/ci` would otherwise stay for good. An image is superseded
when, in each of its repositories, another image comes after it. It goes when it is superseded, no
container, running or stopped, uses it, it has no `:pin` or `:keep` tag, Docker takes it by its ID
(below), and its references have been as they are for 7 days of the record (`recent` until then). An
image with no reference at all (dangling) needs only that age. **The first runs remove nothing:** no
image is old enough in the record until 7 days after the run that first saw it.
`AGENT_CLEAN_IMAGE_DAYS`, which ages the build cache, can raise those 7 days and never lower them. The
last line counts those that wait on the record's age, and their size by Docker's size of each, which
is what later runs remove, and those `no-created` keeps. Of the images on the box when the record
starts, the order is Docker's `Created`, which cannot tell a rollback made before the first run: an
older build that a tag was moved back to before then counts as superseded by a later build that
still has a tag in that repository, and goes once it is old enough in the record, unless a container
uses it. To keep an older image, tag it `:keep`.

**By full image ID, and only what Docker takes by it.** The step removes an image only by its full
ID, `docker image rm --no-prune -- sha256:<64 hex>`, up to 20 at a time; never with `--force`, and
never `docker image prune`. No reference reaches Docker from the step: none it could read as another
image's ID (it gives a tag `docker.io/library/sha256:<hex>` as `sha256:<hex>`), and none moved to
another image since the step read it. Docker itself, given the ID, then deletes the image's records
by their names (Docker 29.9.3's `imageDeleteHelper`, whose TODO is to delete them with their target),
so a tag moved to another image in that moment goes from that image, and that image with it when the
tag was its last reference; nothing outside Docker closes that moment. Given `sha256:<hex>`, Docker
29.9.3 also looks first for a record named exactly that (`resolveAllReferences`), and removes the
image that record names, whatever its ID: such a record on image A makes the removal of image B's ID
take A. Docker shows that record in `RepoTags` as `sha256:<hex>`, the same as a tag of Docker Hub's
`library/sha256`; so a reference that names an image ID, in that or any other form of that
repository, removes no image and fails the step. Given an ID, Docker deletes an image whose records
are one group (`getSameReferences`: of one repository, with one tag at most besides its digest
records there), and refuses most others before it untags anything ("image is referenced in multiple
repositories", probed). The step asks only for an image whose records are one group: any other stays
as `records`. This is a conservative
filter, not Docker's own test: Docker also takes some images whose records are not one group by this
reading, as when a literal `r:extra` record sits beside `docker.io/library/r:old` (Docker groups a name
`ParseNamed` does not take with the rest; Sol's probe of 649bf161 deleted one so), and the step keeps
those too. On 2026-12-28 101 of
the box's 1,055 images (160.0 GB by Docker's size of each) had records the step does not take as one
group, and stay as `records`. Docker
also refuses an image a container has as its image ("image is being used by running container",
which cannot be forced, or "by stopped container"); the step keeps it, says so with Docker's words
(`refused`), and fails nothing. The step counts only what Docker says it deleted.

**A name Docker shows for two repositories fails the step.** Docker shows a name without `docker.io/`
(and `library/`), so two full names can show as one, and by that name alone the step would order the
images of two repositories as one; rounds 21 to 25 of Sol's review each found one more spelling of
it. Each member below fails the read of an image the read sees (one its listing shows, or one in the
record or asked for that the listing leaves out, which fails the read as such), at the first read and the final one, and writes nothing of it,
so the record keeps what the last whole read saw (Sol's review of b6732f6d: `docker tag
localhost/r:old docker.io/localhost/r:cross`, shown as `localhost/r:cross` and written as a tag the
old image gained in `localhost/r`, put it after the new image there, and once the Docker Hub tag went
the next run removed the new one).

| Member (Docker 29.9.3) | Shown as | How the step sees it |
| --- | --- | --- |
| A Docker Hub repository whose path starts with a registry host (a first component `localhost`, or lower-case with a dot and no port, but not `docker.io` or `index.docker.io`): `docker.io/localhost/r`, `docker.io/reg.example/r`, `docker.io/127.0.0.1/r`, beside the registry's own `localhost/r` | `localhost/r` | each read asks `docker image inspect` for `docker.io/<repository>@<ID>` of each image and each such repository: before inspect, of those its listing rows show, and after it, of those of a reference or of a record with no tag (`read_twins`). Docker finds that digest name by any record of the image named for that repository, a tag, a digest record or a record with no tag, in whatever form the record is named (`index.docker.io/localhost/r:old` from `docker image load`, which a lookup of the tag misses, probed by Sol's review of f5c6aa9b), and by no record of the other repository (probed on Docker 29.9.3). After inspect, each tag inspect gave in such a repository, with no digest, is looked up by its own name, which Docker resolves to the registry's record alone, then reads the image's records anew: each answer is read as inspect's (a name `observe` fails there fails the read), and one of no image, of another, or of that image with other records than inspect gave, changed since inspect, and the read reads again (Sol's review of c352039b: asked only after inspect, a Docker Hub tag removed right after inspect answered was gone by the lookup, was written as a tag the old image gained in `localhost/r`, and the next run removed the newest image there; Sol's review of 794e4595: the lookup's answer, taken by its ID alone, gave the old image a `:keep` tag inspect had not, or the new one without the tag that ordered it, and the old image went). The two lookups do not bracket a Docker Hub digest record, or tag with its digest, made after the first and removed before the second (a pull by digest or `docker image load` makes one, `docker tag` neither): the step looks up no name with a digest as the registry's, as Docker finds a digest name by any record of its repository; nor one on an image whose listing shows no row of that repository (the image listed by a record of another, its digest records there rowless, below), removed after inspect. Sol's review of 794e4595 judged both outside the bar of an ordinary sequence: each needs a Docker Hub repository whose path starts with a registry host, by digest (a pull through the Engine API that keeps the qualified name, or an archive so named), removed within the read |
| A Docker Hub repository whose path starts with `docker.io/` or `index.docker.io/` (`docker.io/docker.io/r`, `docker.io/index.docker.io/r`), beside `docker.io/library/r` named in another form (`docker.io/r:1` or `index.docker.io/r:1` from `docker image load`) | `docker.io/r`, `index.docker.io/r` | a name Docker gives in another form than it shows it, with its own digest (a tag, the digest record `docker.io/r@<ID>`, or the record with no tag `docker.io/r`, given with the digest `docker.io/r@<ID>`): such a record may hide one of repository `r` that inspect gives as the same name, and the listing too or not at all (Sol's reviews of 5b4621e2, 1eaae1c6 and e363d1a0) |
| Two records Docker gives one name in `RepoTags` (`docker.io/docker.io/r:old` beside a record `docker.io/r:old`) | one name; the listing gives a row `r:old` for each record, and one more for the raw record (three rows, Sol's format probe of 06b7ca86); a digest or tagless pair (`docker.io/docker.io/r@<ID>` beside `docker.io/r@<ID>`, or `docker.io/docker.io/r` beside `docker.io/r`, under either prefix) has no row of its own: Docker's listing gives it no digest, and its CLI lists no name without a tag (Sol's format probe of c352039b), so an image with no other name has no row at all, and one with another lists only that | the row above fails it first, as Docker 29.9.3 gives the nested record its digest; behind it, a name the listing says more than once that is none of the image's references (below) fails it too, a second guard. An image with no row at all is one the listing leaves out: one in the record fails the read (`read_gone`), and one not in it is never read, and orders no other |

Not members, and why: `library/` and the legacy host `index.docker.io` (`docker.io/library/r`,
`docker.io/r`, `index.docker.io/r`, `library/r` and `r` all name one repository, shown as `r`); case
(a Docker Hub path is lower-case, so a host with a capital is a registry's alone, shown as it is); a
port (`localhost:5000/r` is no Docker Hub path); and a digest record beside a tag of its own
repository (one repository, which the listing gives no row of). **The cost:** while an image the step
sees has a member's name, the docker step fails every run, removes no image and writes nothing, until
that name is removed; its failure names the image and the name. An image the listing gives no row of
that is neither in the record nor asked for (a nested digest or tagless pair, or a digest record, with
no other name; `docker image load` can make one) is not seen: the step never reads, records or removes
it, and it orders no other, until Docker lists it, when it is first seen. The live box had none at dry35, nor at the
probes of rounds 22 and 23 (1,075 images, no repository of two).

The step compares names as Docker shows them: a name Docker gives without its own digest, a record
named in another form than `ParseNamed` takes, as Docker shows it (`docker.io/r:1` and
`index.docker.io/r:1` are `r:1`), as the listing and the removal's answer give them. A listing row is
a repository and a tag, its digest left out (`imageFormatTaggedAndDigest`), so the step compares it
with each reference's repository and tag (Sol's review of e363d1a0: one raw record
`r:old@sha256:<ID>`, listed twice as `r:old`, and two records `r:old@<D1>` and `r:old@<D2>`, failed
the read). Docker's own two rows of one raw record are read as one only where that record, alone of
the image's references, has that row (Sol's review of 06b7ca86: a raw `docker.io/a:old@<D1>` beside
`a:old@<D2>`, two rows `a:old`, was read as the raw record's two, and the image went). A name the
listing says more than once that is none of the image's references fails the step and writes nothing,
where the read reads that image: the first read reads every image, the final read the images to remove
and the images that came after them, so such a name on another image waits for the next run's first
read (the final read decides only the images it reads; Sol's review of b6732f6d). Docker gives two of
the image's records by one name in `RepoTags` and lists each as it shows it (`r:old`), so its
references cannot be told (Sol's review of 5b4621e2: read as of `docker.io/r` alone, it was first seen
in `r` anew once the other record moved); a record that went between the listing and inspect fails
the read so too. A record named by a repository and no tag (`docker image
load` of an archive named so, listed with the tag `<none>`) keeps its image (`records`), and orders no
other; one of a member's name above fails the read as the member does.

**Mounts.** `docker image rm` of an ID checks no image mount: probed on Docker 29.9.3, it deleted an
image that a stopped, a running, and a `--volumes-from` container mounted (`--mount type=image`), and
the running one still read the mount's files. So an image a container mounts counts as used. Docker
gives the mount's image by the name it was given, and keeps the ID of the image it took the name for
where `docker inspect` does not show it, so only a name that is the image's full ID (64 hex digits,
with `sha256:` before them or not), or a digest name of it (`r@sha256:<ID>`, which Docker 29.9.3
resolves only to the image whose ID is that digest, `resolveImage`, Sol's review of b6732f6d), tells
which image the mount holds. A tag may have moved to another
image since; a container made with `--volumes-from` takes the other container's mount with its name,
whatever the tag names when it is made; and fewer hex digits Docker tries as a repository and then
as a short ID. Any other name removes no image and fails the step.

**Each answer whole, or no more image goes.** The step reads Docker and its record through one strict
reader for each. An answer that reader does not take whole fails the step: no image goes after it in
that run, and nothing of that read is written to the record. Images Docker removed before it in the
run stay removed, and the clocks a removal started before it stay started. Each reader takes an answer
only as Docker 29.9.3 gives it on this box (each was checked against the live box on 2026-12-28: 500
containers and 1,055 images, every answer exit 0 with nothing on stderr). Every JSON answer, and the
record, must give each key of an object once; "nothing on stderr" is not a byte, a blank line too.
Every Docker call goes to one endpoint, the one the current context has when the step starts (`docker
context inspect`): its host is put in `DOCKER_HOST`. The default context is made of the step's own
environment (`DOCKER_TLS_VERIFY`, `DOCKER_TLS`, `DOCKER_CERT_PATH`), which nothing else changes, so
those stay as they are; a named context's TLS files, if any, are copied into a folder of the step's own (`mkdtemp`: mode 0700, the run's user's, removed when the step ends, however
it ends: the run's SIGTERM is held back while the folder is made and while it and the endpoint settings
go, and raised once they are gone), put in `DOCKER_CERT_PATH` with `DOCKER_TLS_VERIFY`, or `DOCKER_TLS` where the
context skips verification. The Docker CLI reads its context again in each process it starts, and
prefers `DOCKER_HOST` to any context (`resolveContextName`, Docker CLI 29.9.3), so neither a `docker
context use` nor a `docker context update` of the context in use during the run sends the rest of its
calls to another engine, whose images the record never saw. A `DOCKER_HOST` the step was started with
stays, with the TLS settings of its environment, which nothing else changes. `docker builder prune`
goes to that endpoint's own builder: Docker 29.9.3 hands it to Buildx, which takes the builder
`BUILDX_BUILDER` names before `DOCKER_HOST` (probed by Sol's review of 1eaae1c6: the prune went to
another BuildKit endpoint), and, where none is named and Docker's config aliases `builder` (`docker
buildx install`), the builder `docker buildx use` saved (Buildx v0.38.1, `GetCurrentInstance`). So the
step sets `BUILDX_BUILDER=default`, a name no builder can take, which Buildx reads as the builder of
the current context (`GetNodeGroup`), and `DOCKER_HOST` makes that the default context: the pinned
endpoint. Without the alias the CLI names the current context itself (`processBuilder`). Both settings
are put back as they were when the step ends. The first read reads the
engine before and after it, and writes nothing to the record when another answers.

| Source | Taken whole when |
|---|---|
| `docker context inspect` | exit 0, nothing on stderr; one context, of exactly the fields Docker 29.9.3 gives (`Name`, `Metadata`, `Endpoints`, `TLSMaterial`, `Storage`), with one endpoint, `docker`, of a host and `SkipTLSVerify` true or false, and TLS files none or all of `ca.pem`, `cert.pem` and `key.pem` (none only where it does not skip verification) |
| `docker info` | exit 0, nothing on stderr; exactly an engine ID and a `DriverStatus` of null or rows of a name and a value |
| `docker ps -aq --no-trunc` | exit 0, nothing on stderr; each word a container whose object `docker inspect` gives under that Id (below) |
| `docker inspect --type container -- <IDs>` | exit 0, nothing on stderr; one object for each ID asked for, by that Id, and none other; `Image` a full image ID; `Mounts` a list of mounts each of a type Docker gives (`bind`, `volume`, `tmpfs`, `npipe`, `cluster`, `image`), each image mount by a full image ID, alone or in a digest name `r@sha256:<ID>` |
| `docker image ls -a --no-trunc` | exit 0, nothing on stderr; rows of an ID, a repository and a tag, each ID a full image ID, each repository and tag a name, and no record of any image that names an image ID (below). Docker 29.9.3 lists a row for each tagged name of an image, as it shows it, and at most one with the tag `<none>`: of the repository of the record it lists the image by (one of its records, whose digest alone the listing gives), where that record's name parses and the image has no tag there. A digest record or a record with no tag of any other repository has no row, nor has the nested pair of a digest or tagless record above, so an image whose only records are such has no row at all (`imageFormatTaggedAndDigest`, `singlePlatformImage`, probed by Sol's reviews of 1eaae1c6, c352039b and 794e4595: `docker.io/localhost/x@<ID>` beside `zzz.example/other:t` lists only `zzz.example/other t`). A name said more than once that is one of the image's references keeps its image (`records`), but where it is Docker's own way of listing one record named in another form than its `ParseNamed` takes (`r:1` or `docker.io/r:1`, in place of `docker.io/library/r:1`, which `docker image load` makes, below): said twice, of that record alone of the image's references, which `docker image inspect` gives with no digest of it (Sol's review of 06b7ca86). A name said more than once that is none of the image's references fails the step where the read reads that image (above). (`-a`: a classic build's untagged parent, which Docker hides while its child is there, is listed too; removing it by ID leaves the child whole, probed) |
| `docker image inspect -- <IDs>` | exit 0, nothing on stderr; one object for each ID asked for, by that Id, and none other; `RepoTags` a list of references Docker's grammar parses, each once, none an image ID; `RepoDigests` (each a string) what Docker makes of them: each digest record as it is, and the repository @ the image's ID of each other name, but one whose records are named in another form than `ParseNamed` takes, which only a Docker Hub name can be; each name read as Docker shows it (`docker.io/r:1` is `r:1`), and two of one image Docker shows as one keep it (`records`); a name given in another form than Docker shows it, with its own digest, fails the step (above); `Created` absent or a time; `Size` a count of bytes |
| `docker image inspect` of recorded images the listing does not show, before inspect, at each read | exit 1, "No such image" of each, once, and nothing else; else the listing left out an image Docker has |
| `docker image inspect -- docker.io/<repository>@<ID> …` of each image read and each of its repositories that Docker could show for two (`localhost/…`, or a lower-case host with a dot, not `docker.io/…`): before inspect, those its listing rows show; after it, those of its references and records with no tag, with each tag inspect gave there that has no digest (`localhost/r:old`) | exit 0, or exit 1 with only "No such image" of names asked, each once, as Docker shows them (`localhost/r@sha256:<ID>`, `localhost/r:old`); a JSON list of one object for each name it has, in the order asked, a digest name's by the ID it asks for; no digest name it has: one there fails the step (above); and each tag's image as inspect gave it, read as inspect's first (a name that fails it there fails the step), else the read reads again |
| the record | exactly what the step writes (version the integer 1, the engine's ID; each image by its full ID, its references sorted and each once, its repositories as its references give them, each first seen no later than the image), no time after now; a clock gone back since Docker answered a read, at the write after it (the first read) or last of all (the final read), fails the step and writes nothing of that read |
| `docker image rm` | for each image in the order asked, an `Untagged:` line for each of its references, once, then `Deleted: <ID>`; or one line on stderr, in the order asked, a refusal Docker gives or "No such image"; exit 1 after any; each image said of once |
| `docker builder prune` | exit 0, nothing on stderr |

A reference Docker's grammar parses has a tag, a digest or both; a digest of an algorithm Docker knows,
in lower-case hex of its length; and a repository path, without its registry host (a first component
with `.`, `:` or an upper-case letter, or `localhost`) and with `library/` before a Docker Hub name of
one component, of at most 255 characters, as Docker counts it. Docker passes a name its store holds
through as it is, and `r:` tells no repository. One answer only is not taken as a failure: Docker's
"No such container" or "No such image" (exit 1, and nothing else on stderr) of one it was asked for,
each once, one removed since the list, as agents remove containers all day, with the rest of the
answer read whole as above, and each image in it read as any other (its names, a name Docker shows
for two repositories, the listing's rule) before the step reads again (Sol's reviews of e363d1a0 and
06b7ca86: a key said twice, or an image with a name given in another form with its own digest,
beside "No such image" was read again, where it fails the read). A container so gone uses no image:
the step leaves it out and goes on, as `docker image rm` refuses an image a container has as its
image, and the final read reads the containers again (on sami-devbox on 2026-12-28, Legion's
short-lived worker containers, 24 removed in 6 minutes, made each of three reads in a row lose one,
and the step failed). For an image gone, or a tag of a repository Docker could show for two that a
lookup of its own name finds of no image, of another, or of that image with other records than
inspect gave (above; each answer read as inspect's first), the step reads again, the list too, 3
times at most, and fails the step after that; each read asks Docker of the recorded images its own
listing leaves out before it inspects any, so a read again does not pass over one (Sol's review of
c352039b: the first listing left one out that Docker had, another image was gone by inspect, and the
listing read again showed it). Two names an image's `RepoTags` gives in one form that is not as Docker
shows them (`docker.io/r:old`, `docker.io/r:distinct`) with that repository's digest fail the step,
as above.

**The final-read rule.** Everything the decision to remove an image rests on is read again in one
place (`still_chosen`), last, right before each `docker image rm`, and an image goes only where that
final read agrees with the first. A race in which a container, a record or an image appears or changes
between two reads is met by this rule, not case by case: what the final read sees, the step acts on;
what changes in a source after the final read has read it is the race left (below). The final read
reads, each whole, in this order: the
engine, the containers, every record of every image (the listing, so a record named `sha256:<ID>` made
since the first read on any image is seen), those images with the image that came after each in each
of its repositories, the containers again (a container made while the images were read mounts an image
`docker image rm` does not check), the engine again, the clock, with which the images to remove then
start their clocks again in the record, and last the record on disk, which must be as the run left it
(above). It keeps an image that is no longer as it was
(`changed`): a container uses or mounts it, its references changed, the clock (gone back since the
first read, but not since Docker answered the final read, which fails the step, above) makes it
younger in the record than the step's days, or the
image that came after it in
one of its repositories went or its references there changed, or, where the record first saw both
there at once, Docker no longer gives both a `Created` with that image's the later. One Docker no
longer lists counts as `gone` only once Docker says it no longer has it (`docker image inspect`,
"No such image"); one it lists no more but still has fails the step, and stays in the record: `docker
image load` of a changed archive descriptor makes the listing leave out an image that inspect still
returns (Sol's review of 65a12c57), and dropped, it would be first seen anew when listed again. When it cannot read them again, or another engine answers, it removes
no more image in that run, counts each one left as `unread`, and fails the step, as the first read
does. Docker answers the images in the order asked, so the step asks for those to remove first and
then those that came after them. An answer to a removal that is not exactly Docker's (an untag of a
reference the image did not have, or not said, an image said of twice, a refusal Docker does not
give) counts the batch as `failed`, fails the step, and no more image goes in that run; each image
of it stays in the record with its clock started again.

**The trust boundary is dockerd.** The step guards against what happens through Docker: dockerd's
own API, as `docker` and every Docker client use it. Records or content written into Docker's
containerd namespace (`moby`) by any other client (`ctr`, `nerdctl`, or anything with root on
containerd's socket) are outside it: whoever can write there can already delete or retag any image
directly, so the step's checks would take no power from them. The line is who wrote the store, not
what Docker then shows: `docker image load`, through dockerd, names a record by its archive's
`io.containerd.image.name` annotation as it is, so it can make records a `ctr` write can. Probed on
Docker 29.9.3 by Sol's reviews of 65a12c57 and 9fedae25, a load makes: a short `r@sha256:<ID>` record
beside the canonical one, which `docker image inspect` and the listing both give once (below); a record
named `sha256:<ID>`, which the listing says twice and the step fails on (it names an image ID); and a
short `r:1` or `docker.io/r:1` record in place of `docker.io/library/r:1`, which the listing says
twice (as Docker normalizes it and as it is, both as `r:1`) and `docker image inspect` gives once, as it
is, with no digest of it: the step reads that as the one record it is, and takes the image as any
other. Any other name the listing says more than once keeps its image as `records` where it is one
of the image's references (two records Docker gives one name, as `ctr images tag` makes, probed, or a
short record beside the canonical one of a tag), and fails the step, writing nothing, where it is
none of them, of an image the read reads (`docker.io/docker.io/r:old` beside a record `docker.io/r:old`,
which `RepoTags` gives as one name, above). Only a write outside dockerd makes a
digest-only image whose index blob was deleted from containerd's content store, which the listing then
leaves out. The step keeps the cheap checks it has for these, as they reuse reads it makes anyway (a
record that names an image ID, and a recorded image the listing leaves out that Docker still has,
each fail the step), and adds no read of its own for them. On the box on 2026-12-28 (probe16): 1,065
images; the targets of `ctr -n moby images ls` were exactly the IDs `docker image ls -a` listed; 1,154
listing rows, none said twice and none naming an image ID. If the assumption broke, a reader would see
the step fail with one of those checks' lines ("names an image ID", or "which its listing … does not
show"), or images kept as `records`.

**A record that adds no name is not a new reference.** `docker image load` of an archive whose
`io.containerd.image.name` annotation is the short `r@sha256:<ID>` adds a second store record beside
`docker.io/library/r@sha256:<ID>` on an image that has it (probed by Sol's review of 65a12c57). Docker
gives both records one name, so neither the listing nor `docker image inspect` shows anything new, and
the record can name only this image's content. The step ages references by the names Docker gives, and
that name already had its age, so the image keeps it, as an image loaded again with the same names
does (below). What a reader sees: the step removes the image when it is otherwise due, Docker untags
that name twice, and the step fails on the repeated untag line (the removal reader stays strict), so
the run reports it.

Docker answers each source (the engine, the containers, the listing, the images) by itself, and no
read of two sources is one moment: the final read reads each as late as it can, the containers on
both sides of the images, but a change to a source after the final read has read it, during the rest
of that read or between it and the removal, is the one race left, and nothing outside Docker closes
it. So an image goes with a mount a container made in that moment has of it; an image that came after
it and goes, or a `:pin` tag put on it, in that moment does not keep it; a tag moved off it in the
moment of its removal goes as above; and a record named `sha256:<its ID>` made on another image in
that moment takes the removal, as above. A tag moved onto it in that moment Docker untags with it, and the step then sees an untag it did
not read and fails; or, the image's records then not one group, Docker may refuse it instead, as it
does most such images, and the step keeps it. Docker
refuses an image a container has as its own when it checks, record by record, and a container made
on the image after that check and before Docker deletes the record (inside Docker's own removal,
`imageDeleteHelper`, Docker 29.9.3) loses its image: Docker checks no container again, and nothing
outside Docker can. Each Docker call ends
within 10 minutes, or when the run's time budget is spent if sooner, which fails nothing: the images
it did not reach count as `left`, and those of a removal the budget ended as `unknown`. The step's
last line says how many images it removed, of how many, their size and why it kept the rest, each
image once; the run's log line (`AGENT_CLEAN_LOG`) has the same counts under `kept`, and Docker's
sizes under `sizes` (`removed`, and each reason it kept images for, the first read's and those after it), apart from `bytes`,
the disk a step got back, which this one does not know. The dry run as the user on 2026-12-28, 03:57:28Z to 03:59:12Z, with no record yet: `docker: would remove 0 of 1068 images, 0.0 GB by Docker's size of each (a layer they share counts in each); kept {'newest': 391, 'no-created': 22, 'pinned': 1, 'recent': 547, 'records': 24, 'used': 83}; 547 images, 2166.8 GB, wait on the record's age; 22 images, 48.5 GB, kept as their Created cannot order them`. Of the images whose records are not one group, 24 were otherwise superseded and unused in that run, and stay as `records`; Docker refuses most such images by their ID without `--force`, before any untag, so keeping them unasked costs little space the step could have got back. Each `docker builder
prune` walks every build record and takes tens of seconds even when it frees nothing; one that fails
(its 10 minutes, say) fails the step, and no image goes in that run.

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

`bazel-orphans` bounds each workspace check to two seconds
(`test_bazel_orphans_keeps_a_base_when_the_workspace_probe_stalls`) and checks again just before
removal (`test_bazel_orphans_rechecks_the_workspace_after_chmod`). The full `bazel` step stays by hand:
it can discard reusable outputs of workspaces that still exist, and it can remove the shared Bazel caches.
`all` uses the full `bazel` step rather than running both.

## Every 6 hours, as root (`agent-clean.timer`)

`agent-clean.timer`, a system timer, runs `agent-clean docker-volumes gocache-trim docker session-tmp
scratch-mktemp stale-tmp bazel-orphans cache-dirs --apply` as root at 00:00, 06:00, 12:00 and 18:00 in the box's time zone, plus up to 10
minutes, and catches up a run missed while the box was down. Each run may take 5 hours
(`TimeoutStartSec`), and stops itself at 4 (`AGENT_CLEAN_BUDGET_SECONDS=14400`, set in the unit): past
its budget it starts nothing new (no step, folder, volume, file, walk, read of `/proc`, `chmod`, `rm`
or git call), a walk, read of `/proc` or `rm` under way stops, the cleaner tries to restore what a step
staged and has not decided, each step says what it left ("session-tmp: time budget reached; 12 folders left for the
next run"), and the run exits 0. What can still run past the budget is a Docker call `docker-volumes`
began (10 minutes at most), moving back what was staged, and the run's record and notice. A read of `/proc` runs in a
child process, in a process group of its own, which is killed at 10 minutes
(`AGENT_CLEAN_GUARD_SECONDS`) or at the budget, the namespace readers it started too: the read is
then not complete, its step removes nothing more and tries to restore what it staged, and past the 10
minutes the run ends, failed. The budget is a soft limit, checked between operations: one under way
when it is spent (a single directory read, a single process's thread scan, a write of the `docker`
step's record) may finish past it, bounded by the unit's `TimeoutStartSec`. A run
interrupted in between (a SIGTERM, an error) tries to restore each undecided staged folder.
On 2026-12-19 a run with no budget walked one session-tmp folder of about 217,000 directories for
3.5 hours, saying nothing, and systemd stopped it at 5 hours. While a run says nothing for 60 s
(`AGENT_CLEAN_PROGRESS_SECONDS`), it says what it is doing and how far it has got ("still session-tmp:
walking ..., staged, for the inodes processes hold: 600 s, 81234 entries"). `docker-volumes` runs
first, `gocache-trim` second and `docker` third: a later step that pauses out on memory pressure, or
runs out of the budget, would otherwise keep them from running at all. `docker` is on the timer
because nothing else removes a superseded image (above): on 2026-12-27 those the rule before this one
selected held 871.2 GB by Docker's size of each, 231.4 GB of it in layers no other image shares by
Docker's estimate. It removes no image until its record has had it, as it is, for 7 days, and, for an
image of a repository, has seen a newer one come to each of its repositories; an unused image of no
reference goes on that age alone (above). Its dry run that day took 116 s, most of it one `docker image
inspect` of every image.
It reads no `/proc`, and each of its Docker calls ends within 10 minutes, or when the budget is spent
if sooner, which fails nothing. `cache-dirs` runs last: it walks each cache directory it may remove,
and what it leaves at the budget waits for the next run.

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

Each step but `docker` and `docker-volumes`, which go by Docker's record of which container uses
which image or volume, and `gocache-trim`, which removes single cache entries Go builds again when
they are missing, reads `/proc` once as root before it removes anything, and stops, removing nothing more,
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
directory is cleared for removal only against a read begun after its move and still within the
guard age: 60 s, or the first read's time and half again plus 10 s when that is longer. When Bazel
uses more than one removal worker, each worker also checks the guard age again before `rm`.
A run stopped in between (systemd's SIGTERM, an error) tries to restore each undecided directory.
A collision leaves the copy in staging for recovery. Before removal the cleaner adds `removing-` to
the staged name, or `discard-` if a replacement already exists. The serial removal of each step but
`bazel-orphans` (not a Bazel removal worker's) moves a `removing-` directory back when its `rm` never
starts (the time budget spent, `rm` that could not start or was killed before its exec, a SIGTERM
before it), and keeps the mark of one whose `rm` may have started: its exec got past the kernel's
point of no return, which the run reads in the child's flags (`PF_FORKNOEXEC`), even if it then failed
before `rm`'s code ran, as that cannot be told apart. A SIGTERM's stop is held back
from before the mark until `rm` starts or the directory is back, but not while a Bazel tree's `chmod`
runs, then raised. A stop held back when the run last looks, right before `rm` starts, starts no `rm`,
and the step's failure is the stop, with its sender. A stop that comes after that look lets `rm`
start, then kills it, and the mark stays. A stop that comes while any command starts waits until it
has started, then kills and reaps it. SIGTERM is taken from before staging recovery: one sent during it stops
recovery, which takes back a cache directory's `discard-` mark it wrote before its `rm`, and no step runs. A later run checks these entries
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
