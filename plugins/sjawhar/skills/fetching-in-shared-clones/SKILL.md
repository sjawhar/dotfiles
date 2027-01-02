---
name: fetching-in-shared-clones
description: "Use when a git fetch or pull would pass --depth, --deepen or --shallow-* in a clone other sessions share or in any worktree of one, or when a brief or message would call such a clone shallow."
---

# Fetching in shared clones

Keep a shared clone's history whole for every session that reads it.

**Done when:** `git rev-parse --is-shallow-repository` prints `false` in the shared clone after your fetch.

- **Fetch with no depth.** Never pass `--depth`, `--shallow-since` or `--shallow-exclude` to `git fetch` or `git pull` in a shared clone or in a linked worktree of one. A depth writes the clone's one `.git/shallow`, so every worktree then reads cut history, and `git merge-base --is-ancestor` says no for commits main holds. A blob-less partial clone makes a whole fetch small.
- **Make a shallow copy in a repository of your own.** Run `git init` under `$TMPDIR` and fetch into that repository with the depth.
- **Repair a cut clone with `--unshallow`.** Run `git fetch --unshallow origin`, which only adds history. If git reports a missing object, add the clone's filter (`--filter=blob:none`). A `--deepen` leaves the clone cut.
- **Call a shared clone whole or partial in a brief, never shallow.** A worker told that a clone is shallow fetches into it with a depth.
