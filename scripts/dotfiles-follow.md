# dotfiles-follow

Keeps a machine's `~/.dotfiles` on origin's main, and its private overlay at
`~/.dotfiles/.secrets` on the overlay's upstream, writes the machine's knives registry copy again
when `knives/repos.toml`, the workspaces path or the render script changed, then installs mise and
omp pins and runs the overlay's own installer. A git checkout moves by fast-forward; a colocated jj
checkout moves through `scripts/dotfiles-sync`. When it cannot follow, write the copy or install
tools, it writes a report to its own log, once per condition. It sends no alert and no message.

Armed by `oryx/install.sh` on oryx as the `dotfiles-follow` user timer
(`devbox/dotfiles-follow.{service,timer}`). The timer has `OnUnitActiveSec=10min`: it starts a run
10 minutes after the previous one started, or at once when that run took longer (on 2026-11-06
from 10:35Z to 12:02Z each run took 14 min 32 s and the next began the second it ended).

The dev box no longer arms it: no answer of Sami's approves a timer there. On the dev box
`~/.dotfiles` moves onto main when `scripts/dotfiles-publish` runs from it, or by
`scripts/dotfiles-sync local`; other machines are moved by `scripts/dotfiles-sync`. Both fast-forward
the overlay first, as this tool does.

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

## Why

The follower installs the committed mise pins. It preserves edits to the marketplace lock,
including an edit it cannot parse, instead of guessing that a person did not make it.

## A checkout other than `~/.dotfiles`

Git mode follows any `--repo`, and `DOTFILES_DIR` names the default one. One rule says what a run
of a checkout other than `~/.dotfiles` does:

- **(A) Guarded writes run only for `~/.dotfiles`; additive writes run for any checkout.** A
  guarded write from another checkout would point the machine at that checkout. The guarded
  writes are the knives registry copy (step 6), and the user manager's reload, the omp rule links,
  the marketplace plugins, Claude Code's plugins and the overlay's installer (step 7). Another
  checkout logs each one it skips and goes on. The additive writes are the fast-forward of the
  checkout's own overlay, `<checkout>/.secrets` (step 0); `mise install` of the checkout's own pins
  into the shared `MISE_DATA_DIR`, under the install lock (step 7); and Bun's cache (step 7).
- **(B) Judgments and records go to the state file the run uses.** On a file other than
  `~/.dotfiles`' (its own, by default) another checkout opens and clears its own conditions,
  `TOOLS NOT INSTALLED` included, as `~/.dotfiles` does on its file. It records its own tools pass
  (`tools_ok_head`), and skips its tools step after one at the same HEAD. It never renders, so it
  never judges `KNIVES REGISTRY NOT WRITTEN`. A run of another checkout on `~/.dotfiles`' file,
  named by `--state` (by any spelling of its path), records nothing: it takes that file's lock,
  so it never runs beside the timer's run, and reads the file, but commits nothing to it.
  `~/.dotfiles`' conditions, `tools_ok_head`, `tools_ok_overlay`, `head`, `target`, `last_outcome`,
  `last_run` and `fetch_failures` stay byte for byte as they were, commits made
  mid-run included. That run opens and clears no condition, so it writes no report: each problem
  it found is a line of its output that starts `not recorded: <repo> is not ~/.dotfiles, and <file>
  is ~/.dotfiles's state file, which only a ~/.dotfiles run writes. This run found <headline>: `.
  Since it records nothing, it runs its tools step every run until `~/.dotfiles` passes at that
  HEAD; after that it skips the step.

## Colocated jj checkouts

When `~/.dotfiles` has `.jj` and `jj --version` works, follow runs step 0 (the overlay) first and
then `~/.dotfiles/scripts/dotfiles-sync --here ""` while it holds follow's state lock, with
`DOTFILES_SYNC_SKIP_OVERLAY=1` so the sync leaves the overlay, which step 0 judged, alone. Step 0
never holds the sync: whatever the overlay's state, follow calls it as it would with no overlay.
This is the only checkout that follow moves this way. The sync keeps the
working-copy change in `@`, rebases it onto `main@origin`, and abandons commits whose changes main
already has. Follow never describes, commits, or pushes.

