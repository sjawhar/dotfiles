# Phases 3 and 4: classify and apply working copies

Read this before you run `inventory`, `plan` or `apply`, before a manual `rm` of a working copy or of a folder that holds a git store, or to undo a forget. `S` is set in SKILL.md.

## What each class means for you

- `LIVE`: a process stands in it. Leave it.
- `UNPUSHED`, `GIT_UNPUSHED`: it holds commits no remote has. Keep it and list it for its owner.
- `PUSHED`, `MERGED`, `STALE_REGISTRATION`: `apply` handles it. Nothing to do by hand.
- `SCRATCH`: a plain directory `apply` removes once idle, unless the protected set covers it.
- `HOLDS_WORKING_COPY`, `SCRATCH_UNVERIFIED`: a plain directory with a checkout inside, or one the scan could not read. Keep it. Look inside it by hand when `$S sizes --top 15` on its root lists it (`finding-space.md`).
- `UNREGISTERED`: jj forgot it but the directory remains, and `apply` will not remove it. Find its owner before you remove it by hand.
- `UNOBSERVABLE`: outside what this process can see, often another box's. `plan` never plans it: keep it, and judge it from a host session.
- `GIT_HEAD_PUSHED`: a plain git worktree, removed only through its owner's release (`check-in.md`).

## Classify

- In a box, a missing directory proves nothing and `ps` ages read 0. Judge absence and process age from a host session (`python3 $S inventory --help` says how), not through `systemd-run --user`, which from a box starts its command on the host (`box-mounts.md`).
- Judge by the classes, never by `jj workspace list` "(empty)": it says nothing about unmerged ancestors.
- Idle hours from `plan`'s freshness gate are an upper bound on how stale a tree is, never proof that nothing writes in it; `$S procs` and `$S writers` give that proof.
- A stale checkout's diff shows later merges as changes: run `jj log -r '::@ ~ ::trunk()'` before you call it a revert.
- Leave alone knives fork checkouts (the checkouts of the forks Sami's `knives` tool manages, where `knives_checkouts` in `$S` finds them; end one with `knives finish`, never `rm`), check-in holds and Legion daemon state (`check-in.md` finds its paths).

## Apply

- Keep `systemd-run` and `-E PATH="$PATH"` in SKILL.md's apply command: a tool timeout kills a foreground run, and without `PATH` `jj` is not found. From a box, run that `apply` as a named bash service instead: there `systemd-run --user` runs it on the host (`box-mounts.md`).
- A loop that waits on the run needs a pattern that cannot match itself: `pgrep -f 'disk_hygiene[.]py apply'`.
- To undo a forget, run the `recover` command of the forget's ledger line, which also says what it restores.

## A manual `rm`

- Right before it, check liveness again (`$S procs`, late check-in replies).
- For a folder that holds a git store, read apply's borrower scan in the ledger and the store's borrower record first (`borrowed_object_dirs` in `$S` names both).
- Before you delete a finished session's scratch, search running sessions' transcripts (the `session-attribution` skill) for the path; keep it if a task prompt names it.
- Before you delete a whole folder, `tar` all its entries next to the ledger, not only the workspaces; for a jj-only workspace, also the files `.jj/working_copy/tree_state` records.
- In your own deletion loop, keep the folder when a `jj` call fails: the forget may not have happened.
