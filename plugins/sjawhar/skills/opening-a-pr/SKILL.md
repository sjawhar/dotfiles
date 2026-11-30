---
name: opening-a-pr
description: "Use when about to open a pull request or change an open one's head or body, when an open PR's head is not the one its verification ran at, before telling Sami that work is merge-ready, done or blocked on his merge, or when tempted to leave work for later or after the merge."
---

# Opening a PR

Read [references/review-preparation.md](references/review-preparation.md) now, before step 1: follow "The procedure" there, and its "Review agents" section at steps 2, 4 and 6.

1. **Empty the hardening ledger.** Follow "The hardening ledger" in that reference.
2. **Have a fresh, strong review agent audit completeness**, because you cannot audit your own scope. Give it the diff, the ledger and the authorization: the plan or issue, else Sami's request and the settled decisions, quoted. Mandate: *"You did not do this work. List everything the authorization promised that this diff does not deliver, and every hack that is still in it."* Fix and re-dispatch until clean.
3. **Run `analyze`.** Read and follow "Analysis findings" in `references/review-preparation.md` now.
4. **Have a fresh, strong implementation agent prove it works.** Read [references/proof.md](references/proof.md) now and dispatch with its mandate. Fix every defect and re-dispatch until clean. Only a named blocker that Sami explicitly waived exempts this step. While the proof is blocked, report not merge-ready and do not open the PR for review.
5. **Sweep the docs.** Grep READMEs, `docs/`, skills and AGENTS.md files for what the diff made wrong (commands, flags, paths, config keys, behavior) and fix them in this change with `updating-docs`.
6. **Get a review from a fresh, strong reviewer** of the final diff and the proof report, and fix its findings. An urgent fix still gets this review, scoped to the diff: dispatch it before you push, and let its verdict gate the merge.
7. **Capture the learning.** Read and follow "Capture the learning" in `references/review-preparation.md` now.
8. **Structure the commits and draft the body before you open or update the PR.** Read [references/commits-and-body.md](references/commits-and-body.md). Choose commits by reviewability (one commit suits a change of one concern: a single behavior change with its tests and docs) and decide this yourself.
9. **Check where the branch may go before you push.** Read "Where the branch may go" in [references/fork-and-upstream.md](references/fork-and-upstream.md) now, and follow it.
10. **Open or update the PR; default to updating.** Read [references/push-and-open.md](references/push-and-open.md) before every push, after a red CI run, and before `gh pr create`, and follow it.
    - A PR without current, observed `## Verification` evidence is not merge-ready: current means at this head, observed means you ran it.

## The plan, spec and PR also carry

- **Read [references/contract-census.md](references/contract-census.md) now** when the change tightens a contract (adds a refusal, requires, removes or renames a field, changes a process or package signature), changes a producer's schema, publish path or nullability, or makes a render a named person asked for.

## After the PR exists

- Hand off to `landing-a-pr` at once: it owns the watch and the merge, and a PR nobody watches stalls. Do not run one `gh pr view` and leave.
- Before you say done or merge-ready, restate the original goal and point to the step 4 evidence for it.

### Reviewed-head auto-merge

- Apply this sequence only to PRs a session opened outside a daemon workflow. Only the owning session enables GitHub auto-merge. Its publishing delegates (sessions it authorizes to push) may disable auto-merge and dequeue, never enable it or merge. Reviewers never enable it for PRs they review. Daemon-owned PRs follow their role's procedure. Opening non-draft or first marking ready starts the watch, not permission to enable auto-merge.

- From GitHub, read the full published SHA (the head), required review rule and target-branch `CODEOWNERS`. Missing local `CODEOWNERS` removes no required review; a rule, review list or `CODEOWNERS` you could not read from GitHub leaves the head unqualified. A head qualifies under approval rules when every approval that rule or the repository's reviewer-ownership policy (who must review) counts, including code-owner approval, is `APPROVED` at this head from a login other than the author. Under a required head-bound verdict check, require that check's success at this head and any separately required ownership approval there. Neither case qualifies with a standing `CHANGES_REQUESTED` at this head. A local subagent's pass or old approval cannot substitute.

- Do not enable auto-merge while proof is missing, findings are unresolved or an expected review is absent when rules could allow merging without it. Require a running owner able to disable/dequeue and a background job that alerts it when the published head changes. In the same turn (response containing your tool calls) that you receive or read the last result needed to qualify this head, run `gh pr merge NUMBER --repo OWNER/REPO --auto --squash --match-head-commit FULL_COMMIT_SHA`, even with other required checks pending, but not with one failed. Do not auto-merge database migrations without a merge-time migration check.

- Before every push to the open PR by you or your delegate, run `gh pr merge NUMBER --repo OWNER/REPO --disable-auto` in that push's turn. Apply this to every affected PR before multi-branch publication, including base merges, rebases and force pushes.

- If queued, remove its PR node with `gh api graphql -f query='mutation($pr:ID!){dequeuePullRequest(input:{id:$pr}){mergeQueueEntry{position state}}}' -f pr=PR_NODE_ID`. Repeat disabling after dequeue if auto-merge remains enabled.

- Then, before publication, freshly read the PR with `gh api graphql -f query='query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){pullRequest(number:$number){id headRefOid isInMergeQueue autoMergeRequest{enabledAt}}}}' -f owner=OWNER -f repo=REPO -F number=NUMBER`. Require the expected `headRefOid`, null `autoMergeRequest`, false `isInMergeQueue` and no query error. Use `id` for dequeue. A zero command exit proves none of these. Failed or unread state stops publication.

- If a head moves without that sequence, disable auto-merge at once, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. Treat the successor as unreviewed. Ask whoever pushed who owns the branch. Enable auto-merge on no head of it until they answer, and then only in the turn you receive or read the last result needed to qualify it.

- Keep the owner and background job running while auto-merge is enabled or the PR is queued, even when `ce-babysit-pr` reports readiness or exhausts its budget. Watch until `MERGED` or `CLOSED`. Before stopping or handing over the PR, disable auto-merge, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. After a crash, context compaction or unexpected job exit, first rerun the query for each owned PR. Keep its auto-merge request and queue position only if the head still qualifies unchanged, the owner can disable/dequeue, and both owner and job ran without a gap. Otherwise disable auto-merge, dequeue if queued, then rerun the query and require null `autoMergeRequest`, false `isInMergeQueue` and no query error. Only enable again after the current head qualifies and its owner and job run. Before a required head-bound verdict check is active, another writer's push can merge on an old approval before the job alerts you. Report any unreviewed queue entry or merge under your enabled auto-merge as failure, whoever pushed. Record commands, outcomes, review authority, heads, turns, owner/job start and stop evidence, gaps and fresh states. Enabling auto-merge ends neither ownership nor other merge requirements.