For this mode, following means git `HEAD` equals `origin/main`. The git dirty-file and kept-file
checks do not apply. A failed `jj git fetch` makes dotfiles-sync exit 75, which follow counts
toward `--fetch-grace`; every other non-zero sync exit is an immediate sync condition. Follow
sets the sync lock wait one second below its sync timeout, so a held lock reports its own refusal.
Follow refuses to move a checkout with a missing, malformed or conflicted marketplace lock.

## What one run does

0. **The private overlay**, `<checkout>/.secrets`, first, when it is a git checkout of its own:
   `git fetch` of its upstream, then `git merge --ff-only` when it is behind and git sees no change
   in it (an ignored file is no change), so a change of main that needs the newer overlay finds it.
   It never stashes, resets, rebases or commits there. The overlay's state never holds or fails
   the checkout's own steps below, which run as they would with no overlay. An overlay that is
   present but cannot be brought to its upstream's tip stays where it is: its fetch failed, it has
   no upstream branch, it is behind and holds a change, its fast-forward failed, or it has commits
   its upstream lacks and lacks some of its upstream's. A failed fetch opens the condition only
   after `--fetch-grace` runs in a row, as for the checkout's own fetch. An overlay with commits
   its upstream lacks and none it lacks is reported. No overlay (no `.secrets`, or a `.secrets`
   that is not a git checkout of its own): `~/.dotfiles` reports it, and another checkout only
   logs it. An overlay at (or past) its upstream's tip with no `dotfiles/env.sh` predates the move
   of the private values into it, so a program that reads them through `scripts/overlay-env.sh`
   finds none: `~/.dotfiles` reports it, naming the branch to check out or the file to restore;
   another checkout only logs it. Each of these is `PRIVATE OVERLAY NOT FOLLOWED`, and its report
   names the command to run.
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
7. After a fast-forward of the checkout or of its overlay (the overlay's rules, links and installer
   change with it), and until tools pass at HEAD (in `~/.dotfiles`: at HEAD with the overlay at its
   own HEAD, or absent, so an overlay a person moved by hand with
   `git -C ~/.dotfiles/.secrets pull --ff-only`, or one that appeared, runs the step again), the
   tools step. Its parts, in order:
   - `scripts/overlay-relink`, only for `~/.dotfiles`, when the checkout has it, first, so the
     reload below reads what it moved. A link in the systemd user directory, or in one of its
     `*.wants/` directories, to a file of the checkout (by either spelling of the checkout) that is
     gone moves to the overlay's file at the same relative path; when the overlay has none, the
     link stays, since enable links point at it, and one line names it and its dead target. A link
     that `install.sh` made to the checkout's `gws/accounts.json` or `mailbox.toml` moves to the
     overlay's copy, which holds every account; without that copy the link stays and one line says
     what is missing. A file or a link to anywhere else stays. Its failure fails the step, and
     `dotfiles-sync`'s tools step runs it too, before `installers/expected-timers.sh`.
   - `systemctl --user daemon-reload`, only for `~/.dotfiles`, so a unit the user manager loaded
     before the move, which may name a file the move deleted, is read again. A machine with no
     user manager to reach (`systemctl` missing, or "Failed to connect to ... bus") logs
     `units: no user manager to reload here: ...` and goes on; any other failure fails the step.
     Another `--repo` logs `units: <repo> is not ~/.dotfiles; user manager not reloaded`.
   - `scripts/omp-link-rules`, only for `~/.dotfiles`, as `dotfiles-sync`'s tools step runs it: it
     links `omp/rules/*.md` and the overlay's `.secrets/dotfiles/omp/rules/*.md` into
     `~/.omp/agent/rules/` (a rule of the checkout wins over an overlay rule of the same name), and
     removes a link of its own whose rule is gone. A link made from another checkout would point
     every session's rules at it, so another `--repo` logs
     `rules: <repo> is not ~/.dotfiles; omp rules not linked` and goes on. A link to the
     checkout's old `omp/rules/memory-graph.md` (installers/ctx-memory.sh made it while the memory
     graph answered) moves to the overlay's copy; when the overlay has none yet, the link goes and
     `${XDG_STATE_HOME:-~/.local/state}/dotfiles/memory-graph-wanted` records that, so the first
     run whose overlay has the copy links it and removes the record.
   - `mise install`, then `bun install --frozen-lockfile` in `omp/plugins`, for any checkout.
   - Only for `~/.dotfiles`, the marketplace step below, then `scripts/claude-plugins-update`,
     when the checkout has it. `installers/omp.sh` links `~/.omp/plugins` to
     `~/.dotfiles/omp/plugins`, so an omp command from another checkout would write this machine's
     plugins. Another `--repo` logs
     `plugins: <repo> is not ~/.dotfiles; marketplace plugins not upgraded` and
     `claude: <repo> is not ~/.dotfiles; Claude Code plugins not updated`, and goes on.
   - The pin check (`check_pins`), for any checkout: the last line `knives --version` prints is
     `knives <pin>`, where `<pin>` is the `"github:sjawhar/knives"` pin of the checkout's
     `mise.toml`, and `mise ls --missing` prints nothing. Its lines are
     `ok   knives: knives <pin> (the mise.toml pin)` or `FAIL knives: want 'knives <pin>', got: ...`,
     and `ok   mise: every pin in mise.toml is installed` or `FAIL mise ls --missing: ...`.
   - Last, only for `~/.dotfiles`: the overlay's own installer, `bash .secrets/dotfiles/install.sh`
     (with `DOTFILES_DIR` the checkout), when the overlay has one. The overlay installs what this
     public repository does not name. Its failure fails the step as any other part does. Without
     one the run logs `overlay: ~/.dotfiles has no .secrets/dotfiles/install.sh; nothing to run`.

   `mise install` holds `$MISE_DATA_DIR/.dotfiles-install.lock` (waiting for it at most
   `--mise-timeout`), the lock `oryx/install.sh`'s `op` step, `dotfiles-sync`'s tools step,
   `agent-session`, `shims/knives`, `installers/mise.sh` and `installers/librarian-harness-host.sh`
   hold too, so installs on one `MISE_DATA_DIR` never run side by side and a launch waits for a
   running install. That `mise install` alone gets `DOTFILES_INSTALL_LOCK_HELD=1`, so a knives
   call under it that lacks its pin exits 127 at once instead of waiting on the lock. mise, Bun,
   the omp commands, Claude Code's updater, the pin check and the overlay's installer get the
   `MISE_CACHE_DIR` that the checkout's `.bashrc` gives a shell (read under `--check-timeout`), so
   this mise and a session's take the same per-version lock in mise's cache.

   The marketplace step: if `${XDG_CONFIG_HOME:-~/.config}/omp/profile` contains `legion`, follow
   runs no omp command and logs one line; the step's other parts, Claude Code's updater and the
   overlay's installer included, run as for any other profile. Otherwise, for each lock entry, a
   unique `installed_plugins.json` record identifies its source. Lock entries with no record are
   silently skipped: these include vendored plugins such as compound-engineering and new marketplace
   plugins not yet bootstrapped (`install.sh` bootstraps them). Multiple matching records are a
   reported ambiguity. Each registered non-Bun marketplace plugin below the lowest version its
   lock entry requires gets `shims/omp plugin marketplace update <source>` and
   `shims/omp plugin upgrade <name>@<source>`. Each below-entry plugin is attempted even if another
   fails. Each omp command has a 60 s cap, and the marketplace step has a 300 s budget. Follow
   saves the working lock before plugin commands and restores those bytes after the commands. It
   does not read the Git index to undo native client changes.
   omp installs a catalog plugin only at the version its catalog resolves now, so no machine can go
   back to an older entry. A plugin at or above its entry gets no upgrade or version failure. A
   plugin below its entry is upgraded after a fetch of its catalog, and is a version failure only
   if it is still below afterward; a failed omp command is a failure whatever the version.
   Dotted-number strings compare numerically; any other pair must be equal JSON values of the same
   type, and object key order does not matter. An installed plugin whose lock entry has an empty
   or missing version is a failure. Every omp command removes `OMP_PROFILE`, `PI_PROFILE`, and
   `PI_CODING_AGENT_DIR` from its environment.

   A report when any part fails; the next run retries any marketplace plugin still below its
   entry. The run judges `TOOLS NOT INSTALLED` and records a pass at HEAD (`tools_ok_head`), in
   `~/.dotfiles` with the overlay's HEAD or `absent` (`tools_ok_overlay`; a state file without it
   runs the step once), in the state file it uses (rule B, above). In `~/.dotfiles` the pass line is
   `tools: daemon-reload, mise install, frozen Bun install, marketplace pins, Claude Code plugins,
   the pin check and the overlay's installer passed`, and in another `--repo` it is
   `tools: mise install, frozen Bun install and the pin check passed; daemon-reload, rules,
   marketplace plugins, Claude Code plugins and the overlay's installer skipped: <repo> is not
   ~/.dotfiles`. The pin lines follow it, indented. The line names the tools step's parts whether
   or not each had work: it names the frozen Bun install when `omp/plugins/package.json` is
   missing and no Bun command ran, and the marketplace pins when there is no lock, so no omp
   command ran, or no plugin was below its entry.

