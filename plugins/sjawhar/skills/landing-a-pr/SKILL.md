---
name: landing-a-pr
description: >-
  Use when any PR is open, from `gh pr create` on: after any push to it, before you watch CI
  (`gh pr checks`, `gh run watch`, sleep loops), on a check result, a bot or human review, a merge
  conflict or silence with nothing running, and when its owner approves it or says to merge or
  consolidate PRs.
---

# Landing a PR

You make the PR ready; auto-merge (`gh pr merge --auto`) merges it. `ce-babysit-pr` runs the watch loop. Where it differs from this skill, this skill wins, and its "looks ready" means check now, not merge.

## Merging

- Do not use `--admin` or any bypass that skips a check that tests the work.
- When the person who owns the work approves the PR, or says to merge or consolidate PRs, do it yourself; do not hand it back to them to click.

Read `references/repo-merge-rules.md` now and follow it.

### Reviewed-head auto-merge

- Apply this sequence only to PRs a session opened outside a daemon workflow. Only the owning session enables GitHub auto-merge. Its publishing delegates (sessions it authorizes to push) may disable auto-merge and dequeue, never enable it or merge. Reviewers never enable it for PRs they review. Daemon-owned PRs follow their role's procedure. Opening non-draft or first marking ready starts the watch, not permission to enable auto-merge.

- From GitHub, read the full published SHA (the head), required review rule and target-branch `CODEOWNERS`. Missing local `CODEOWNERS` does not remove a required review. A head qualifies under approval rules when every approval that rule or the repository's reviewer-ownership policy (who must review) counts, including code-owner approval, is `APPROVED` at this head from a login other than the author. Under a required head-bound verdict check, require that check's success at this head and any separately required ownership approval there. Neither case qualifies with a standing `CHANGES_REQUESTED` at this head. A local subagent's pass or old approval cannot substitute.

- Do not enable auto-merge while proof is missing, findings are unresolved or an expected review is absent when rules could allow merging without it. Require a running owner able to disable/dequeue and a background job that alerts it when the published head changes. In the same turn (response containing your tool calls) that you receive or read the last result needed to qualify this head, run `gh pr merge NUMBER --repo OWNER/REPO --auto --squash --match-head-commit FULL_COMMIT_SHA`, even with other required checks pending. Do not auto-merge database migrations without a merge-time migration check.

- Before every push to the open PR by you or your delegate, run `gh pr merge NUMBER --repo OWNER/REPO --disable-auto` in that push's turn. Apply this to every affected PR before multi-branch publication, including base merges, rebases and force pushes.

- If queued, remove its PR node with `gh api graphql -f query='mutation($pr:ID!){dequeuePullRequest(input:{id:$pr}){mergeQueueEntry{position state}}}' -f pr=PR_NODE_ID`. Repeat disabling after dequeue if auto-merge remains enabled.

- Then, before publication, freshly read the PR with `gh api graphql -f query='query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){pullRequest(number:$number){id headRefOid isInMergeQueue autoMergeRequest{enabledAt}}}}' -f owner=OWNER -f repo=REPO -F number=NUMBER`. Require the expected `headRefOid`, null `autoMergeRequest`, false `isInMergeQueue` and no query error. Use `id` for dequeue. A zero command exit proves none of these. Failed or unread state stops publication.

- If a head moves without that sequence, disable auto-merge at once, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. Treat the successor as unreviewed. Enable auto-merge again only in the turn you receive or read the last result needed to qualify it.

- Keep the owner and background job running while auto-merge is enabled or the PR is queued, even when `ce-babysit-pr` reports readiness or exhausts its budget. Watch until `MERGED` or `CLOSED`. Before stopping or handing over the PR, disable auto-merge, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. After a crash, context compaction or unexpected job exit, first rerun the query for each owned PR. Keep its auto-merge request and queue position only if the head still qualifies unchanged, the owner can disable/dequeue, and both owner and job ran without a gap. Otherwise disable auto-merge, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. Only enable again after the current head qualifies and its owner and job run. Before a required head-bound verdict check is active, another writer's push can merge on an old approval before the job alerts you. Report any unreviewed queue entry or merge under your enabled auto-merge as failure, whoever pushed. Record commands, outcomes, review authority, heads, turns, owner/job start and stop evidence, gaps and fresh states. Enabling auto-merge ends neither ownership nor other merge requirements.

## 1. Before the watch starts

- **Read `references/fix-round.md` now**, and again before you handle a review comment, finding, red check, conflict or trajectory trigger, post on an upstream PR, or push.
- If someone else moved the head of a PR that a session opened outside a daemon workflow, and you own it or publish for it, follow item 7 of "Reviewed-head auto-merge" at once, and push nothing. Message whoever pushed (commit author, `Omp-Session:` trailer) and wait until they answer who owns the branch. Daemon-owned PRs follow their role's procedure.
- Read and follow "Required proof" in `references/proof-and-claims.md` now.

Before you claim coverage, a guard, no regression or "cannot happen", read `references/proof-and-claims.md` and `references/guard-probes.md`. Read the first also before you certify or select proof or affected callers, prove a change that deploys, state the limits of evidence, handle a blocked or skipped scenario, or bump a fork pin. Read `references/history-and-pushes.md` before you resolve a conflict, integrate a base, push, or change a stack.

## 2. Start the babysitter

Invoke `ce-babysit-pr` with posture `target`, and give it "The babysitter's brief" in `references/watchers.md` before its first tick. Before starting or fixing any watcher, its background job included, reread that file and follow `references/watch-observation.md`. Read `references/ci-observation.md` before classifying a missing, failed or misleading check.

## 3. One fix round

- Follow `references/fix-round.md`.

## 4. After every push

Read and follow "After every push" in `references/history-and-pushes.md` now.

## 5. Report readiness

1. Reread the live PR, checks, reviews, mergeability and deploy claims.
2. Run `pr-gate` on the PR (its header gives the arguments) and read its reasons, not only its exit code. Run it also before a review gate tied to a head, and after a base move that may conflict. Decide readiness from its output and cite that output in the report: a script or checklist of your own drifts from what the gate checks.
3. Not ready while any item is unread, a finding is unresolved, an expected review has not posted and branch rules would let auto-merge go without it, or a required scenario has neither passed nor been waived by the person who owns the work. Report the blocker, the command that shows it and a link to its record; keep watching, and finish each item that does not wait on that blocker.
4. Write the report as `references/readiness-report.md` says.
5. Follow "Reviewed-head auto-merge", including its scope and timing, before this report. Merge a migration by hand where no merge-time migration check runs. Then change the head only for a failed check or review.

## 6. After the merge

Read and follow `references/deploy-run.md` now.
