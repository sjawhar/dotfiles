# Phase 6: temp, caches and the jj op store

Read this in Phase 6, before you delete temp directories, caches or jj operations. `SKILL` is set in SKILL.md.

- Ask Sami before you delete a `/tmp` entry whose owner nothing shows. Never delete by a glob in a shared directory (`finding-space.md`): the glob matches other owners' files too.
- Run `uv cache prune` when no `uv` process runs, with `UV_LOCK_TIMEOUT=3600` so it waits for the cache lock. Never `--force`: it ignores the lock running `uv` processes hold.
- Per-commit caches (`~/.cache/<tool>/<sha>`): keep each sha a remaining checkout's lockfile names; delete the rest.
- `atime` cannot say whether a cache is in use: every walk sets it (a `du`, a `find`), and `relatime` updates it at most daily. Judge use by live processes (their working directories and open files) and the lockfiles that name each sha.
- Before you blame workspaces, check `.jj/repo/op_store` (`ls .jj/repo/op_store/views | wc -l`, per-view size). A stray `refs/pull/*` fetch adds `<n>@pr` bookmarks to each view; `jj git remote remove pr` drops them.
- Compact an op store with `python3 $SKILL/scripts/jj_opstore_gc.py` (its `--help` has the flags and the switch that applies; the script's `--keep-days` sets the age it keeps by default), never plain `jj op abandon`, which strands workspaces. Keep the default age unless someone on that store still needs an older operation (to restore or revert it); then keep more days than that operation's age. Run it when no jj command runs on that store: a concurrent commit can make a change divergent. The abandon cannot be undone, so on a shared store ask Sami first.
- A retired jj store is a repository checkout whose jj store (`.jj/repo`) a newer clone of the same repository replaced, so sessions add no workspaces to it. Remove one by hand only when `jj -R <checkout> workspace list` lists no workspace but `default` and no process has its working directory inside it; SKILL.md's safety rules still apply to its `default` workspace.
