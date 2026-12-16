# Cleaning the dev box's disks

An agent cleans this box by hand. This file says what it removes, what it must keep, and the
commands for each step, biggest first. One timer still runs on its own: the daily temporary-file
sweeps at the end of this file. Nothing else cleans the disks.

## What to keep

Whatever its age, keep:

- **anything a running process holds**: an open file, a working directory, an executable, a mapped
  file or an argument under it, a `TMPDIR` or `AGENT_SESSION_SCRATCH` that names it, and anything
  an agent box has bound in or works in (`held` and `boxed` below check these);
- **uncommitted or unpushed work**: a worktree with any change `git status` shows, untracked files
  included, or a commit no remote branch has;
- **Docker images tagged `:pin` or `:keep`**.

Files another user owns cannot be removed by this user: a directory that holds one stays.

## Before you start

Paste these into your shell. Each step below uses them. Every check fails closed: a query that
fails, or an answer that cannot be read, keeps the thing it was about.

```bash
# disks: free space on the box's disks. Run it before each step and again after it. A du of these
# trees does not finish in minutes; df answers at once.
disks() { df -h --output=target,avail,pcent / /mnt/scratch /mnt/nvme 2>/dev/null; }

# held ROOT: the entries directly under ROOT that one of this user's processes holds, one per line
# (devbox/proc-holds.sh reads /proc). It fails, and nothing under ROOT may go, when the scan does
# not finish within 10 minutes.
held() {
    local out
    out="$(bash -c '
        source ~/.dotfiles/devbox/proc-holds.sh
        root="$(realpath -e -- "$1")" || exit 1
        deadline=$((EPOCHSECONDS + 600))
        hit() {
            [[ "$3" == "$root" ]] && return 0
            local rest="${3#"$root"/}"
            echo "$root/${rest%%/*}"
            echo "$root/${rest%%[[:space:]/]*}"
        }
        proc_holds /proc "$root" hit TMPDIR AGENT_SESSION_SCRATCH ||
            { echo "held: the scan of /proc did not finish ($stream_end)" >&2; exit 1; }
    ' held "$1")" || return 1
    [[ -z "$out" ]] || sort -u <<<"$out"
}

# box_paths: what the running agent boxes use, as host paths: each path bound into a container, and
# each path a process in one has as its working directory, executable, root, open file, mapped file
# or absolute argument, read inside the container. A box binds a host path at the same path, and its
# processes run as another user, whom `held` cannot see. It ends with the line `#ok` only when every
# query worked; without it, `boxed` keeps everything. Set BOX_PATHS once per step.
box_paths() {
    local ids c out paths=""
    ids="$(docker ps -q)" || return 1
    for c in $ids; do
        out="$(docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "$c")" || return 1
        paths+="$out"$'\n'
        out="$(timeout 60 docker exec -u 0 "$c" sh -c '
            for p in /proc/[0-9]*; do
                for l in "$p/cwd" "$p/exe" "$p/root" "$p"/fd/*; do readlink "$l" 2>/dev/null; done
                awk "\$6 ~ /^\\// { print \$6 }" "$p/maps" 2>/dev/null
                tr "\0" "\n" <"$p/cmdline" 2>/dev/null | grep "^/"
            done
            true')" || return 1
        paths+="$out"$'\n'
    done
    out="$(grep -v '^$' <<<"$paths" | sort -u | xargs -r -d '\n' realpath -m --)" || return 1
    [[ -z "$out" ]] || sort -u <<<"$out"
    echo '#ok'
}
# boxed PATH: true when a box uses PATH or something under it, or when BOX_PATHS is not a whole
# answer. A box that has a parent of PATH bound (every box has all of ~/src) does not count by that
# alone; what its processes use does.
boxed() {
    local p
    grep -qx '#ok' <<<"$BOX_PATHS" || return 0
    p="$(realpath -e -- "$1")" || return 0
    awk -v p="$p" '$0 == p || index($0, p "/") == 1 { found = 1 } END { exit !found }' <<<"$BOX_PATHS"
}
BOX_PATHS="$(box_paths)" || echo "box_paths failed: boxed now keeps everything"
```

## What to remove, biggest first

### 1. Go build caches

Every Go build cache goes whole, but only while no `go`, `compile` or `link` process runs on the
box, for any user. Go rebuilds what it cannot find, so a removed cache costs only build time. A
build that is running may have looked up an entry and not yet opened it, and removing the entry
under it breaks that build, so do not remove anything while one runs: wait for a quiet moment.

The caches are the shared `GOCACHE` (`/mnt/scratch/<user>/gocache`, or `/mnt/nvme/<user>/gocache`
on a box without `/mnt/scratch`), Go's default `~/.cache/go-build`, each worktree's own, and each
agent box's (`<box-cache>/<box>/go-build` under `/mnt/scratch/<user>/box-cache`). Go marks each
cache with a `trim.txt` and a `README`:

```bash
go_caches() {
    find "/mnt/scratch/$USER" "/mnt/nvme/$USER" ~/.cache -maxdepth 4 -name trim.txt -printf '%h\n' 2>/dev/null |
        while read -r d; do
            head -n 1 "$d/README" 2>/dev/null |
                grep -q '^This directory holds cached build artifacts from the Go build system' && echo "$d"
        done
}
# go_build: exit 0 when a Go build runs anywhere on the box, 1 when none does, anything else when
# pgrep could not tell.
go_build() { pgrep -alx 'go|go1\..*|compile|link|asm|cgo|vet'; }

disks
go_build; [[ $? == 1 ]] || echo "a Go build is running, or pgrep failed: remove no Go build cache now"
go_caches | while read -r d; do
    go_build >/dev/null; [[ $? == 1 ]] || { echo "a Go build started, or pgrep failed; stopping before $d"; break; }
    mv -T -- "$d" "$d.removing.$$" && rm -rf --one-file-system -- "$d.removing.$$"
done
disks
```

The rename comes first, so a build that starts during the removal makes a new cache instead of
reading a half-removed one.

### 2. Bazel and buck2 outputs and caches

**Bazel.** Each output base is a directory under the output user root, by default
`~/.cache/bazel/_bazel_<user>/<hash>`; a repository's `.bazelrc` may move it with
`--output_user_root` or `--output_base`. An output base goes when its server is not running and
nothing holds it. Bazel makes parts of it read-only, so give write access back first:

```bash
disks
root=~/.cache/bazel/_bazel_$USER
BOX_PATHS="$(box_paths)"
keep="$(held "$root")" || keep=ALL
for base in "$root"/*/; do
    base="${base%/}"
    [[ -d "$base/server" || -d "$base/execroot" ]] || continue     # install/ and cache/ are not output bases
    pidfile="$base/server/server.pid.txt"
    if [[ -e "$pidfile" ]]; then                                    # a pid whose process is gone: the server ended
        pid="$(cat "$pidfile")" || continue
        [[ "$pid" =~ ^[0-9]+$ && ! -d "/proc/$pid" ]] || continue   # its server runs, or the file is not a pid
    fi
    [[ "$keep" == ALL ]] || grep -qxF "$(realpath "$base")" <<<"$keep" && continue
    boxed "$base" && continue
    chmod -R u+w -- "$base" && rm -rf --one-file-system -- "$base"
done
disks
```

The shared caches, `$root/cache/repos` (the repository cache), `$root/install` (the unpacked Bazel
releases) and any `--disk_cache` directory a `.bazelrc` names, go only when no Bazel server runs at
all: `pgrep -af 'A-server\.jar'` exits 1 (0 means one runs; anything else, that pgrep could not
tell). Remove them with the same `chmod -R u+w` and `rm -rf --one-file-system`.

**buck2.** Each project keeps its outputs in `buck-out/` at its root. A `buck-out` goes when no
process holds anything in it (`held` on its project root lists no `buck-out`) and no box uses it
(`boxed`). Its daemon keeps files there open while it runs, so a project whose daemon runs is held.

### 3. Worktrees

A worktree goes when all three hold:

- no process is inside it: `held` on its parent does not list it, and `boxed` is false;
- `git status` is clean: `git -C "$wt" status --porcelain --untracked-files=all` prints nothing;
- every local commit is on a remote branch: `git -C "$wt" log --oneline -1 HEAD --not --remotes`
  prints nothing.

A worktree that is also a jj workspace (a `.jj` directory) stays unless
`jj -R "$wt" log --no-graph -r 'remote_bookmarks()..@ ~ empty()'` prints nothing, which covers
both its uncommitted changes and its unpushed commits. A worktree `git worktree lock` locked stays.
Ignored files do not count in `git status`: look at `git -C "$wt" status --short --ignored` once,
and keep the worktree if anything ignored there is not a build output or a cache (a `.env`, a
data file).

Worktrees are under `~/src/<repo>/.worktrees`, `~/.worktrees`, `~/Code` and `/mnt/nvme/<user>/wt`;
each repository lists its own with `git worktree list`. Remove one through git, which refuses one
that is not clean or is locked. A check that fails keeps the worktree:

```bash
disks
BOX_PATHS="$(box_paths)"
for parent in ~/src/*/.worktrees; do                   # then ~/.worktrees, ~/Code and /mnt/nvme/$USER/wt
    keep="$(held "$parent")" || continue
    for wt in "$parent"/*/; do
        wt="$(realpath "$wt")"
        [[ -f "$wt/.git" ]] || continue                  # a worktree's .git is a file
        grep -qxF "$wt" <<<"$keep" && continue
        boxed "$wt" && continue
        changes="$(git -C "$wt" status --porcelain --untracked-files=all)" || continue
        unpushed="$(git -C "$wt" log --oneline -1 HEAD --not --remotes)" || continue
        [[ -z "$changes$unpushed" ]] || continue
        if [[ -d "$wt/.jj" ]]; then
            unpushed="$(jj -R "$wt" log --no-graph -r 'remote_bookmarks()..@ ~ empty()')" || continue
            [[ -z "$unpushed" ]] || continue
        fi
        git -C "$wt" worktree remove "$wt" && echo "removed $wt"
    done
done
disks
```

Then run `git worktree prune` in each repository.

### 4. Temporary and session directories

The roots are the hand-made working directories (`/mnt/scratch/<user>/tmp`, `/mnt/nvme/<user>/tmp`)
and each agent session's own `TMPDIR` (`/mnt/scratch/<user>/session-tmp`,
`/mnt/nvme/<user>/session-tmp`). The root-resident `/tmp` is the daily sweep's (below).

An entry at the top of a root goes when nothing in it, at any depth, was modified or changed in
2 days, no process holds it, no box uses it, every file in it is this user's, and it has no
`OWNER` file (`scripts/work-dir` writes one for a lane that wants its directory kept). Count the
candidates, then remove them in batches, with `df` after each batch:

```bash
root="$(realpath -e "/mnt/scratch/$USER/session-tmp")"      # then each of the other three roots
BOX_PATHS="$(box_paths)"
keep="$(held "$root")" || { echo "held could not scan /proc; leave $root for now"; keep=ALL; }
list="$(mktemp)"
[[ "$keep" == ALL ]] || find "$root" -mindepth 1 -maxdepth 1 -print0 | while IFS= read -r -d '' e; do
    grep -qxF "$e" <<<"$keep" && continue
    boxed "$e" && continue
    [[ -e "$e/OWNER" ]] && continue
    recent="$(find "$e" -xdev \( -mmin -2880 -o -cmin -2880 -o ! -user "$USER" \) -print -quit 2>/dev/null)" || continue
    [[ -z "$recent" ]] && printf '%s\0' "$e"
done >"$list"
echo "$(tr -cd '\0' <"$list" | wc -c) entries to remove from $root"
xargs -0 -n 200 -r sh -c 'rm -rf --one-file-system -- "$@"; echo "removed $# entries"; df -h --output=avail "$0"' \
    "$root" <"$list"
rm -f "$list"
```

For `session-tmp`, `devbox/session-scratch-reap` removes a session's directory sooner: by
whether the session is still alive, not by age. Run it with `--dry-run` first.

### 5. Docker build cache and images

Docker dates an image by when it was built, not by when it was pulled or last used. An image that
has no `RepoDigests` exists only on this box and cannot be pulled again: tag it `:keep` if it
matters.

```bash
# old_images: the images no container, running or stopped, uses, built over 7 days ago, with no
# :pin or :keep tag: their tags, or the id of one with none. It prints nothing and fails when a
# Docker query fails.
old_images() {
    local ids used=() listed image_ids=() rows cutoff id created tags out=""
    ids="$(docker ps -aq --no-trunc)" || return 1
    if [[ -n "$ids" ]]; then
        mapfile -t used < <(printf '%s\n' "$ids")
        rows="$(docker inspect -f '{{.Image}}' "${used[@]}")" || return 1
        mapfile -t used < <(printf '%s\n' "$rows")
    fi
    listed="$(docker image ls -q --no-trunc)" || return 1
    [[ -n "$listed" ]] || return 0
    mapfile -t image_ids < <(sort -u <<<"$listed")
    rows="$(docker image inspect -f '{{.Id}}{{"\t"}}{{.Created}}{{"\t"}}{{join .RepoTags " "}}' "${image_ids[@]}")" || return 1
    cutoff="$(date -u -d '7 days ago' +%s)" || return 1
    while IFS=$'\t' read -r id created tags; do
        [[ " ${used[*]} " == *" $id "* ]] && continue
        created="$(date -u -d "$created" +%s)" || continue
        ((created < cutoff)) || continue
        [[ " $tags " == *":pin "* || " $tags " == *":keep "* ]] && continue
        out+="${tags:-$id}"$'\n'
    done <<<"$rows"
    printf '%s' "$out"
}

disks
docker builder prune --force --filter until=168h                # build records unused for 7 days
docker image prune --force --filter until=168h                  # untagged images over 7 days old
if old="$(old_images)"; then
    [[ -z "$old" ]] || xargs -r -n 20 docker image rm <<<"$old"
else
    echo "a Docker query failed: remove no image now"
fi
disks
```

`docker image rm` without `--force` refuses an image a container uses, so a container started
since the list was made keeps its image. Each `docker builder prune` walks every build record and
takes tens of seconds even when it frees nothing.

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
linked to a unit file the repository no longer has, so an update that adds or deletes a timer
takes effect without running `devbox/install.sh` again.
