# dotfiles-follow

Keeps a machine's `~/.dotfiles` on origin's main, writes the machine's knives registry copy again
when `knives/repos.toml`, the workspaces path or the render script changed, then installs mise and
omp pins. A git checkout moves by fast-forward; a colocated jj checkout moves through
`scripts/dotfiles-sync`. When it cannot follow, write the copy or install tools, it writes a report
to its own log, once per condition. It sends no alert and no message
(dispatch://INFRA-2022/comment/0f96263e-1a85-4f29-85b3-ec713e6acf7b).

Armed by `oryx/install.sh` on oryx as the `dotfiles-follow` user timer
(`devbox/dotfiles-follow.{service,timer}`). The timer has `OnUnitActiveSec=10min`: it starts a run
10 minutes after the previous one started, or at once when that run took longer (on 2026-11-06
from 10:35Z to 12:02Z each run took 14 min 32 s and the next began the second it ended).

sami-devbox no longer arms it. Sami's test for a timer on his dev box
(dispatch://INFRA-2022/ask/b5ddab54-8ba0-40e8-b4ba-c2dcb291ca5c, 2026-11-08): "You agents are able
to freely modify my dot files. So these can be just as unauthorized as anything else. ... We don't
need custom timer units for it. Just because something was done in response to a request of mine
doesn't mean I authorized it." On two timers that watched nothing
(dispatch://INFRA-2022/ask/4badbed6-a78d-4405-adcb-cbe2679e12d3, 2026-11-09): "Both go. Stop the
tick too, or move its wake and its readings somewhere that is not a timer on my box." No answer of
his approves this timer. There `~/.dotfiles` moves onto main when `scripts/dotfiles-publish` runs
from it, or by `scripts/dotfiles-sync local`; other machines are moved by `scripts/dotfiles-sync`.

On oryx the unit has no drop-in. Until oryx's user manager reloads its units
(`systemctl --user daemon-reload`), it still runs the command line of the drop-in it loaded
before, `dotfiles-follow --no-hook-sweep`.

```sh
dotfiles-follow                  # one run, as the timer does it; its reports go to stdout
journalctl --user -u dotfiles-follow.service -n 50
jq . /mnt/nvme/$USER/tmp/dotfiles-follow/state.json   # open conditions, last run, last outcome
```

That is `~/.dotfiles`' state file, by any spelling of its path. Where `/mnt/nvme/$USER/tmp` is not
writable, it is `dotfiles-follow/state.json` under what the code reads,
`os.environ.get("XDG_STATE_HOME", ~/.local/state)`: `$XDG_STATE_HOME` when that variable is set,
and `~/.local/state` only when it is unset. An `XDG_STATE_HOME` set to an empty value is used as
given, which puts the file at `dotfiles-follow/state.json` relative to the directory the run starts
in. A run of any other checkout with no `--state` keeps a file of its own beside it,
`state-<key>.json`, whose key is the first 16 hex digits of the sha256 of the checkout's resolved
path, its bytes as they are, UTF-8 or not
(`printf %s "$(realpath <checkout>)" | sha256sum | cut -c1-16`), so nothing that run judges or
records reaches `~/.dotfiles`' state.
`--state` names any file, for any checkout; the rule below says what a run of another checkout
records there.

`--no-hook-sweep` is accepted and ignored, because oryx's user manager passes it until its next
`daemon-reload`.

`dotfiles-follow --team-catalog [--installer] [--repo DIR]` runs the marketplace part of step 7.
It returns `0` on success or `1` on ordinary failure. Without `--installer` it runs the personal
Oh My Pi and Claude Code updates. With `--installer` it runs only Oh My Pi, including fresh
installs. An installer-mode failure returns `3` unless the step confirmed under lock that any
earlier switch and any switch started by this run have settled.

The step saves the lock's original working bytes for restoration and leaves the Git index alone.
The next run settles an interrupted cutover under the marketplace locks before starting updates.
On recovery failure, the step reports why and keeps the saved state for retry. On `SIGTERM` it stops
the running command and attempts any rollback already registered. It exits `143`, or `3` in installer
mode if the switch state remains unknown. The next locked run discards an earlier reservation or
settles a switch interrupted by `SIGKILL`. The installer stops before other marketplace commands when
the team step exits `3` or reports a signal status such as `137` for `SIGKILL`.

`dotfiles-follow --catalog-needs-tools [--repo DIR]` only reads state. It returns 0 if the
published catalog needs a tools run, 1 if it is current or unmanaged, and 2 when it cannot tell.
It asks GitHub for the team catalog's Git HEAD only when the personal Oh My Pi or Claude Code
registry has a managed user install of `engineering` or `dev-infra`.
An outside marketplace refresh does not count as success: the tools step records success only
after the two updater steps pass and each managed download matches the published commit.

## Why

The follower installs the committed mise pins. It preserves edits to the marketplace lock,
including an edit it cannot parse, instead of guessing that a person did not make it.

## A checkout other than `~/.dotfiles`

Git mode follows any `--repo`, and `DOTFILES_DIR` names the default one. One rule says what a run
of a checkout other than `~/.dotfiles` does:

- **(A) Guarded writes run only for `~/.dotfiles`; additive writes run for any checkout.** A
  guarded write from another checkout would point the machine at that checkout. The guarded
  writes are the knives registry copy (step 6), and the omp rule links and the marketplace
  plugins, the team catalog's fetch and move included (step 7). Another checkout logs each one it
  skips and goes on. The additive writes are `mise install` of the checkout's own pins into the
  shared `MISE_DATA_DIR`, under the install lock (step 7); and Bun's cache (step 7).
- **(B) Judgments and records go to the state file the run uses.** On a file other than
  `~/.dotfiles`' (its own, by default) another checkout opens and clears its own conditions,
  `TOOLS NOT INSTALLED` included, as `~/.dotfiles` does on its file. Its tools pass records HEAD
  (`tools_ok_head`) and pairs that HEAD with the running follower's SHA-256 (`tools_ok_code`).
  Skipping tools requires that pair for the current HEAD and running follower. It never renders,
  so it never judges `KNIVES REGISTRY NOT WRITTEN`. A run of another checkout on `~/.dotfiles`' file,
  named by `--state` (by any spelling of its path), records nothing: it takes that file's lock,
  so it never runs beside the timer's run, and reads the file, but commits nothing to it.
  `~/.dotfiles`' conditions, `tools_ok_head`, `tools_ok_code`, `head`, `target`, `last_outcome`,
  `last_run` and `fetch_failures` stay byte for byte as they were, commits made
  mid-run included. That run opens and clears no condition, so it writes no report: each problem
  it found is a line of its output that starts `not recorded: <repo> is not ~/.dotfiles, and <file>
  is ~/.dotfiles's state file, which only a ~/.dotfiles run writes. This run found <headline>: `.
  Since it records nothing, it runs its tools step every run until `~/.dotfiles` passes at that
  HEAD; after that it skips the step.

## Colocated jj checkouts

When `~/.dotfiles` has `.jj` and `jj --version` works, follow runs
`~/.dotfiles/scripts/dotfiles-sync --here ""` while it holds follow's state lock. This is the only
checkout that follow moves this way. The sync keeps the working-copy change in `@`, rebases it
onto `main@origin`, and abandons commits whose changes main already has. Follow never describes,
commits, or pushes.

For this mode, following means git `HEAD` equals `origin/main`. The git dirty-file and kept-file
checks do not apply. A failed `jj git fetch` makes dotfiles-sync exit 75, which follow counts
toward `--fetch-grace`; every other non-zero sync exit is an immediate sync condition. Follow
sets the sync lock wait one second below its sync timeout, so a held lock reports its own refusal.
Follow refuses to move a checkout with a missing, malformed or conflicted marketplace lock.

## What one run does

1. A git checkout runs `git fetch origin main`; a colocated jj checkout runs `jj git fetch` through dotfiles-sync.
2. **Refuses** while the checkout holds any change git sees: a tracked file modified, staged,
   deleted or in conflict; an untracked file that no `.gitignore` covers; a merge, rebase or
   cherry-pick in progress. The kept files below are one exception. A tracked file modified in
   the work tree to exactly the bytes and mode origin/main holds is another: its edit is
   discarded right before the fast-forward, which writes the same bytes.

   The follower preserves changes to `omp/plugins/omp-plugins.lock.json`. A valid local edit is a
   kept file. A missing, malformed or conflicted lock blocks the move. The follower does not
   replace it from Git, even when HEAD already equals origin/main.
3. **Refuses** when origin/main is not a fast-forward of HEAD (HEAD has commits origin/main lacks).
4. **Refuses** when the commits to take change a kept file that is modified here.
5. `git merge --ff-only origin/main`. A report when git refuses.
6. On every run that leaves HEAD at origin/main (in git mode, with no uncommitted change), after
   any fast-forward or jj move: `scripts/knives-registry-render --if-changed`, bounded by
   `--check-timeout` (180 s). It renders `knives/repos.toml` into `~/.config/knives/repos.toml`
   as `installers/knives.sh` does, and records what the render depends on in
   `~/.config/knives/repos.toml.source-sha256`: the sha256 of the file it rendered, the oh-my-pi
   workspaces path it wrote (`/mnt/nvme/<home name>/omp-worktrees/branches` where the big local
   disk's directory `/mnt/nvme/<home name>` exists and the deepest existing directory of that path
   is writable, else `~/.worktrees/oh-my-pi`; an agent box mounts that directory owned by root),
   the sha256 of `scripts/knives-registry-render` itself, whose sed is the render's rule, the
   sha256 of the bytes it wrote to the copy, and the real path of `knives/repos.toml`, the file
   `knives register` writes a new entry into. It writes nothing while the copy
   is a plain file and the record holds all five as this run has them. So a merged change to the
   registry reaches the machine with no person's command; a copy rendered while that directory was
   absent or not writable is rendered again once it can be used; and a merged change to the
   render script
   renders again although `knives/repos.toml` did not change. A copy that a person edited by hand
   since the render last wrote it (its sha256 differs from the record's) is never replaced, by
   this step or by an install: the render prints the edit as a diff, says the entry belongs in
   `knives/repos.toml`, and exits 3 with the copy and the record as they were, which opens
   `KNIVES REGISTRY NOT WRITTEN` until the entry is committed there and the copy is removed. (On
   2026-12-17 a `[repos.pulumi]` entry was pasted into the copy, and a render for an unrelated
   registry change deleted it at 2026-12-19T12:28:41Z.) A record an older render wrote has no
   copy line; where it names this source and this workspaces path, the copy that render wrote was
   this render, so a hand edit is protected there too. A symlink at the copy's path is replaced
   by a plain file. A directory there is never replaced: the render fails.
   A failed render is a condition and stops nothing: the tools step still runs. A `~/.dotfiles`
   with no `scripts/knives-registry-render` (a main older than the step) or no `knives/repos.toml`
   skips it, and an open condition clears. The render runs only for `~/.dotfiles` (rule A, above):
   another `--repo` (or `DOTFILES_DIR`) logs
   `registry: <repo> is not ~/.dotfiles; knives registry copy not written` and writes no copy.
7. After a fast-forward, until tools pass at HEAD with the running follower's code, and when the
   published team catalog changes. A successful run records the current HEAD and the SHA-256 of the
   follower file it started from together in `tools_ok_code`. A fast-forward can replace that file
   while the old code still runs. Its marker carries the digest of the old file, so the next run
   runs tools with the new code. If a released follower updates only `tools_ok_head`, any retained
   `tools_ok_code` still carries the head of its earlier pass.
   Then
   `scripts/omp-link-rules`, which links `omp/rules/*.md` into `~/.omp/agent/rules/`, only for
   `~/.dotfiles` (rule A, above), as `dotfiles-sync`'s tools step does: a link made from another
   checkout would point every session's rules at it. Another `--repo` logs
   `rules: <repo> is not ~/.dotfiles; omp rules not linked` and goes on. Then
   `mise install`, `bun install --frozen-lockfile` in `omp/plugins`, then, only for `~/.dotfiles`,
   the marketplace step below.
   `installers/omp.sh` links `~/.omp/plugins` to `~/.dotfiles/omp/plugins`, so an omp command from
   another checkout would write this machine's plugins. Another `--repo` logs
   `plugins: <repo> is not ~/.dotfiles; marketplace plugins not upgraded`, runs no omp command
   and goes on to the pin check.
   `mise install` holds `$MISE_DATA_DIR/.dotfiles-install.lock` (waiting for it at most
   `--mise-timeout`), the lock `oryx/install.sh`'s `op` step, `dotfiles-sync`'s tools step,
   `agent-session`, `shims/knives`, `installers/mise.sh` and `installers/librarian-harness-host.sh`
   hold too, so installs on one `MISE_DATA_DIR` never run side by side and a launch waits for a
   running install. That `mise install` alone gets `DOTFILES_INSTALL_LOCK_HELD=1`, so a knives
   call under it that lacks its pin exits 127 at once instead of waiting on the lock. mise, Bun,
   the omp commands and the pin check get the `MISE_CACHE_DIR` that the checkout's `.bashrc`
   gives a shell (read under `--check-timeout`), so this mise and a session's take the same
   per-version lock in mise's cache.
   The marketplace step starts with the team catalog step (`team_catalog_step`). The team catalog
   is the catalog of `theorem-labs/verification-skills`, and the step owns four of its plugins:
   `verification`, `tasks`, `engineering` and `dev-infra`. The code does not hardcode the catalog
   name. Oh My Pi names a registration after its catalog, and the step reads the name there.
   - If `$XDG_CONFIG_HOME/omp/skip-marketplaces` (default: `~/.config/omp/skip-marketplaces`)
     lists the source, the step skips the catalog without changing existing installs.
   - It runs `shims/omp plugin marketplace list` first. On a machine with no registration of the
     repository and none of the four installed under a catalog name that no registration holds,
     no move can be under way: the step fetches nothing and runs no other omp command.
   - Otherwise it fetches the catalog once in each run, whatever the installed versions. It runs
     `plugin marketplace update <name>` for each registration of the repository, in the order
     `list` prints them, until one succeeds. Only when none succeeds, or none exists, it runs
     `plugin marketplace add theorem-labs/verification-skills`. The name of the registration whose
     fetch succeeded is the catalog's current name. A fetch that fails uninstalls nothing and
     removes no registration.
   - When the catalog's name changed, the step moves the four to the new name. A plugin to move is
     one of the four installed under another name that a registration of the repository holds, or
     that no registration holds; one of another repository's catalog stays. The step runs
     `plugin uninstall <plugin>@<old name>` for each plugin to move, then
     `plugin install <plugin>@<new name>` for each of the four not under the new name, except one
     whose uninstall failed, with that plugin's entry taken out of the lock first (omp refuses an
     install whose name the lock holds). Only once all four are under the new name does it run
     `plugin marketplace remove <old name>`. So the old registration marks a move that failed half
     way, and the next run ends it.
   - Follow installs one of the four only to end such a move. Bootstrapping stays an `install.sh`
     job.
   - It runs `plugin upgrade <plugin>@<current name>` for each of the four that is below its lock
     entry, with no second fetch.
   - A manifest-only release requires the replacement plugin to be installed and active before
     either legacy plugin upgrades. If the marketplace step fails, it restores the saved Oh My Pi
     downloads and their registrations. If it cannot confirm or restore a download, it keeps the
     backup and reports its path. Outside the repository-to-clone switch, an earlier successful
     package install or upgrade stays in place for the next run.
   - The replacement plugin is `agent-infra`, whose catalog is in `theorem-labs/agent-infra`, a
     2.8 GB repository. Oh My Pi has no sparse clone, so it reads that catalog from a clone this
     step keeps: `agent-infra-catalog` in `$XDG_DATA_HOME` (default `~/.local/share`), cloned with
     `--depth 1 --filter=blob:none --sparse`. The sparse checkout includes `.claude-plugin` and
     `plugins/agent-infra` plus files directly in their parent directories, including the root.
     The step registers the clone as a local catalog, as described in the
     `theorem-labs/verification-skills` README.
     - Oh My Pi never fetches a local catalog, so on every run where `agent-infra` is registered the
       step first brings the clone to `main` as published: `fetch` of `main` by name, then
       `checkout --force` and `clean -ffdx`, and it stops unless the clone then matches `main`
       exactly. The clone is not a place to edit. A failed fetch is a failure of the step, which
       exits non-zero; nothing installs from the clone in that run, and the installed version keeps
       loading. After a successful refresh, the user installation must match the fetched files
       even when the catalog has no version or the team catalog has removed its legacy entries.
       The installer skips the removed legacy entries and installs the replacement.
     - A refresh locks the registered clone and its parent until the marketplace step finishes,
       even when another data home points to that clone.
       Recovery uses the shared switch record and plugin files without opening the earlier run's
       private clone path.
     - Before switching a repository registration, the step checks the systemd user launcher and
       saves the registry, catalog file, lock, installed records, package store and runtime links.
       It changes the registry by one atomic rename. If the rename from the backup crosses a
       mount, the step records a stage beside the registry before creating it. User-scoped
       plugin commands run outside the project during the switch and on later refreshes, with
       the checkout's tool pins.
       Follow also saves any other marketplace download it refreshes during the switch.
       The old full download stays in place until success. The registry lock protects a
       reservation recorded before allocating the backup. After interruption, the next run
       settles the recorded switch under that lock before reading the working lock or invoking
       native plugin commands. Rollback checks each saved file and the names, types, contents
       and link targets in each saved directory before restoring. A directory already moved
       during rollback must still have its saved inode and contents. If the required evidence
       is missing or differs, recovery reports where it stopped and keeps the backup.
     - After success, the old download moves to `omp/plugins/cache/.retired-marketplaces` by rename.
       The step stamps a uniquely named empty directory for the fixed checkout path before
       an atomic rename in the follower itself. A kill before the rename leaves the fixed path
       free for retry. Git writes only after the rename and ownership check. The step clears the
       checkout stamp when it publishes the clone or retires the staging checkout.
       A refused staging checkout does not block retry of the two cache queues. The systemd
       worker renames an entry into the adjacent private `.claimed` directory on the same
       mount. From that point it checks and deletes through open directory descriptors.
       It reads Linux mount IDs with `statx` on the opened descriptors before deletion and at
       each child during deletion, including bind mounts on the same device. The worker stops
       if the kernel cannot report a mount ID. If verification fails before deletion, the worker
       tries to return the claim without replacing the original name. If the move fails, it
       reports the basename in the opened staging directory. An interrupted deletion leaves
       the claim for retry.
       Retry finds claims even if a file or symlink replaced the public queue. The worker
       keeps the final ownership marker beside the claim until the empty directory is gone.
       Before removing a file or directory, the worker moves it to a short random basename
       and verifies the identity there. It records a refusal if the wrong object moved, the
       original basename reappeared, or a directory received new contents. A refused claim
       stays in place for inspection. After interruption, the worker checks the inode at
       each temporary name belonging to the claim before removing it.
     - `agent-infra` registered from anywhere else is left alone: that is a failure of the step,
       and the four plugins still refresh.

   `dotfiles-sync`'s tools step and `installers/omp.sh` run the same step through
   `dotfiles-follow --team-catalog` (above).
   The Oh My Pi installer exits `3` before updating other marketplaces when the team step cannot
   confirm that no switch is pending.
   When a failed follower invocation leaves a switch reference beside the resolved registry, the
   installer also exits `3`. A failure restoring the separate team-download backup is an ordinary
   failure once the Agent Infra switch has settled, since recovery never replays that backup.
   The step does not own the other lock entries: an entry of another catalog, a plugin of the team
   catalog outside the four, and one of the four installed under another repository's catalog or
   under two IDs. When the step's `list` fails, it owns all four and reports why. For each entry it
   does not own, a unique `installed_plugins.json` record identifies its source. Lock entries with
   no record are silently skipped: these include vendored plugins such as compound-engineering and
   new marketplace plugins not yet bootstrapped. Multiple matching records are a reported
   ambiguity. Each registered non-Bun marketplace plugin below the lowest version its lock entry
   requires gets `shims/omp plugin marketplace update <source>` and
   `shims/omp plugin upgrade <name>@<source>`. A plugin of the team catalog outside the four gets
   the upgrade alone, since the step fetched its catalog, and nothing when that fetch failed.
   Each below-entry plugin is attempted even if another fails. Each omp command has a 60 s cap
   (120 s for a fetch of the team catalog), and the marketplace step has a 300 s budget. Follow
   saves the working lock before plugin commands and restores those bytes after the commands.
   It does not read the Git index to undo native client changes.
   omp installs a catalog plugin only at the version its catalog resolves now, so no machine can go
   back to an older entry. A plugin at or above its entry gets no upgrade or version failure. A
   plugin below its entry is upgraded after a fetch of its catalog, and is a version failure only
   if it is still below afterward; a failed omp command is a failure whatever the version.
   Dotted-number strings compare numerically; any other pair must be equal JSON values of the same
   type, and object key order does not matter. An installed plugin whose lock entry has an empty
   or missing version is a failure. Every omp command removes `OMP_PROFILE`, `PI_PROFILE`, and
   `PI_CODING_AGENT_DIR` from its environment. If
   `${XDG_CONFIG_HOME:-~/.config}/omp/profile` contains `legion`, follow does not run omp and
   reports the plugin step as failed. Finally, `devbox/sami-devbox-check --pins` checks knives and
   mise pins. A report when any step fails; the next run retries any marketplace plugin still below
   its entry, and ends a move that failed half way. The run judges `TOOLS NOT INSTALLED` and
   records a pass for HEAD and the running follower's SHA-256 (`tools_ok_head`, `tools_ok_code`)
   in the state file it uses (rule B, above). In
   `~/.dotfiles` the pass line is
   `tools: mise install, frozen Bun install, marketplace pins and sami-devbox-check --pins passed`,
   and in another `--repo` it is
   `tools: mise install, frozen Bun install and sami-devbox-check --pins passed; rules and
   marketplace plugins skipped: <repo> is not ~/.dotfiles`. The line names the tools step's parts
   whether or not each had work: it names the frozen Bun install when `omp/plugins/package.json` is
   missing and no Bun command ran, and the marketplace pins when there is no lock, so no omp
   command ran, or no plugin was below its entry.

Git mode never stashes, resets, rebases, or abandons. jj mode leaves `@` as the working copy;
dotfiles-sync rebases it and abandons commits whose changes main already has. dotfiles-follow
never describes, commits, or pushes. It keeps the marketplace lock's local edits and refuses
rather than replacing an invalid or missing lock. Other working edits are discarded only when
origin/main already holds their bytes. Outside the checkout, and only from
`~/.dotfiles` (rule A), step 6 writes `~/.config/knives/repos.toml` and its record only when the
copy is missing or not a plain file, or `knives/repos.toml`, the workspaces path or the render
script changed since the last render, and step 7 links rules into `~/.omp/agent/rules/`, upgrades
marketplace plugins in `~/.omp/plugins`, and moves the team catalog's four plugins there and
changes Oh My Pi's registrations of that catalog. A run that writes the copy logs it, and the
footer of any report that run writes says so.

## The kept files: SECRET_FILES that git tracks

Step 2 of the cutover (`devbox/sami-devbox-provision`, `SECRET_FILES`) copies files that no
repository holds. Most are gitignored (`omp/*.local.yml`, `.secrets/`, which is a separate
repository, `secrets.human.d/*.local.env`), so git does not see them. One is tracked:
`secrets.env`, the working copy, which differs from its commit on purpose. Without an exception
the follower would refuse on it for ever.

So a path that `SECRET_FILES` names inside the checkout **and** git tracks may be modified (in the
work tree or the index). It may not be deleted, renamed or in conflict. The list is read from
`devbox/sami-devbox-provision` on every run (bash evaluates the array), never copied, so a file
added there is kept here too. Today that is `secrets.env` alone. Its paths are relative to
`$HOME`, and one is inside the checkout when its directory, resolved, lies in the checkout's real
path: a `~/.dotfiles` that is a symlink to a directory outside `$HOME` keeps `secrets.env` too,
whether the run names it `~/.dotfiles` or by its real path.

`git merge --ff-only` keeps a modified file that the merge does not touch and refuses one that it
touches. The follower checks this first: when the commits to take change a kept file that is
modified here, it refuses with `MAIN CHANGES A KEPT FILE` and names the diff to merge by hand.

## Conditions and reports

| Condition | Headline | Clears when |
| --- | --- | --- |
| a change git sees other than a kept file, or an invalid, missing or conflicted marketplace lock | `UNCOMMITTED CHANGES` | the lock is valid and the other checkout paths are clean |
| `dotfiles-sync`, except a failed `jj git fetch`, refuses a colocated jj working-copy move | `DOTFILES SYNC REFUSED` | the sync moves `~/.dotfiles` and git `HEAD` equals `origin/main` |
| HEAD has commits origin/main lacks | `NOT A FAST-FORWARD` | origin/main contains HEAD |
| the commits to take change a modified kept file | `MAIN CHANGES A KEPT FILE` | they no longer do |
| `git merge --ff-only` failed | `FAST-FORWARD FAILED` | HEAD is origin/main |
| the rule link, a marketplace upgrade or version check, or the team catalog step's list, fetch, uninstall, install or remove (each in `~/.dotfiles` only), mise, Bun or the pin lines failed | `TOOLS NOT INSTALLED` | all pass at the current HEAD, in a run that records in that state file (rule B) |
| `scripts/knives-registry-render --if-changed` failed or ran past `--check-timeout`; the report holds its output and says whether the copy kept what it held | `KNIVES REGISTRY NOT WRITTEN` | a later `~/.dotfiles` run on main renders, or finds nothing to write |
| `git fetch`, or `jj git fetch` in a colocated checkout, failed on 3 runs in a row (`--fetch-grace`) | `CANNOT FETCH origin/main` | a fetch passes |

All of one run's new conditions go in one report. Its headline considers **all open conditions**:
if only tools or registry conditions remain open and HEAD is at origin/main, it says
`<host> is on main, but a post-update step failed`. Any open fetch, dirty-checkout, sync,
ancestry, kept-file, or merge condition keeps `DOTFILES NOT FOLLOWING MAIN on <host>`. A
condition that still holds is not reported again; a cleared one is reported once
(`DOTFILES FOLLOWING MAIN AGAIN`). A report goes to the run's own output, which the unit's journal
keeps, and nowhere else: the follower sends no Envoy message and no alert. The state file holds
the conditions still open. A run drops a `hooks` incident, a kind that an older version wrote and
that nothing judges now, and reports nothing about it.

The run exits 0 after a refusal: the refusal is a condition it reports, not a failed run.

The run holds an exclusive, non-blocking `flock` on `state.json.lock` (another checkout's:
`state-<key>.json.lock`) beside the state file for its whole length; a run that cannot take it
skips its period. A run of another checkout on its own file never holds `~/.dotfiles`' lock; one on
`~/.dotfiles`' file by `--state` holds it, and records nothing there (rule B). The
state is replaced whole at each commit (a temporary file in the same directory, fsynced,
`os.replace`d over the state file, then the directory fsynced), so a reader or a run killed
mid-write sees the complete old state or the complete new one. The lock is a separate file because
the state file's inode changes at every commit.

**Cutover to the separate lock.** A version before this one locks `state.json` itself, and this
one locks `state.json.lock`, so a run of each at the same time would not exclude each other.
Before the first run of this version, let any running old run finish, hand runs included, and
start no old one meanwhile. The timer never starts a run while its last one is still active, so
on sami-devbox, where an old run fast-forwards the checkout to this version itself, only a hand
run can overlap: start no hand run (old or new) from the time the commit lands until
`systemctl --user is-active dotfiles-follow.service` no longer says `activating` and no old hand
run is left (`pgrep -af dotfiles-follow`). After that every run takes the same lock.

## Tests

`python3 -m unittest scripts.tests.test_dotfiles_follow scripts.tests.test_dotfiles_follow_marketplace scripts.tests.test_omp_marketplace_installer scripts.tests.test_dotfiles_follow_jj scripts.tests.test_dotfiles_install_lock scripts.tests.test_dotfiles_tools`:
the follower cases build a throwaway origin and clone with the real provision and check scripts,
and stand-in `mise`, `knives` and `bun`. Refusal cases assert that HEAD, the index and each file
are unchanged. Marketplace cases use the fake omp of
`scripts/tests/fake_omp.py` (below) as `shims/omp`, set to rewrite the tracked lock on every call,
so a clean lock after a run shows that follow put it back. They cover upgrades, a plugin above its
entry (no omp command for it), one upgraded above its entry (a pass), one still below after its
upgrade (a failure), 0.3.10 above 0.3.9, versions that are not dotted numbers,
Bun/unchanged/unregistered skips, aggregated failures, decoding, ambiguous sources, report
classification, timeout cleanup and recovery from arbitrary dirty-lock contents before a
fast-forward or a same-HEAD retry, including an interrupted durable checkpoint. The
installer module runs `install_marketplace_plugin` and its version reads and comparison, taken
from `installers/omp.sh`, under `set -euo pipefail` with a stub `omp` on `PATH`: the same version
cases, and a failed catalog refresh, install or upgrade still reports omp's exit status and leaves
the lock as committed. Both modules check the shared version table,
`scripts/tests/marketplace_version_cases.py`, for dotted-number strings and other equal JSON values
of the same type, including reordered objects. Its per-tool empty rows record follow's comparison
result and the installer's existing empty-argument result after it reads null, missing, or empty
strings. Number spelling, such as 1.10 against 1.1, can differ between jq and Python and is out of
scope, so no shared row requires agreement on it. Its raw rows are written into the two files as
JSON text, so the installer reads them as stored.
The marketplace, team catalog and jj cases share one fake omp, `scripts/tests/fake_omp.py`. It
models the Oh My Pi that `mise.toml` pins (18.18.6): `plugin marketplace list` prints that
release's text; `plugin marketplace update` refuses an update across a change of the catalog's
name; `plugin marketplace add` registers the catalog under its current name beside any other;
`plugin install` refuses a plugin installed under another ID, and installs nothing while the lock
holds the plugin's name; and a command it does not model exits 99. A JSON state file holds its
registrations, the catalog's current name and the failures a case asks for; its call log holds
each call's arguments and whether the profile variables were set. The fixtures in
`scripts/tests/omp-marketplace-list/` are that release's own output of
`omp plugin marketplace list`, captured from it: no registration, one, two, and two in colour.
`MarketplaceList` reads each with `marketplace_registrations`, checks that text of any other shape
raises, and checks that the fake prints the bytes of the three fixtures without colour.
`TeamCatalogStep` runs the team catalog step on a machine of its own for each case, through the
sync's call (`--team-catalog`), the installer's (`--installer`) or follow's run. Most cases check
the exact omp calls, the installed records and registrations after the run, the failures and exit
status, and that the lock holds HEAD's bytes. A change of name moves the four, also when the
lock's refusal of an install exits 1 and when the registration is spelled as a URL; with no change
of name, a second run after a move included, the step fetches once and changes nothing; a failed
fetch uninstalls nothing and removes no registration; the updates go in list order until one
succeeds; a failed install keeps the old registration, and the next run ends the move through the
new one; with no registration and none of the four the sync's call fetches nothing, and the
installer installs all four; a plugin under an unregistered name, or whose old registration is
gone, is moved, and one of another repository's catalog is not; a failed uninstall, an install
that exits 0 and installs nothing, and a moved plugin below the lock are failures; the installer
and follow upgrade a plugin below the lock, and the sync's call does not; the sync's call with no
move keeps an uncommitted edit of the lock byte for byte, and follow's run puts back a lock a
killed run left; SIGTERM kills the running command and puts the lock back; a spent budget starts
no more commands; a `legion` profile stops the sync's call only; the sync's call clears the
profile variables and the installer's call keeps them; a `list` output of no known shape is a
failure; and without a lock the mode runs no omp command.
`TeamCatalogFollow` runs the step through follow's run on the marketplace fixture: a failed fetch
opens `TOOLS NOT INSTALLED`, and the next run moves the four and clears it; with no change of name
the catalog is fetched once; a plugin of the team catalog outside the four gets no second update;
a failed install opens `TOOLS NOT INSTALLED`; and a plugin of another repository's catalog keeps
its update and upgrade.
`TeamCatalogCall`, in the installer module, runs `install_team_catalog`, taken from
`installers/omp.sh`, under `set -euo pipefail` with a copy of the real `scripts/dotfiles-follow`
and the fake on `PATH`: a change of name moves the four, a failed install is reported and the
installer goes on, a home with none of the four gets all four, and with no change of name the
catalog is fetched once.
`TeamCatalogTools`, in `test_dotfiles_tools`, runs `dotfiles-sync`'s tools step with the real
`scripts/dotfiles-follow` and the fake as `shims/omp`: the move runs after Bun; a failed install
fails the sync and keeps the move; another checkout, and a checkout without
`scripts/dotfiles-follow`, fetch nothing; a failed Bun runs no omp command; and without
`omp/plugins/package.json` the step runs after mise.
The jj cases use a real colocated jj checkout whose `@` holds two local files, and check that the
files keep their bytes and nothing is pushed.
The registry cases (`KnivesRegistry`, and `JjKnivesRegistry` in the jj module) run the real
`scripts/knives-registry-render` and work out the copy it must leave without running it
(`RegistryCopy`, which `test_dotfiles_tools` and `test_knives_installer` use too). A pull that
changes `knives/repos.toml` writes the copy in the run that fast-forwards, and the next run writes
nothing. A hand-edited copy stays when another file changes, and when the registry changes the
render refuses to replace it (exit 3, the edit shown as `+` lines in the run's message);
`test_knives_registry_render` runs the script itself on that refusal, its control (an unedited
copy is replaced), an older three-line record and the way out. A copy rendered while the big disk's
directory was absent is rendered again once it is there, and the next run writes nothing; that
case points `KNIVES_REGISTRY_NVME_ROOT`, which replaces `/mnt/nvme` in the render, at a scratch
tree. A pull that changes only the render script (one comment line) renders again, writing the
record and not the copy, whose bytes are the same, and the next run writes nothing.
The first run of this version at HEAD renders once. A read-only `~/.config/knives` opens
`KNIVES REGISTRY NOT WRITTEN` and stops neither the fast-forward nor the tools step, and the next
render clears it. A refused jj sync leaves that condition open.
The harness makes its shared state file `DEFAULT_STATE`, so a case that runs another clone on it
runs it on `~/.dotfiles`' file, where it records nothing (rule B).
`test_a_checkout_that_is_not_home_dotfiles_writes_no_copy` follows another clone, by `--repo` and
by `DOTFILES_DIR`, and leaves the copy as it was, and its control
`test_home_dotfiles_writes_a_stale_copy_by_any_spelling_of_its_path` writes it from `~/.dotfiles`.
`test_another_checkout_leaves_an_open_registry_condition_open` opens `KNIVES REGISTRY NOT WRITTEN`
from `~/.dotfiles`, and a run of another clone on that state file leaves it open, clearing nothing;
its control, the next `~/.dotfiles` run, clears it.
`RuleLinks` commits a linker stand-in that records each checkout it runs for.
`test_only_home_dotfiles_links_the_omp_rules`: a run of another clone does not call it, logs
`rules: <repo> is not ~/.dotfiles; omp rules not linked` and passes mise and Bun; a run of
`~/.dotfiles` calls it. `test_another_checkout_leaves_an_open_tools_condition_open`: a failed link
in `~/.dotfiles` opens `TOOLS NOT INSTALLED`, a run of another clone on that state file whose mise
and Bun pass leaves it open, and the next `~/.dotfiles` run, whose link passes, runs the linker once
and clears it; one row's clone is at `~/.dotfiles`' HEAD and the other's at a HEAD of its own. In
another clone the pass line names the skipped rules and marketplace plugins.
`test_only_home_dotfiles_upgrades_marketplace_plugins` (`MarketplacePlugins`): another clone and
`~/.dotfiles` each hold lock entries above the installed records. The run of the other clone makes
no `shims/omp` call and logs
`plugins: <repo> is not ~/.dotfiles; marketplace plugins not upgraded`; its control, the run of
`~/.dotfiles`, fetches each catalog once and upgrades each plugin below its entry.
`test_a_home_dotfiles_symlinked_out_of_home_keeps_secrets_env_moves_and_renders` keeps
`secrets.env`, fast-forwards and renders with `~/.dotfiles` a symlink out of `$HOME`, named either
way, and the plain `~/.dotfiles` as before.
`DefaultStateFile` runs `main()` with no `--state` and `DEFAULT_STATE` at a scratch path.
`test_another_checkout_leaves_the_home_dotfiles_state_file_byte_identical`: `~/.dotfiles` opens
`UNCOMMITTED CHANGES` in the default file, and a run of another clone, by `--repo` and by
`DOTFILES_DIR`, leaves that file's bytes as they were and records its own head in a file of its own
beside it. Its control, `test_home_dotfiles_writes_the_default_state_file_and_no_other`:
`~/.dotfiles`, by default, by `--repo ~/.dotfiles` and as `$HOME/../<home's name>/.dotfiles` (a
spelling pathlib keeps), writes the default file and no other.
`test_each_other_checkout_keeps_one_state_file_of_its_own`: one clone, run twice and then by
another spelling of its path, uses one file, and a second clone at the same HEAD uses another.
`test_a_checkout_path_that_is_not_utf8_keeps_a_state_file_of_its_own`: for a clone at a path that
is not UTF-8, and a UTF-8 control, the file's key is the one the shell command above prints, and
`main()`, in a child whose stdout refuses what is not UTF-8, ends 0 and records the clone's head in
that file.
`OneRule.test_the_one_rule` is the rule as one table. Its rows are `~/.dotfiles` and another clone
at `~/.dotfiles`' HEAD, each on its own state file and on `DEFAULT_STATE` by `--state` (spelled
through `..`); each row runs `main()`: a failing tools step on a fresh state file, a dirty
checkout, a failing tools step, a passing one, two more runs, then `~/.dotfiles`' pass at that
HEAD on its file and two more runs. Its cells: (A) whether a run wrote the registry copy, linked
the rules or called `shims/omp`; (B) which of `UNCOMMITTED CHANGES` and `TOOLS NOT INSTALLED` its
reports opened and cleared and which it logged as not recorded, whether `tools_ok_head` and
`last_run` were recorded, whether the state file kept its bytes through every run of the row's
checkout, which of `~/.dotfiles`' conditions, opened on its file between those runs, its own next
pass cleared, and how many of two runs ran the tools step after the checkout's own pass and then
after `~/.dotfiles`' pass. Another clone on its own file opens and clears both conditions, records
its pass and skips its tools step after it (review 20's first case). Another clone on
`DEFAULT_STATE` leaves that file byte-identical, opens and clears nothing, logs both problems as
not recorded, runs its tools step on both runs before `~/.dotfiles`' pass and on neither after it.
`OneRule.test_another_checkout_on_a_shared_state_file_leaves_the_registry_condition_open`:
`~/.dotfiles` opens `KNIVES REGISTRY NOT WRITTEN` on a `--state` file that is not `DEFAULT_STATE`,
a run of another clone on that file, which records its run there (rule B), leaves it open
(review 21), and its control, a `~/.dotfiles` run that renders, clears it.
`test_a_hooks_incident_an_older_version_wrote_is_dropped`: one run of `main()` on a state file
that holds a `hooks` incident leaves no incident and `last_outcome` `ok`.
`SendsNothing` runs the follower as each unit runs it (`main()` in a child): the dev box's unit with
a `BOX_HEALTH_OWNER`, and oryx's unit as its user manager still runs it, with `--no-hook-sweep`.
With `ENVOY_URL` at a local listener and an `ENVOY_TOKEN` set, each opens a condition, and the
listener must receive no request and the report must be in the run's output.
The install-lock cases run follow's `install_tools`, `dotfiles-sync --tools`, `agent-session`, the
two mise installers and `shims/knives` with one stand-in `mise` that fails when two installs run at
once. They check that the installs never overlap, that a knives call under an install does not
wait on its lock, and that each of follow's tools commands (mise, Bun, the marketplace step's omp
calls, the pin check) gets the `.bashrc`'s `MISE_CACHE_DIR`.
