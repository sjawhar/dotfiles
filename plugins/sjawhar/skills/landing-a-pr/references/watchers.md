# Watchers and the babysitter's brief

Read before you brief `ce-babysit-pr`, start a watcher, diagnose a silent one, or watch the deploy run after the merge. Delivery after the merge is `post-merge`'s; "The deploy run" adds what it leaves out.

## The babysitter's brief

Give `ce-babysit-pr` these instructions before its first tick:

1. No automatic base update: no `update-branch` and no base merge of your own. Where "When to integrate the base" in `landing-a-pr`'s `references/history-and-pushes.md` gives a reason, message the person who owns the work and integrate only when they decide to.
2. Where Dispatch sends you its CI-result message for the PR, wake on that message: it comes at most once red and once green for each head, red at the first failed required check with the failed checks' log links where CI records them and the required checks still running, and green when every required check passed or was skipped. Dispatch sends it for a PR that an open Dispatch issue holds, to a Legion task session on that PR and to a session that claims the issue and holds no role on it (`skill://envoy`, "Wait for CI or a merge"). Read a failed check's log from its link, and read no CI state in between. If none has come by the head's deadline, do the one deadline read below. Otherwise, set one deadline for the head and wake on the PR's Envoy `checks` event for that head SHA (`skill://envoy`, "Wait for CI or a merge"). If no matching event has arrived at the deadline, read the event store once for that head. If the store is unavailable, has no relevant rows or still shows unfinished checks, run `gh pr checks` once without `--watch`. Do not use `gh run watch` or sleep, and do not repeat the read on a repository the GitHub App covers. On a repository without the App, such as an upstream, no event fires and the store has no rows: read `gh pr checks` for the head at most once per the workflow's settle time (120 seconds or more), at most 10 reads per head, and stop at settlement, a push or the tenth read. If GitHub refuses the read, or the reads run out first, report the status as unknown.
3. Wait without a full tick until every expected check is present and done: each required check and each check the previous head ran. Read the list of required checks once if you do not have it. Tick on settlement, a review event or a push. Zero checks is not "all passed".
4. Skip your checkout step; edit the PR title, body and `## Verification` directly. Your sub-skills do not approve gated runs or merge.
5. `MERGEABLE`, `CLEAN`, no open review items and settled checks do not make the PR ready. Proof and a review decide.
6. Keep your dedup, stale-sha cancellation, trajectory triggers and settle window, so one event does not start two fix rounds. Use the single deadline read in step 2 as the CI backstop. The trajectory triggers are your own `references/tick.md` thresholds over `pr-snapshot`'s `trajectory` facts.

## The watcher

- Confirm the subscription and read its warnings. Silence fits a missing command, an expired token and no event alike. When a watcher exits without a matching terminal event, use the one deadline read above.
- List the real job names before you write a filter. Match the full nested name, not a substring such as "deploy", and record the exact job and conclusion you wait for.
- A review someone acknowledged but has not posted keeps the PR not ready, green CI included. Events wake you; a fresh snapshot says what is true.
- Check run-list limits and event filters before you conclude every run for a SHA finished.
- A long watch stream can stop cleanly. When it underpins proof, reconcile its object IDs with independent reads or driver actions, and resume from the last resource version where supported.
- If you must stop an old watcher, kill its wrapper by PID, then confirm the child is gone.
- After a two-call `gh` operation (`pr ready --undo` then `pr ready`, a label added then removed, auto-merge disabled then enabled), one half can land while the other fails. Read the field you meant to change (`gh pr view <N> --json isDraft,labels,reviewDecision,autoMergeRequest`), not the last error.

## The deploy run

`post-merge` finds the deploy run that carries the merge by ancestry, pins it, and diagnoses its failure. Also:

- If the pinned run is cancelled, superseded or gone, re-resolve it and check ancestry again. When a queue coalesces or replaces runs, account for every candidate run.
- Diagnose a failed run at the named job and step, folded outcomes included.
- Cite evidence from an intermediate (pre-squash) commit by its sha and PR number.
