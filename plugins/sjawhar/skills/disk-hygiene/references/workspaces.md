# Working copies

Read this before you remove a working copy (a jj workspace, a git worktree or a checkout) or a folder that holds a git store.

## Judge it

- A process standing in it, or a check-in reply that claims it, keeps it. A checkout that holds commits no remote has stays, listed for its owner.
- In a box, a missing directory proves nothing and `ps` ages read 0. Judge absence and process age from a host session, not through `systemd-run --user`, which from a box starts its command on the host (`box-mounts.md`).
- Never judge by `jj workspace list` "(empty)": it says nothing about unmerged ancestors.
- A stale checkout's diff shows later merges as changes: run `jj log -r '::@ ~ ::trunk()'` before you call it a revert.
- Leave alone knives fork checkouts (the checkouts of the forks Sami's `knives` tool manages; end one with `knives finish`, never `rm`), check-in holds and Legion daemon state (`check-in.md` finds its paths).

## Remove it by hand

- Right before it, check liveness again (process working directories, late check-in replies).
- Before you delete a finished session's scratch, search running sessions' transcripts (the `session-attribution` skill) for the path; keep it if a task prompt names it.
- Before you delete a whole folder, `tar` all its entries next to the ledger, not only the workspaces; for a jj-only workspace, also the files `.jj/working_copy/tree_state` records.
- In your own deletion loop, keep the folder when a `jj` call fails: the forget may not have happened.