Git mode never stashes, resets, rebases, or abandons, in the checkout or its overlay. jj mode
leaves `@` as the working copy; dotfiles-sync rebases it and abandons commits whose changes main
already has. dotfiles-follow never describes, commits, or pushes. It keeps the marketplace lock's
local edits and refuses rather than replacing an invalid or missing lock. Other working edits are
discarded only when origin/main already holds their bytes. Outside the checkout, step 0
fast-forwards the overlay, and only from `~/.dotfiles` (rule A), step 6 writes
`~/.config/knives/repos.toml` and its record only when the copy is missing or not a plain file, or
`knives/repos.toml`, the workspaces path or the render script changed since the last render, and
step 7 reloads the user manager, links rules into `~/.omp/agent/rules/`, upgrades marketplace
plugins in `~/.omp/plugins`, updates Claude Code's plugins and runs the overlay's installer. A run
that writes the copy or fast-forwards the overlay logs it, and the footer of any report that run
writes says so.

## The kept files: KEPT_FILES that git tracks

A machine's set-up copies files that no repository holds. Most are gitignored (`omp/*.local.yml`,
`.secrets/`, which is the overlay's own checkout, `secrets.human.d/*.local.env`), so git does not
see them. One is tracked: `secrets.env`, the working copy, which differs from its commit on
purpose. Without an exception the follower would refuse on it for ever.

