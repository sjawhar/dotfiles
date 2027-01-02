# On a cutover, sweep the changed directory

A cutover replaces a name, path, command, tool or interface with a new one and removes the old one: a rename, a move, a migration.

- List files with a tree walk (`git ls-files <dir>`), not a hand-written glob, which misses nested paths. Check every file type: scripts and configs record what runs.
- Before you sweep, write down the questions each file must answer (stale claim? resolved?); without them you check only what you happen to notice.
- When a decision rests on the sweep (a deletion, a merge, or a report that no stale copy is left), have a second agent sweep from the claim itself, not your search terms, and merge the hits. In omp (oh-my-pi, the agent harness), start it with the `task` tool and `agent: "scout"`, a read-only search agent; in another harness, start a read-only subagent.
