# Cleaning the dev box's disks

An agent cleans this box by hand, with `devbox/agent-clean`. This file says what it removes, what it
keeps, and how to run it, biggest first. One timer still runs on its own: the daily temporary-file
sweeps at the end of this file. Nothing else cleans the disks.

## How to run it

```bash
~/.dotfiles/devbox/agent-clean all                       # what each step would remove, and why it keeps the rest
sudo ~/.dotfiles/devbox/agent-clean --apply go-caches    # remove, as root; one step or several, in the order given
```

Without `--apply` it removes nothing, and anyone may run it. `--apply` needs root: only root reads
every process whole, so as any other user it removes nothing and exits 2 with "run as root (sudo)".
Run as root, it works on the folders of the user sudo ran it for (or `AGENT_CLEAN_USER`), and runs
git and jj as each repository's owner, never as root. Each step prints the disks' free space (`df`) before and after
it: a `du` of these trees does not finish in minutes, and `df` answers at once. It exits 0 when every
check it ran had an answer and every removal worked, 1 otherwise, and 2 on a step it does not know.

## What it keeps

Whatever its age, it keeps:

- **anything a running process holds**: a path that is, or is under, the working directory or root
  (of any of its threads), executable, an open file (in any thread's fd table) or a mapped file of a
  process, or a path in its arguments or environment (a `TMPDIR`, an `AGENT_SESSION_SCRATCH`). An
  argument or environment value is held whole, and in its pieces split at `=`, `:` and `,`, so a name
  with a space or a comma counts. A process whose main thread has exited is read through its other
  threads, and a live thread that cannot be read makes the scan incomplete;
- **a live unix socket's directory**: the path every bound socket in `/proc/<pid>/net/unix` shows (an
  ssh-agent's `ssh-XXXX/agent.N`), since a process's fds show a socket only as `socket:[inode]`. The
  table of every network namespace any thread is in is read through a live thread in it, the next
  one if that one exits or is no longer in the namespace after the read;
- **anything an agent box uses**: a path bound into a running container, or held by a process inside
  one in the same ways, both as the box names it and as the host path its mount gives it (with the
  host's root bound at `/workspace`, the box's `/workspace/used` is the host's `/used`). A box that has a parent of the path bound (every box has all of `~/src`)
  does not hold the path by that alone;
- **uncommitted or unpushed work**: a change or an untracked file `git status` shows, a commit on no
  remote branch (on `HEAD` or on any local branch), a stash, and in a jj workspace a change no remote
  bookmark has or a file jj has not recorded (one too large to snapshot, or untracked). A
  submodule's repository, under the parent's `.git/modules` (even after `git submodule deinit`),
  goes with the parent and is checked as a whole repository;
- **anything with a filesystem mounted in it**;
- **an entry of the tmp roots with an `OWNER` file**: `scripts/work-dir` writes one for a lane that
  wants its directory kept, and nothing here removes it. An entry with no `OWNER` goes once the
  rules below allow it;
- **Docker images tagged `:pin` or `:keep`**, and the tags of a local build, which no registry can
  give back.

**Every check fails closed.** A check that fails, or an answer it cannot read whole, keeps the thing
it was about, and the run exits 1. What processes hold is read for this user's processes from
`/proc`, and for every process in each running container from inside that container, as root there.
A process that exits while it is read is skipped. A live one whose read fails, a container whose
scan fails or does not finish, or a tool the container lacks makes the scan incomplete, and an
incomplete scan keeps everything its step would remove.

Run as root, `agent-clean` reads every process whole, and any error on a live one, a permission error
too, makes the scan incomplete. A dry run as another user cannot: the kernel shows it only the
arguments of another user's process, or of one of its own that is not dumpable, and the dry run
names those of its own. That is why `--apply` needs root.

## What it removes, biggest first

| step | what goes | and only when |
| --- | --- | --- |
| `go-caches` | each Go build cache, whole: a directory holding `trim.txt` and Go's `README`, at most four levels below `/mnt/scratch/<user>`, `/mnt/nvme/<user>` and `~/.cache`. That covers the shared `GOCACHE`, Go's default `~/.cache/go-build`, each worktree's own and each agent box's | no `go`, `compile`, `link`, `asm`, `cgo` or `vet` process runs on the box, for any user (read again before each cache), and nothing holds the cache. It is renamed away first, so a build that starts meanwhile makes a new one |
| `bazel` | each Bazel output base under `~/.cache/bazel/_bazel_<user>`; the repository cache (`cache`) and the unpacked releases (`install`) there | its server is not running: its `server/server.pid.txt` is absent or names a process that is gone, and a pid file it cannot read keeps it. For `cache` and `install`, no Bazel server (`A-server.jar`) runs at all. Write access is given back first, since Bazel makes parts read-only |
| `buck2` | each `buck-out` directory, at most four levels below `~/src`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt` | nothing holds it: a running daemon keeps files in it open |
| `worktrees` | each linked git worktree directly under `~/src/<repo>/.worktrees`, `~/.worktrees`, `~/Code` and `/mnt/{nvme,scratch}/<user>/wt`, through `git worktree remove`, then `git worktree prune` | nothing holds it and it holds no work: no uncommitted change or untracked file, no commit on HEAD that is on neither a remote branch nor a local one (a detached HEAD's own commits), no commit its HEAD reflog names that no branch, tag or remote branch has (removal deletes that reflog), no repository with work anywhere in it, ignored folders too, since `git worktree remove` takes those, and no ignored file outside the build outputs a tool makes again (`node_modules`, `target`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `dist`, `build`, `bazel-*`, `buck-out`, `.gradle`, `.next`, `.turbo`, `.cache`): an ignored `.env`, data file or note keeps it. A branch's commits stay in the repository when its worktree goes. A worktree git refuses to remove without `--force` (locked, changed since the checks, or holding a submodule) is kept, not a failure. The dry run counts the ignored entries in each, which go with it |
| `temp` | each top-level entry of `/mnt/{scratch,nvme}/<user>/tmp` and `/mnt/{scratch,nvme}/<user>/session-tmp`, in batches of 200, with the processes read again before each batch, every check of an entry run just before its removal, and `df` after each batch | nothing in it changed (mtime or ctime) for 2 days, it has no `OWNER` file, every file in it is this user's, nothing holds it, and every git repository or jj workspace inside it holds no work. A bare git repository inside it keeps it, and so does a walk of it that does not finish in 120 s |
| `docker` | build records unused for 7 days (`docker builder prune`), untagged images over 7 days old (`docker image prune`), and the tags of each image no container uses that is over 7 days old and that a registry can give back: the tag's repository names a registry host (`gcr.io/...`, `localhost:5000/...`) and the image holds a digest from that repository | the image is tagged neither `:pin` nor `:keep`, and no container, running or stopped, uses it. A local build's tags stay. A failed Docker query removes no image; `docker image rm` without `--force` refuses one a container started since |

Docker dates an image by when it was built, not by when it was pulled or last used. An image with no
`RepoDigests` exists only on this box and cannot be pulled again: tag it `:keep` if it matters. Each
`docker builder prune` walks every build record and takes tens of seconds even when it frees nothing.

For `session-tmp`, `devbox/session-scratch-reap` removes a session's directory sooner: by whether
the session is still alive, not by age. Run it with `--dry-run` first.

A `--disk_cache` directory a repository's `.bazelrc` names, or an output base it moves with
`--output_user_root` or `--output_base`, is outside the roots above: point `AGENT_CLEAN_BAZEL_ROOTS`
at it. Each step's roots can be set the same way (`devbox/agent-clean`'s header names the settings).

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

Over Envoy, to `notifications.role.lead-box-health`, falling back to the SRE's session when nobody
holds the role:

1. **A cleaner has stopped working**: a step has failed three attempted runs in a row.
2. **The cleaning freed nothing for three days**: three daily observations in a row in which the
   cleaners reported removing nothing. A run whose steps were all skipped, or none of which
   reported, does not count. Observations count once per UTC day, so the timer's jitter skips no
   day and a second run by hand the same day does not count again.

Both notices repeat only when their count doubles. `unit-health-watch` reports a run that fails or
never ends, using the timer's `max_run` in `devbox/expected-timers.txt`, which is the unit's
`TimeoutStartSec` (2 h).

### Running it by hand

```bash
box-cleanup --dry-run                      # the steps and the filesystems; runs nothing
box-cleanup                                # the sweeps now
box-cleanup --only tmp-stale-reap          # one cleaner, repeatable, still logged
box-cleanup --no-alert                     # run and log, send nothing
box-cleanup --report                       # the state and the last five runs
```

For a test against a scratch tree: `BOX_CLEANUP_STATE` (the state file), `BOX_CLEANUP_LOG`,
`BOX_CLEANUP_ENVOY_URL`, `BOX_CLEANUP_STEP_TIMEOUT`, `BOX_CLEANUP_STEPS` (stand-in step lines,
`<name>|<paths>|<command>`), `BOX_CLEANUP_NOW` (the run's clock, in epoch seconds) and
`BOX_CLEANUP_DF`, a command printing `<mount> <avail> <total>` lines.

### Updating a dev box

`scripts/dotfiles-sync`, which moves a dev box's `~/.dotfiles` onto main, and
`scripts/dotfiles-publish`, which runs its tools step, run `installers/expected-timers.sh` after
every update. It arms every timer `devbox/expected-timers.txt` names, and disarms every timer still
linked, however the link is written, to a unit file the repository no longer has, so an update that
adds or deletes a timer takes effect without running `devbox/install.sh` again.