So in `~/.dotfiles` (by any spelling of its path, a symlink out of `$HOME` included), a path that
`KEPT_FILES` in `scripts/dotfiles-follow` names **and** git tracks may be modified (in the work tree
or the index). It may not be deleted, renamed or in conflict. Today `KEPT_FILES` is `secrets.env`
alone. Another checkout keeps none: it is no machine's set-up copy.

`git merge --ff-only` keeps a modified file that the merge does not touch and refuses one that it
touches. The follower checks this first: when the commits to take change a kept file that is
modified here, it refuses with `MAIN CHANGES A KEPT FILE` and names the diff to merge by hand.

## Conditions and reports

| Condition | Headline | Clears when |
| --- | --- | --- |
| the overlay could not be brought to its upstream's tip, is missing from `~/.dotfiles`, or has no `dotfiles/env.sh` (step 0) | `PRIVATE OVERLAY NOT FOLLOWED` | the overlay holds all of its upstream's tip and has `dotfiles/env.sh` |
| a change git sees other than a kept file, or an invalid, missing or conflicted marketplace lock | `UNCOMMITTED CHANGES` | the lock is valid and the other checkout paths are clean |
| `dotfiles-sync`, except a failed `jj git fetch`, refuses a colocated jj working-copy move | `DOTFILES SYNC REFUSED` | the sync moves `~/.dotfiles` and git `HEAD` equals `origin/main` |
| HEAD has commits origin/main lacks | `NOT A FAST-FORWARD` | origin/main contains HEAD |
| the commits to take change a modified kept file | `MAIN CHANGES A KEPT FILE` | they no longer do |
| `git merge --ff-only` failed | `FAST-FORWARD FAILED` | HEAD is origin/main |
| the user manager's reload, the rule link, a marketplace upgrade or version check, Claude Code's updater or the overlay's installer (each in `~/.dotfiles` only), mise, Bun or the pin check failed | `TOOLS NOT INSTALLED` | all pass at the current HEAD, in a run that records in that state file (rule B) |
| `scripts/knives-registry-render --if-changed` failed or ran past `--check-timeout`; the report holds its output and says whether the copy kept what it held | `KNIVES REGISTRY NOT WRITTEN` | a later `~/.dotfiles` run on main renders, or finds nothing to write |
| `git fetch`, or `jj git fetch` in a colocated checkout, failed on 3 runs in a row (`--fetch-grace`) | `CANNOT FETCH origin/main` | a fetch passes |

