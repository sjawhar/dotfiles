# Watchers and the babysitter's brief

Read before you brief `ce-babysit-pr` or any delegate that can publish a head, start a watcher, diagnose a silent one, or watch the deploy run after the merge. Delivery after the merge is `post-merge`'s; `deploy-run.md` adds what it leaves out.

## The babysitter's brief

Give `ce-babysit-pr` these instructions before its first tick:

1. No automatic base update. `mergeStateStatus: BEHIND` alone is no reason: no `update-branch`, no base merge nobody asked for. For a real conflict, or a base change the PR needs to build or pass, message the person who owns the work and integrate only when they decide to.
2. Wake on the PR's Envoy topic (`skill://envoy`, "Wait for CI or a merge") and run `pr-snapshot watch` in the background. Do not block on `gh pr checks --watch`, `gh run watch` or a sleep loop: the turn misses review events. On a repo our GitHub App is not installed on (every upstream project) the subscription is accepted but never fires (`skill://envoy`, "Subscribe to a topic"). There, `pr-snapshot watch` or another timed re-check is the only wake.
3. When one check completes, wait without a full tick until every expected check is present and done: each check the branch rules require (`gh pr checks <N> -R <owner>/<repo> --required`) and each check the previous head ran. Tick then, on a review event, or on a push. Zero checks is not "all passed".
4. Skip your checkout step; edit the PR title, body and `## Verification` directly. Your sub-skills do not approve gated runs or merge.
5. `MERGEABLE`, `CLEAN`, no open review items and settled checks do not make the PR ready. Proof and a review of the current head decide.
6. Keep your dedup, stale-sha cancellation, trajectory triggers, settle window and backstop, so one event does not start two fix rounds. The trajectory triggers are your own `references/tick.md` thresholds over `pr-snapshot`'s `trajectory` facts.
7. Follow "The publishing delegate's brief" below, and give it to each sub-skill that can push.

## The publishing delegate's brief

For a PR that a session opened outside a daemon workflow, give its publishing delegates this text, the whole eight-item "Reviewed-head auto-merge" block of SKILL.md, the PR, its owner, its current full head and the effective review rule. Daemon-owned PRs follow their role's procedure.

```text
Before every push to the open PR by you or a delegate, disable auto-merge in that push's turn, dequeue if queued, then freshly confirm the expected head, auto-merge off and no queue entry.
This includes ce-resolve-pr-feedback, ce-debug, host update-branch and managed-stack propagation.
Pass this restriction to further delegates.
Delegates may disable auto-merge and dequeue for this sequence, but never enable auto-merge or merge.
If the remote head differs from the head you were given or last pushed, disable auto-merge at once, dequeue if queued, then freshly confirm both states. Only the owner enables it again, and only in the turn it receives or reads the last result needed to qualify this head under the supplied block.
If you cannot complete the sequence, retain the unpushed fix and report pending publication.
ce-debug returns fixed-not-pushed, not fixed-and-pushed.
ce-resolve-pr-feedback reports the fix as pending publication, not as done.
The watcher is the running owner, able to disable auto-merge and dequeue, plus a background job (the change detector below) that alerts it when the published head changes. The Envoy subscriptions below are not that job.
Subscribe to both `notifications.github.OWNER.REPO.pr.NUMBER` and `notifications.github.OWNER.REPO.pr.NUMBER.>`.
The exact topic receives head/queue events; the descendant topic receives reviews and checks.
Run the background change detector too; launch a potentially long-lived job with `timeout: 0`.
Read its first result and handle its exit. On an alert, freshly read the PR. If the head moved, disable auto-merge at once, dequeue if queued, then freshly confirm.
When ce-babysit-pr reports readiness or exhausts its budget, the owner keeps watching. Do not dequeue a reviewed PR merely for that report or exit.
Continue watching for published-head changes until MERGED or CLOSED. Do not reset ce-babysit-pr's fixed budget to do so.
Before the owner stops or hands the PR to another owner, it disables auto-merge, dequeues if queued, then freshly confirms both states.
After a crash, context compaction or unexpected job exit, first reread each owned PR's head, auto-merge and queue state.
Keep its auto-merge request and queue position only if the head still qualifies unchanged, the owner can disable/dequeue, and both owner and job ran without a gap.
Otherwise disable auto-merge at once, dequeue if queued, then freshly confirm both states.
Only the owner enables auto-merge again, and only after the current head qualifies and its owner and job run.
Record evidence that owner and job ran, and every actual or unknown gap. Any unreviewed queue entry or merge during a gap still fails.
The owner does not enable auto-merge without a working watcher or authority to disable and dequeue.
```

- Item 1 of the babysitter's brief and the branch-ownership rules still hold: this brief grants no rebase, force-push or branch-update authority.
- Disabling and dequeueing are not merging.

## The watcher

Before you start or fix a watcher, read and follow `watch-observation.md`.

## After the merge

After the merge, before watching its deploy run, read and follow `deploy-run.md`.

