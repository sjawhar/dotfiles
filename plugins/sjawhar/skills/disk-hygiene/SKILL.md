---
name: disk-hygiene
description: Use when a shared dev box is low on disk or RAM, `df` exceeds what known work explains, IO pressure or D-state processes hang shells, a git worktree entry goes missing, the jj op store grows, or sessions leave workspaces, worktrees, docker images, build cache or temp dirs behind, your own included.
---

# Disk hygiene

Set `SKILL=~/.dotfiles/plugins/sjawhar/skills/disk-hygiene` (the skill URL does not resolve in bash). You decide what is live and who owns it.

## When a shell hangs

- Every command timing out, even `echo`, usually means a stalled filesystem: omp's search tools and its shell share one small thread pool, and searches on a stalled mount block it for every session in that omp process.
- Scope every search to a named path. Never run a bare recursive walk, and never search over `/mnt/durable`. Switching to `grep` or `read` blocks more threads.
- Probe: `timeout 2 true` hangs when the shell cannot fork (not the filesystem); `timeout 2 ls -d <cwd>` hangs when that filesystem is stalled. Wait and probe again; the stall recovers by itself.

## Safety rules (your own paths too)

- Never delete a directory a live session stands in, or content that exists only on disk (untracked, gitignored and modified tracked files all count).
- Learn liveness from check-in replies and process working directories (`/proc/<pid>/cwd`). Age or mtime never proves a path dead; an age threshold may only keep a path longer.
- Cold is not finished, and not on a remote is not unsaved: such a worktree can be withdrawn work (a review checkout of a squash-merged pull request) or the only copy. Only its owner or the repository's own record settles it.
- A dangling `.git` does not prove abandonment: any session's `git worktree prune` drops live registrations. `[ -e .git ]` tests the file, not a registration.
- `rm -rf` leaves read-only trees partly deleted, and the rest looks like someone else's files. Run `chmod -R u+w <tree>` first, then check that the path is gone. Use sudo only on the owner's say-so.
- Run this skill by hand, never on a timer (it needs the check-in), and stop when done.
- A `.no-offbox` file in a directory means nothing in or below it may leave this machine (`no-offbox --help` lists the other refusals). Only the data's owner writes or removes the marker. A move on this machine keeps it: a marker inside the moved tree moves with it; copy a marker N levels above the tree to the directory N levels above the new path. Before you copy anything off the machine, run `~/.dotfiles/scripts/no-offbox <path>`, and copy nothing it refuses.
- Read `references/box-mounts.md` before you move data onto a mount, count on data on a mount to survive a machine stop, choose where temp output goes in an agent box, or delete inside a box's own tree.

## Procedure

1. Baseline: `df <path>` and `/proc/pressure/io` while the disk still fills. Pick a ledger path under `~/.local/state/`. Read `references/finding-space.md` before you size, rank or watch disk use.
2. Check in: read `references/check-in.md` and send its message to each titled session `envoy_sessions` lists on this machine (not subagents). Go on when each has replied or 20 minutes have passed; replies change the plan.
3. Working copies: read `references/workspaces.md` before you remove any.
4. Docker: follow `references/docker.md`.
5. Temp, caches and the jj op store: follow `references/caches.md`.
6. Report next to the ledger, with a ledger line for each manual action: space freed, by `du` of the removed paths (other sessions move `df`); what you kept and why (unpushed, holds, fresh); undescribed work in shared checkouts with its session or "unknown"; what you could not reclaim (locks, live owners). Give each sampled number its interval.

Read `references/shared-git-store.md` before you prune, forget a jj workspace, remove a git worktree, repair a worktree entry, delete an orphaned checkout, or run `jj new` in a workspace you did not create.

The space is usually, largest first, in: dangling images, buildkit cache with leaked leases, unused tagged images, orphaned sandboxes, `/tmp` families, workspaces.

`~/.dotfiles/devbox/box-cleanup` (its daily sweeps: `devbox/box-cleanup.md`) and `~/.dotfiles/agentbox/devbox-prune` (its header) already prune what their docs list; read them before you add automation. On a dev box, `sudo /usr/local/sbin/agent-clean` is the by-hand cleanup `devbox/box-cleanup.md` describes; it reads what every process holds as root: Go build caches, Bazel and buck2 outputs, worktrees nothing holds and old Docker data, session-tmp folders (on `/mnt/scratch` and `/mnt/nvme`) and `mktemp -d` folders directly under `/mnt/scratch/<user>` that no process holds and whose own mtime and ctime are over 2 days old, and stale temporary files, which `agent-clean.timer` also runs every 6 hours. Only an entry made, renamed or removed directly in a folder changes the folder's own times; a file written deeper inside does not, so fresh work below a folder's top level does not keep it. A dead folder goes whole, whatever it holds, unpushed work included; one is kept only while a process holds it, a filesystem is mounted in it, or the check of that cannot finish. Run it without `--apply` first. In a box, `systemctl --user status devbox-prune.service` shows the host unit's last run, but the box's `journalctl` cannot read its log: read it from a host session, `journalctl --user -u devbox-prune.service`. Nothing automatic judges a workspace or a tagged image live. Do by hand what they leave: unused tagged images, non-default builders, leaked leases, containers, Docker volumes, box directories agentbox did not delete, `~/.local/share/opencode` and a retired jj store (`references/caches.md` defines it).

## Pacing (every phase)

- Run one `rm` or ad-hoc `du` at a time, under `sudo ionice -c3 nice -n19`: parallel walkers plus an `rm` can hang every shell.
- Delete only while `/proc/pressure/io` `full avg10` is under 20.
- Never `lsof +D` or `fuser` a tree per candidate. Before each item, check that no process has its working directory inside it.
- Never size a candidate to decide its deletion, and never run one `du` of everything.
- Read `references/shared-disk-writes.md` before a step that writes more than 2 GB to a shared mount, or before you write a free-space guard for a batch.
- Before you promise space back, measure every path that may share inodes in one `du -xsm` run, which counts a hard-linked file once: a workspace and `~/.cache/uv`, a cache and a data directory, `os.link` copies.
- Read `references/test-leaks.md` when processes a test or harness left behind cause the space or load.

## Cleaning up after yourself

Delete only paths you prove are yours; a name proves nothing.

- Make each work directory that must outlive your `TMPDIR` with `work-dir <name>`, so the scratch reaper knows whose it is.
- Make a second tree of a repository already on the box with `agent-workspace new` or `git worktree add` from your clone, never a full clone. Remove it when its work ends.
- In an agent box, your box's tree (minus its bind-mount sources) and `/tmp` are yours or your subagents'. Any other path is yours only if your or your subagents' transcripts (the `session-attribution` skill) show the command or write that made it; else leave it and report it. In your own box, also check `docker ps -a` and `docker images`: a `registry` container there is yours.
- A core file is crash evidence first: identify it (`file core`, `gdb -batch -ex bt -c core`) before you delete it. Its backtrace names the tool that crashed; a matching restart time does not. In a box, where `dmesg` is unreadable, it can be the only evidence.
- Read `references/finding-space.md` before you delete by a glob or with `find`.
- Run a delete under `systemd-run --user --wait` when you cannot show that it ends inside your tool call's timeout, so the timeout does not stop it halfway.