All of one run's new conditions go in one report. Its headline considers **all open conditions**:
if only tools or registry conditions remain open and HEAD is at origin/main, it says
`<host> is on main, but a post-update step failed`; with the overlay's condition open too, it says
`<host> is on main, but its private overlay is not followed`. Any open fetch, dirty-checkout,
sync, ancestry, kept-file, or merge condition keeps `DOTFILES NOT FOLLOWING MAIN on <host>`. A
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
on a machine where an old run fast-forwards the checkout to this version itself, only a hand
run can overlap: start no hand run (old or new) from the time the commit lands until
`systemctl --user is-active dotfiles-follow.service` no longer says `activating` and no old hand
run is left (`pgrep -af dotfiles-follow`). After that every run takes the same lock.

## Tests

`python3 -m unittest scripts.tests.test_dotfiles_follow scripts.tests.test_dotfiles_follow_marketplace scripts.tests.test_omp_marketplace_installer scripts.tests.test_dotfiles_follow_jj scripts.tests.test_dotfiles_install_lock scripts.tests.test_dotfiles_tools`:
the follower cases build a throwaway origin and clone, with a private overlay at `.secrets` that is
a clone of a bare repository of its own, and stand-in `mise`, `knives`, `bun` and `systemctl`.
Refusal cases assert that HEAD, the index and each file are unchanged. `OverlayFollow` checks
step 0: a behind overlay fast-forwards before the checkout does; a dirty overlay behind its
upstream, a failed fetch, a diverged overlay and an overlay ahead of its upstream are reported and
hold nothing; a `~/.dotfiles` with no overlay reports it and moves, while another checkout with
none only logs it; an overlay at its tip with no `dotfiles/env.sh` is reported, holds nothing and
clears once the file arrives; and a fast-forward of the overlay alone runs the tools step.
`OverlayHoldsNothing` runs `main()` beside an overlay with no upstream, and beside none: an
unrelated change of main moves the checkout and a change to `secrets.env` leaves it, each as on
main 5da7740d, which had no overlay step, and the overlay's condition is said once. `ToolsHooks`
checks the tools step's order, the user manager's reload and its no-manager case,
`scripts/overlay-relink` before the reload, Claude Code's updater and the overlay's installer, and
that another checkout runs none of them; an overlay
moved by hand or one that appears runs the step again, a state file without `tools_ok_overlay` runs
it once, and a condition still open for a new reason logs that reason once. `PinCheck` checks both pin lines
and their failures. Marketplace cases use the fake omp of `scripts/tests/fake_omp.py` (below) as
`shims/omp`, set to rewrite the tracked lock on every call, so a clean lock after a run shows that
follow put it back. They cover upgrades, a plugin above its entry (no omp command for it), one
upgraded above its entry (a pass), one still below after its upgrade (a failure), 0.3.10 above
0.3.9, versions that are not dotted numbers, Bun/unchanged/unregistered skips, aggregated
failures, decoding, ambiguous sources, report classification, timeout cleanup and recovery from
arbitrary dirty-lock contents before a fast-forward or a same-HEAD retry, including an interrupted
durable checkpoint. The installer module runs `install_marketplace_plugin` and its version reads
and comparison, taken from `installers/omp.sh`, under `set -euo pipefail` with a stub `omp` on
`PATH`: the same version cases, and a failed catalog refresh, install or upgrade still reports
omp's exit status and leaves the lock as committed. Both modules check the shared version table,
`scripts/tests/marketplace_version_cases.py`, for dotted-number strings and other equal JSON values
of the same type, including reordered objects. Its per-tool empty rows record follow's comparison
result and the installer's existing empty-argument result after it reads null, missing, or empty
strings. Number spelling, such as 1.10 against 1.1, can differ between jq and Python and is out of
scope, so no shared row requires agreement on it. Its raw rows are written into the two files as
JSON text, so the installer reads them as stored.
The marketplace and jj cases share one fake omp, `scripts/tests/fake_omp.py`. It models the
`plugin` commands of the Oh My Pi that `mise.toml` pins: `plugin marketplace update` fetches a
registered catalog, `plugin upgrade` raises a plugin to the catalog's version, and a command it
does not model exits 99. A JSON state file holds its registrations and the failures a case asks
for; its call log holds each call's arguments and whether the profile variables were set.
`OverlayInstallerTools`, in `test_dotfiles_tools`, runs `dotfiles-sync`'s tools step: the overlay's
installer runs last, after Claude Code's updater, and its exit status is the step's; another
checkout, and a `~/.dotfiles` with no overlay installer, run none and say so.
`test_overlay_relink` runs `scripts/overlay-relink` in a scratch `$HOME`: a dangling unit link into
the checkout moves to the overlay's copy, and its enable link reads it again; one the overlay lacks
stays with one line; a live unit link and one outside the checkout stay; an old gws or mailbox link,
by either spelling of the checkout, moves to the overlay's copy; without the copy it stays with one
line; a file, a link elsewhere or no link is left alone; a relative link, unit or gws/mailbox, counts
as the path it names from its directory.
`test_omp_link_rules` runs `scripts/omp-link-rules` in a scratch `$HOME`: public and overlay rules,
a rule of the checkout winning over the overlay's, the memory-graph rule's move to the overlay
(either spelling of the old link, and the overlay without the rule), the record that brings the
link back once a stale overlay is pulled, and the removal of its own dangling links only.
The jj cases use a real colocated jj checkout whose `@` holds two local files, and check that the
files keep their bytes and nothing is pushed; a dirty overlay behind its upstream is reported and
the sync still moves the checkout.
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
another clone the pass line names the skipped parts.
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
`SendsNothing` runs the follower as each unit runs it (`main()` in a child): the unit with a
`BOX_HEALTH_OWNER`, and oryx's unit as its user manager still runs it, with `--no-hook-sweep`.
With `ENVOY_URL` at a local listener and an `ENVOY_TOKEN` set, each opens a condition, and the
listener must receive no request and the report must be in the run's output.
The install-lock cases run follow's `install_tools`, `dotfiles-sync --tools`, `agent-session`, the
two mise installers and `shims/knives` with one stand-in `mise` that fails when two installs run at
once. They check that the installs never overlap, that a knives call under an install does not
wait on its lock, and that each of follow's tools commands (mise, Bun, the marketplace step's omp
calls, the pin check's `mise ls --missing`) gets the `.bashrc`'s `MISE_CACHE_DIR`.
