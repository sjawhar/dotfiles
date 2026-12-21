# Cleaning the dev box's disks

An agent cleans this box by hand, with `devbox/agent-clean`. This file says what it removes, what it
keeps, and how to run it, biggest first. Two timers run on their own: `agent-clean.timer`, which
runs four of its steps as root every 6 hours, and the daily temporary-file sweeps, both at the end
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
root first. Without root, `session-tmp`, `stale-folders`, `stale-tmp` and `docker-volumes` refuse to
run, and exit 1. A dry run of the other steps reads only this user's processes, and stops, exiting 1,
while a container runs or `docker ps` fails: an agent box's processes run as other users, so only
root reads them and what is bound into the box.

## What it keeps

Unpushed commits, uncommitted changes, ignored files and `OWNER` files do not keep a dead directory:
it goes whole. `stale-folders` also checks every entry's age and protects stores used by other
workspaces, as described below. Whatever its age, a step keeps:

- **anything a running process holds**: a path that is, or is under, the working directory or root
  (of any of its threads), executable, an open file (in any thread's fd table) or a mapped file of a
  process, or a path in its arguments or environment (a `TMPDIR`, an `AGENT_SESSION_SCRATCH`). An
  argument or environment value is held whole, and in its pieces split at `=`, `:` and `,`, so a name
  with a space or a comma counts; a piece of 4,096 bytes or more, which the kernel refuses whole, is
  only walked a directory at a time, as `mkdir -p` follows it. A process whose main thread has
  exited, or is exiting, is read through its other threads, the next one when the one read starts
  exiting during the read, and a live thread that cannot be read makes the scan incomplete;
- **stores used by a live workspace**: for each process's working directory, root and open or mapped
  file, `Scan.add_workspace` walks up to the nearest workspace marker. A `.jj/repo` pointer holds
  its store; a `.git` file holds its Git common directory. A handle is not treated as unlinked from
  a `(deleted)` name alone; a zero-link directory is skipped only when its name no longer resolves to
  that inode (`test_live_workspace_paths_named_deleted_still_hold_their_store`,
  `test_zero_link_directory_still_named_is_not_treated_as_deleted`,
  `test_process_paths_hold_a_git_worktrees_common_dir`,
  `test_process_workspace_lookup_stops_at_the_nearest_marker`);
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
  Without root, or with no handle, a namespace no thread is in now is passed over when every thread
  the scan saw in it is gone, since nobody is left to hold a socket there (a short-lived container
  that exits during the scan), and the scan is incomplete when a live thread seen in it left it,
  since a namespace kept alive only by a socket's handle or a bound nsfs can hold a bound path no
  thread can show; so it is when the table is still unread after the 3 passes, or a pass cannot
  finish: it cannot list `/proc` or a process's threads, or cannot read a live thread's namespace or
  state (without root, another user's thread, whose namespace the kernel does not let this user
  read, is passed over). A live thread whose table cannot be read makes the scan incomplete too;
- **anything an agent box uses**: a path bound into a running container, or held by a process inside
  one in the same ways, both as the box names it and as the host path its mount namespace gives it
  (with the host's `/mnt/scratch/sami` bound at `/workspace`, the box's `/workspace/used` is the
  host's `/mnt/scratch/sami/used`). Each mount of a box is held, one another is stacked on too,
  and so is the directory it is mounted on. A path is on the mount the kernel's own walk of the
  box's mount tree reaches; a path a process holds where its view hides a mount of a filesystem a
  step cleans (stacked over, or on one stacked over) is held by its inode. Every path the kernel
  names for a process on such a filesystem must be on a mount its view shows, and be the very file
  (device and inode) at the host path it was taken to; one that is not, like everything a process
  that kept changing while it was read (git) was seen to hold, is held by the device and inode its
  `/proc` link gives. Before its `rm` a candidate is walked on its own filesystem and kept when it
  is, or holds, such an object; only an object whose inode cannot be known stops the read. A
  chrooted process's paths are taken from under its root, and one outside it is held by its inode
  (a later range of a mapped file, which has no link of its own, adds nothing). A process in another
  root or pid namespace (every box's, Chrome's sandbox) is read as any other, its arguments and
  environment walked from its threads' roots and working directories; a name of it that cannot be
  placed on the host (a `/proc/self` of its own pid namespace, as `/dev/stderr` leads to) holds
  nothing more and does not stop the read.
  An overlay's lower, upper, work and data directories are held as its options name them and at
  their host paths. A box that has a parent of the path
  bound (every box has all of `~/src`) does not hold the path by that alone;
- **anything with a filesystem mounted in it**: `mounts_inside` checks the host mount table and
  `MountSpaces` reads container mount namespaces;
- **a loop device's backing file in steps that scan processes**: `scan_loop_backing` reads each
  active device's `/sys/block/loop*/loop/backing_file` and holds its path; an unreadable backing file
  makes the scan incomplete (`test_loop_backing_file_holds_its_folder_in_a_host_scan` and
  `test_an_unreadable_loop_backing_file_makes_the_host_scan_incomplete`). The `docker` and
  `docker-volumes` steps use Docker's own records instead and do not run this scan;
- **Docker images tagged `:pin` or `:keep`**, and the tags of a local build, which no registry can
  give back;
- **a named Docker volume**, and an anonymous one that a container, running or stopped, uses.

An incomplete process scan keeps the paths it cannot judge. A root glob that cannot be expanded
stops its step, and an unreadable or malformed Git worktree record keeps its candidate. An unreadable
Docker volume is kept without failing the run, as described below. What processes hold is read for
this user's processes from `/proc`; run as root, that one read covers every process in every container
too. A container's
process names its paths as its mount namespace sees them, so each is also held at the host path that
namespace's `mountinfo` gives it, and each mount of such a namespace is held as in use. A path such a
process names is looked up through its own root. Every `openat2` lookup the kernel answers with
`EAGAIN` (a rename or mount raced a `..` on the way, as in an npm bin's relative link or a Bazel
linux-sandbox, which mounts for each action) is tried again at once, up to 200 tries, then every
10 ms, until 2 s have passed since its first `EAGAIN` (`OPENAT2_EAGAIN_SECONDS`): measured in a
live Bazel sandbox, `EAGAIN` comes in bursts that clear within milliseconds (the worst of 2,000
lookups needed 94 tries in a row over 11.07 ms). A read of `/proc` spends 60 s on `EAGAIN` in all
(`OPENAT2_EAGAIN_SCAN_SECONDS`); after that a lookup that meets it fails. An exhausted `openat2`
lookup raises `EAGAIN`. `stat_in_root` (a path a process names, looked up in its own root) passes it
to the scan, which makes the read not complete for a live thread: as root always, and without root
unless the lookup was the check of a held object whose name the scan does not already doubt.
`walk_from` (an argument or environment path walked from a thread's root or working directory)
falls back to its part-by-part walk, which does not use `openat2`, and only that walk's own failure
makes the read not complete. A
network namespace's unix sockets are read as the list above says. A process
that exits while it is read, or begins to (the kernel's `PF_EXITING`, set before it releases its
memory, files and working directory), holds nothing and is skipped. A process's open files and maps
are read one at a time, so a handle can move while they are read: after its fd tables and maps are
read they are checked again (each fd's file by device and inode, each mapped range by the file the
kernel gives it), and an open file or map gone at its look, or a table or maps that changed, reads
the process again whole. On its last read what differs is read and checked again, until 3 checks in
all its reads have found it changed. A
process that has not settled then (a busy build or database, opening thousands of files a second)
fails closed for itself only: everything any read of it showed is held by its inode, with what its
arguments and environment reach, the run names it on an `unsettled` line, and the scan goes on.
Only a handle that escaped every read of it, which takes a process timing its moves against the
reads, is not held. A container's process that
cannot be read blocks only the directories at, under or above the host paths its namespace's mounts
show: each is kept, logged with what blocked it, and the rest go on. A host process that cannot be
read, or one whose namespace's mounts cannot be read, keeps everything its step would remove.

The kernel does not let this user inspect some processes: another user's outside a container, and
one of this user's that holds capabilities this user lacks or is not dumpable. Of those, only the
paths in their arguments are read and held. The run names each such process of this user, so you
can stop it or leave what it may hold. Run as root, `agent-clean` reads every process whole, and
any error on a live one, a permission error too, makes the scan incomplete.

## What it removes, biggest first

| step | what goes | and only when |
| --- | --- | --- |
| `go-caches` | each Go build cache, whole: a directory holding `trim.txt` and Go's `README`, at most four levels below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache`. That covers Go's default `~/.cache/go-build`, each worktree's own and each agent box's. **Never the shared `GOCACHE`**, `gocache` at the top of one of these roots (`/mnt/scratch/<user>/gocache`, or `/mnt/nvme/<user>/gocache` on a machine without the scratch disk), which `.bashrc`, `scripts/agent-session` and `installers/go-env.sh` give every session: at its size (about 1.5 TB) a delete runs for minutes, and every build that starts meanwhile fails (on 2026-12-17 one ran 33 minutes and failed 268 builds, dispatch://INFRA-3905) | no `go`, `compile`, `link`, `asm`, `cgo` or `vet` process runs on the box, for any user (read again before each cache), and nothing holds the cache |
| `bazel` | each Bazel output base under `~/.cache/bazel/_bazel_<user>`; the repository cache (`cache`) and the unpacked releases (`install`) there | its server is not running: its `server/server.pid.txt` is absent or names a process that is gone, and a pid file it cannot read keeps it. For `cache` and `install`, no Bazel server (`A-server.jar`) runs at all. Write access is given back first, since Bazel makes parts read-only |
| `buck2` | each `buck-out` directory, at most four levels below `~/src`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt` | nothing holds it: a running daemon keeps files in it open |
| `worktrees` | each linked git worktree directly under `~/src/<repo>/.worktrees`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt`, whole, with `rm -rf --one-file-system`, then its record in its repository (the record's own directory, `<git dir>/worktrees/<name>`, removed as the repository's owner, never the path it names), so its branch can be checked out again; never `git worktree prune`, which passes over a locked record, and every worktree an agent session adds is locked (`shims/git`, AGENTC-431). Remove your own worktree with `agent-workspace rm <path>` or `git worktree remove <path>`, never `rm -rf`, which leaves its locked record for good (on 2026-12-19 two clones held 1,122 such records), and make a temporary worktree under `$TMPDIR`, not `/tmp` | nothing holds it, whatever it holds: a change, an untracked or ignored file and a commit on no branch go with it |
| `session-tmp` | as root: each top-level directory of `/mnt/{scratch,nvme}/<user>/session-tmp`, whole, with the record of each linked git worktree in it, as for `worktrees`; anything else there (a file, a symlink) is left and counted | it is dead, below |
| `stale-folders` | as root: each top-level directory of `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/src`, whole, including named directories and the records of linked worktrees it holds | nothing holds it, no filesystem is mounted in it, nothing inside it has changed for 2 days, and it is not one of the exceptions below (`step_stale_folders`, `folder_walk`, `clean_folders`) |
| `stale-tmp` | as root: each regular file of the box user's under `/tmp`, `/mnt/scratch/<user>/tmp` and `/mnt/nvme/<user>/tmp`, in batches of 5,000 with the count and bytes of each | its mtime and ctime are both over 2 days old, and no process may reach it: it is not a file a process holds, not beside a file a process has open or mapped, and not below a process's working directory, root or tool directory (the parent of its executable's `bin`), or a directory its arguments or environment name. A working directory at a root keeps only the root's own files. It never enters a repository, a folder with an `OWNER` file, another filesystem or a service's private `/tmp` (`systemd-private-*`, `snap-private-tmp`), whose processes name what they hold there as `/tmp/...`. Each directory is opened without following a symlink and checked to be the one listed, and each file is unlinked relative to it, so a directory swapped for a symlink never leads out of the root. Directories stay |
| `docker` | build records unused for 7 days (`docker builder prune`), untagged images over 7 days old (`docker image prune`), and the tags of each image no container uses that is over 7 days old and that a registry can give back: the tag's repository names a registry host (`gcr.io/...`, `localhost:5000/...`) and the image holds a digest from that repository | the image is tagged neither `:pin` nor `:keep`, and no container, running or stopped, uses it. A local build's tags stay. A failed Docker query removes no image; `docker image rm` without `--force` refuses one a container started since |
| `docker-volumes` | as root: each anonymous Docker volume (label `com.docker.volume.anonymous`), one at a time, with `docker volume rm`, never `-f` (below) | no container, running or stopped, uses it (`docker volume ls --filter dangling=true`, asked again right before its removal), and nothing in its mountpoint has changed (mtime and ctime) for 2 days. Never a named volume |

**A dead session directory** (`session-tmp`): no process holds it (no working directory, root, open
or mapped file, or path named in arguments or environment at or under it, on the host or in a box),
no filesystem is mounted in it, and the directory itself has not changed for 2 days (its own mtime
and ctime: an entry made, renamed or removed directly in it changes them). What it holds does not
count (`test_session_tmp_removes_a_dead_folder_whole_whatever_it_holds`). A dead directory goes whole,
root's and other users' files included, with `rm -rf --one-file-system`, one directory at a time.

**Stale named folders** (`stale-folders`): `AGENT_CLEAN_FOLDER_ROOTS` sets the roots, expanded like
the other root settings; `/mnt/durable` is not a default root. A file, a symlink, a name beginning
with `.`, the shared `gocache`, and `gotmp`, `agentbox`, `box-cache`, `omp-worktrees`, `worktrees`,
`session-tmp` and `tmp` stay (`test_stale_folders_keeps_each_excluded_entry_with_a_reason`). A
directory that is or contains an existing configured cleanup root stays; globbed roots are compared
by their resolved paths, not by their patterns
(`test_stale_folders_keeps_only_actual_roots_and_their_parents`). A Git store, bare or not, in the
candidate keeps it if a worktree record names an existing path outside the candidate or cannot be
read or validated. A recorded shared-clone borrower also keeps its source. The step checks Git
alternates files in ordinary and bare repositories directly under the folder roots; it does not
search other locations for unregistered borrowers. A jj store keeps the candidate if another
workspace is registered, its recorded root lies outside the candidate, the listing cannot be read,
or any entry in `.jj/repo` has changed within `AGENT_CLEAN_JJ_KEEP_DAYS` (30 days by default).
If the jj listing did not already keep it, the step keeps a symlinked `.jj` or `.jj/repo` as unknown:
it cannot walk the store's age without following that link
(`test_symlinked_jj_directory_cannot_bypass_the_store_age_check`).
The age is a grace period, not proof that no external workspace exists: jj can report an old root
after a workspace is renamed. Once per run, `jj_pointer_index` also reads `.jj/repo` pointer files
directly under each folder root's entries and one level deeper; a pointer from outside the candidate
keeps its store. Live processes' workspace pointers are checked by the process scan. If jj reports
only an internal `default` root, an inactive external workspace outside every configured folder root
is not seen by the index or process scan; when its store has been unchanged for 30 days, it may be
removed. The jj list is read once before staging, so an inactive workspace created outside the
indexed depths between the index and removal may also be missed
(`test_stale_folders_keeps_a_recorded_shared_clone_donor`,
`test_stale_folders_keeps_an_unregistered_alternates_donor`,
`test_recent_jj_store_is_kept_when_default_root_looks_internal`,
`test_jj_pointer_index_keeps_stores_used_by_nearby_workspaces`).

Before staging a remaining folder, `folder_walk` reads its entries with `lstat` without following
symlinks, on its own filesystem, and stops at the first mtime or ctime less than
`AGENT_CLEAN_FOLDER_DAYS` days old (default 2). An unreadable entry or a walk that exhausts the run's
budget keeps the folder. The walk uses the same memory-pressure pacing as other walks. After staging,
the existing inode walk checks age and Git registrations in that same pass; each freshness attempt
re-reads the Git worktree records and borrower ledgers it found, without repeating the inode walk
(`test_worktree_restored_during_freshness_retry_keeps_its_store`,
`test_borrower_added_during_freshness_retry_keeps_its_source`,
`test_stale_folders_keeps_a_recent_file_deep_inside`,
`test_stale_folder_keeps_a_file_changed_just_before_staging`). What an otherwise dead folder contains,
including unpushed work, does not keep it
(`test_stale_folders_removes_a_named_folder_and_unpushed_clone`).

A deep file edited through an outside hardlink between the inode walk and `rm` is not seen.

Every step removes a directory the same way, in this order with nothing slow between: it waits out
memory pressure; it checks again that nothing holds the directory and nothing is mounted in it,
against a read of `/proc` at most 60 s old, or the step's first read's time and half again plus
10 s when that is longer (read again when older; the step says the age it uses), and its own
last check (no Go build, no Bazel server); it checks that the directory is still under its root,
with no symlink at the root or between, and resolves under the root; then it runs `rm`. A read that
fails its floors or freshness stops the step; a root setting that is not an absolute path, or a
directory that no longer resolves under its root, fails it. `--one-file-system` stops `rm` at another filesystem;
a bind mount of the same filesystem is caught before, by the mount check, which keeps the directory.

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
mount of the same filesystem too, keeps it (`mount`). `docker volume rm` without `-f`
refuses one that a container takes after that. It removes one volume at a time and logs each with its size and
how long it stood unchanged. A volume removed by someone else since it was listed, which Docker
then answers "no such volume" for, counts as gone (`gone`). A removal that fails for any other
reason is counted (`failed`), the rest go on, and the run fails; so does a failed `docker volume
ls` or `docker volume inspect`, which removes nothing. A volume whose mountpoint is missing or
cannot be read is kept and logged with its name (`unreadable`), and, unlike the rest of this file's
checks, does not fail the run: one odd volume would otherwise fail every run, and alert, every 6
hours. A named volume is never removed: give a volume worth keeping a name (`docker volume create`,
`-v NAME:/path`). Neither is a volume of another driver, or one made with driver options (`--mount
...,volume-opt=...`), whose data is not in its mountpoint.

For `session-tmp`, `devbox/session-scratch-reap` removes a session's directory sooner: by whether
the session is still alive, not by age. Run it with `--dry-run` first.

A `--disk_cache` directory a repository's `.bazelrc` names, or an output base it moves with
`--output_user_root` or `--output_base`, is outside the roots above: point `AGENT_CLEAN_BAZEL_ROOTS`
at it. Each step's roots can be set the same way (`devbox/agent-clean`'s header names the settings).

## Every 6 hours, as root (`agent-clean.timer`)

`agent-clean.timer`, a system timer, runs `agent-clean docker-volumes session-tmp stale-folders
stale-tmp --apply` as root at 00:00, 06:00, 12:00 and 18:00 in the box's time zone, plus up to 10
minutes, and catches up a run missed while the box was down. Each run may take 5 hours
(`TimeoutStartSec`), and stops itself at 4 (`AGENT_CLEAN_BUDGET_SECONDS=14400`, set in the unit): past
its budget it starts nothing new (no step, folder, volume, file, walk, read of `/proc`, `chmod`, `rm`
or git call), a walk, read of `/proc` or `rm` under way stops, what a step staged and has not decided
goes back, each step says what it left ("session-tmp: time budget reached; 12 folders left for the
next run"), and the run exits 0. What can still run past the budget is a Docker call (10 minutes at
most), moving back what was staged, and the run's record and notice. A read of `/proc` runs in a
child process, in a process group of its own, which is killed at 10 minutes
(`AGENT_CLEAN_GUARD_SECONDS`) or at the budget, the namespace readers it started too: the read is
then not complete, its step removes nothing more and moves back what it staged, and past the 10
minutes the run ends, failed. The budget is checked between operations; a single directory read or a
single process's thread scan may finish past it, bounded by the unit's `TimeoutStartSec`. A run
interrupted in between (a SIGTERM, an error) moves back every staged folder it has not decided.
On 2026-12-19 a run with no budget walked one session-tmp folder of about 217,000 directories for
3.5 hours, saying nothing, and systemd stopped it at 5 hours. While a run says nothing for 60 s
(`AGENT_CLEAN_PROGRESS_SECONDS`), it says what it is doing and how far it has got ("still session-tmp:
walking ..., staged, for the inodes processes hold: 600 s, 81234 entries"). `docker-volumes` runs
first: a later step that pauses out on memory pressure, or runs out of the budget, would otherwise
keep it from running at all.

**One walker at a time, and never at others' expense.** A run's steps go one after another, and an
`--apply` run takes an flock on `/run/agent-clean/run.lock`, in a directory only root may write: a
second one, the timer's or one by hand, says so and exits 0. A dry run removes nothing and takes no
lock. Before each directory it removes, and every 500 entries `stale-tmp` walks, a run reads `full
avg10` from `/proc/pressure/memory`; while it is over 10, or cannot be read as a finite share from 0
to 100, the run sleeps 15 s and reads again, up to 20 minutes in all for the run. Past that the step
stops, logs "paused out on memory pressure", and keeps everything it had not yet decided, and the
run ends: no later step runs, and the run fails and posts in `#fleet-alerts`. The unit runs at
`Nice=19`, `IOSchedulingClass=idle` and `CPUSchedulingPolicy=idle`, with `MemoryHigh=8G`, so the
page cache and slab its walks and removals fill are reclaimed before any other process's memory. The lock,
the thresholds and the cap are settings (`devbox/agent-clean`'s header).

Root runs a root-owned copy: `installers/agent-clean-timer.sh` copies `devbox/agent-clean` to
`/usr/local/sbin/agent-clean` and the units to `/etc/systemd/system`, with a drop-in naming the box
user, through `sudo -n`, on a box with `/mnt/scratch/<user>` only. `devbox/install.sh` runs it, and
so does every update (below). To stop the timer, mask it (`sudo systemctl mask --now
agent-clean.timer`); the installer leaves a masked timer alone.

Each step but `docker-volumes`, which goes by Docker's record of which container uses which volume,
reads `/proc` once as root before it removes anything, and stops, removing nothing more,
when that read did not finish, read fewer than 1,000 processes or 10,000 open files (blind), or took
longer than 10 minutes (stale). Before its `rm`, a directory is staged: moved, never over anything,
into `.agent-clean-staging` at its filesystem's root mount, root's and mode 0700, so no process but
root can enter it by any path after the move, only through a handle a process already held. A real
host root process (systemd services, dockerd, a command run with sudo) could still enter it between
the judging read and the `rm` and lose its working directory; the owner accepts that, since agents
run as the box user and a Sysbox box's root is not the host's. A step stages its
candidates in batches of up to 20, under names that carry their whole old paths, and one read of
`/proc` begun after the batch's last move decides each: removed, or moved back. Each staged directory
is walked once in a run, after that read, for an object a process holds by its inode; every later
read is checked against the inodes that walk kept, with no new walk. A walk that passes 10 minutes
(`AGENT_CLEAN_WALK_SECONDS`) leaves its directory staged, its walk where it stopped, and the step
decides the rest of the batch and goes on; at the step's end that walk goes on from where it
stopped, with what is left of the budget (it holds no handle in the folder while it waits: the
directory it stopped in is listed again, the names it had looked at passed over). A directory goes only after a read begun after its move
and still within the guard age when its `rm` starts: 60 s, or the first read's time and half again
plus 10 s when that is longer. A run stopped in between (systemd's SIGTERM, an error) moves back
each directory it has not decided before it ends. Right before its `rm` a staged directory takes a
name that says its `rm` began (`<pid>.removing-<random>.<path>`): a run that ends during the `rm`
leaves it so, and the next removing run finishes removing it, with no walk and no read of `/proc`,
never moving part of a tree back; it moves back anything else left staged. The step says the age it
uses. The floors and the limits are settings (`devbox/agent-clean`'s header).

Each run appends one JSON line to `/var/lib/agent-clean/log.jsonl`: each step's removals, bytes and
keeps by reason (`held`, `recent`, `unknown`, `mount`, ...), the
directories `stale-tmp` did not enter and why, the free and total bytes of `/mnt/scratch` and
`/mnt/nvme` before and after, what came of the run's notice (`told`), and whether the run reached its
time budget (`budget_reached`). `journalctl -u agent-clean` has every line it printed.

A step that raises, or a run systemd stops at its time limit, moves back what it staged and had not decided, still writes its line, with the error, and still speaks; the run then exits 1.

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
  after 90 s), said as `COULD NOT POST to #fleet-alerts: fleet-alert exited <n>: <its last stderr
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
