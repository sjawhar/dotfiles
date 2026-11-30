---
name: squash-stack
description: Use when a gh-stack PR stack is complete and every stacked PR has its review. Also use when asked to collapse, consolidate or squash a stack into one PR, or at the end of a multi-PR sdd plan.
---

# Squash Stack

The top PR becomes the consolidated PR: its branch already holds the full diff. Make no new branch and no new PR.

## Preconditions

- `gh stack view --json` lists the stack: every branch is on the remote, every PR open.
- Each PR has a reviewer agent's review. Fix a finding on the branch whose diff introduced the line, then run `gh stack rebase --upstack` so the branches above carry it. Before you push the fixed branch or the restacked branches, follow step 2 below for every PR whose head moves.
- From an `sdd` plan: the smoke test passes and the final review has no open findings.

## Keep the stack ungrouped while you push

A PR grouped into a native stack (`gh stack link`) gets no `github-actions` check suites on `synchronize` or `labeled`, and a re-run cannot create a suite the event never created. Let the PR bases carry the order, name each base branch in the PR body, and group only at merge time if your merge command refuses an ungrouped stack. If a stack PR has no check suites, check `gh stack view --json` for grouping; `gh stack unstack <n>` brings the checks back within about 30 seconds, with no push. If the checks do not come back in that time, grouping was not the cause: look for another cause.

## Collapse the stack

Work in your own clone or worktree of the stack.

1. `gh stack view --json`: trunk, branches in order, top branch and PR.
2. Before each push or retarget, as owner or publishing delegate of PRs that sessions opened outside a daemon workflow, disable auto-merge on every such stack PR in that action's turn. Dequeue each such PR that is queued, then freshly confirm the expected head, auto-merge off and no queue entry, as `landing-a-pr`'s "Reviewed-head auto-merge" says. Failed or unread state stops publication. Only the owner enables auto-merge on the consolidated head, and only after it qualifies under that block. Daemon-owned PRs follow their role's procedure.
3. `gh stack sync --prune`. Resolve any conflict and run it again.
4. `gh pr edit <top-pr> --base <trunk>`.
5. Squash and push. The request to squash the stack is the approval for this force-push.
   ```bash
   git checkout <top-branch>
   git reset --soft $(git merge-base <trunk> HEAD)
   git commit -m "<one summary of the whole change>"
   git push --force-with-lease
   ```
   Keep a series of commits only when the layers help review: a reviewer asked for them, or each layer is one complete change whose commit builds and passes the tests without the layers above it.
6. `gh pr edit <top-pr>`: a title and body for the whole change, not the last slice: what the stack built, each consolidated PR (number, link, review outcome), and the `## Verification` section from `opening-a-pr`.
7. Close each base PR and keep its branch, whose commits its review comments point at: `gh pr close <N> --comment "Consolidated into #<top-pr>; the reviewed diff lives there."`
8. `gh stack unstack`: it removes the local tracking and the GitHub grouping, not the branches or PRs.

`gh stack` has no collapse command. Do not use `gh stack merge --squash`: it merges the stack into the trunk and skips the consolidated review.

## After approval

When Sami approves, land the consolidated PR yourself with `landing-a-pr`; do not hand it back. Then run `post-merge`.
