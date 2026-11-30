# Watcher observations

- One watcher per PR across all sessions; watching three PRs is one loop over three. Do other work while it runs, as a background job whose output or exit reaches you as an Envoy message or a tool follow-up.
- In a stack, run one babysitter, on the lowest unmerged PR; the owner still watches every PR in it with auto-merge enabled or a queue entry. Do not restack, reorder, split or rewrite it; ask the stack's owner.
- Do not run a bare `gh run watch` or `gh pr checks --watch`: they poll every 3 and 10 seconds, and every agent on the organisation shares one App installation's REST budget. Pass `--interval 120` or longer, or run one `gh pr checks` without `--watch` every 120 seconds or more. On a rate-limit error, back off; do not retry sooner.
- Read its first poll. Silence fits a missing command, a broken parser, an expired token and no event alike. Before you act on its exit, read the run's own status.
- List the real job names before you write a filter. Match the full nested name, not a substring such as "deploy", and record the exact job and conclusion you wait for.
- A review someone acknowledged but has not posted keeps the PR not ready, green CI included. Events wake you; a fresh snapshot says what is true.
- Call `gh` fresh for each observation so the token refreshes; do not capture one token for a long loop. Check run-list limits and event filters before you conclude every run for a sha finished.
- A long watch stream can stop cleanly. When it underpins proof, reconcile its object IDs with independent reads or driver actions, and resume from the last resource version where supported.
- Count and kill a watcher by its parent. A wrapped watch (`knives gh -- pr checks … --watch`) is a wrapper and a `gh` child. Kill the wrapper by pid, then confirm the child is gone.
- After a two-call `gh` operation (`pr ready --undo` then `pr ready`, a label added then removed, auto-merge disabled then enabled), one half can land while the other fails. Read the field you meant to change (`gh pr view <N> --json isDraft,labels,reviewDecision`), not the last error. For auto-merge and the merge queue, read `autoMergeRequest` and `isInMergeQueue` with the GraphQL query in "Reviewed-head auto-merge" in SKILL.md: `gh pr view` has no `isInMergeQueue` field.
