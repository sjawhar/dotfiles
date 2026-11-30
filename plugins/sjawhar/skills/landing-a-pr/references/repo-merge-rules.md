# Repository merge rules

Read before you change an enabled auto-merge, merge in `trajectory-labs-pbc/agent-c`, `cybermonklabs/legion`, `theorem-labs/*` or a repo another person maintains, when GitHub refuses an admin action or an approval, for a PR on a Legion branch (`legion/<KEY>`), and for a PR that adds or changes a database migration.

## Before enabling auto-merge

- Before you enable auto-merge, tell every session that can push to the branch, including a subagent that handed you the PR, to stop pushing, amending or editing the body.


## Changing an enabled auto-merge

Only the owning session changes the sha or message used by auto-merge for a PR that a session opened outside a daemon workflow. Disable it (`gh pr merge <N> --disable-auto`), dequeue if queued, then freshly confirm both states with the query in "Reviewed-head auto-merge" in SKILL.md. Enable it again only when the current head qualifies under that block. Check that `enabledAt` (`gh pr view <N> --json autoMergeRequest`) changed: a second `--auto` exits 0 and changes nothing. A refused `--match-head-commit` means someone else pushed: disable auto-merge at once, dequeue if queued, then rerun that query, require null `autoMergeRequest`, false `isInMergeQueue` and no query error, and settle who owns the branch before retrying. Daemon-owned PRs follow their role's procedure.

## A PR on a Legion branch

Legion, the daemon that runs Dispatch issues labelled `legion` through phase sessions, merges the PRs it produces (branch `legion/<KEY>`): its merger session merges the head it read. The session that asked Legion for the issue watches and does not merge.

## Whether your token can merge here

Do not decide from `gh api repos/<owner>/<repo> -q .permissions`: it reports a user's permissions and reads all false for an App installation token, whatever the installation grants. Decide by the operation: a merge your identity already made in that repository, or a dry run.

## Approvals

- Read and meet GitHub's effective review rules for the PR. Read its review decision and the commits its reviews name. Fetch the target branch's `CODEOWNERS` from GitHub for the changed paths. GitHub uses the first of `.github/CODEOWNERS`, `CODEOWNERS` and `docs/CODEOWNERS`. A 404 at all three locations is a read: there are no code owners. Do not infer that there are no code owners from a missing or stale local file.
- For required code-owner approvals, match the approvers to `CODEOWNERS` for the changed paths and confirm their approvals name this exact head. Neither `reviewDecision: APPROVED` nor approval from a GitHub App reviewer proves that the required code owners approved this head.
- A team owner (`@ORG/TEAM`) counts an approval only from a member: `gh api --paginate orgs/ORG/teams/TEAM/members --jq '.[].login'` lists them. An App is no team member. If that list cannot be read, the head does not qualify: report the team as `UNKNOWN`.
- If the effective review rules, review decision, reviews, a review's commit ID, applicable `CODEOWNERS` or a team's members cannot be read from GitHub, do not enable auto-merge or merge by hand. For a PR a session opened outside a daemon workflow, its owner or publishing delegate disables any existing auto-merge request, dequeues if queued, then freshly confirms null `autoMergeRequest`, false `isInMergeQueue` and no query error with the query in "Reviewed-head auto-merge". Daemon-owned PRs follow their role's procedure. Report each item you could not read as `UNKNOWN`. Report a required approval that GitHub shows is absent at this head as waiting for that review.
- Where a code owner owns the files changed, the approval is that person's: ask them through Dispatch, with the pull request, its head and the review verdict it got.
- You may approve a pull request your own session wrote when the work had cross-family review under `sdd` and Sami authorized the work.
- An approval counts only at the head it names: a push after approval needs a new review and approval at the new head.

## A check over a shared budget or a total

A required check that measures a budget several PRs share (a word or line count, a file or bundle size, a quota) runs on each head, not on the merged result, so each head can pass while their sum fails on the base branch. Before you enable auto-merge, measure your PR together with every open PR that touches the budgeted files, and check whether the guard runs in the merge queue's build. Put the margin in the body ("1,999 of 2,000", not "passes").

A guard that reads a diff cannot see the state: a repository can be clean on every commit and dirty in total. Where the total matters, scan the tree on a schedule as well as the diff on a push.

## trajectory-labs-pbc/agent-c

- Its own `AGENTS.md` ("Development Workflow") and `.github/AGENTS.md` ("Every PR gate routes through the aggregator", "Merge-queue (`merge_group`) routing", "Merging") hold its required checks, its review and its merge path.
- Rerun a failed required run with `gh api -X POST repos/<owner>/<repo>/actions/runs/<id>/rerun-failed-jobs` instead of pushing; `gh run rerun` returns 404 on these. It reviews the same head and leaves PR Checks alone.
- Other PR events (`gh stack link` too) start a `follow` run that copies the newest review result. After a review rerun, rerun a newer `follow` run too (`rerun-failed-jobs`, or `.../runs/<id>/rerun` if it passed), or its stale result decides.
- The session or person that owns the PR merges it; no one else does.

## cybermonklabs/legion

- Legion merges the work it produces.
- GitHub's rules for its main branch (`gh api repos/cybermonklabs/legion/rules/branches/main`) set the approvals a merge needs.
- When the rules do not require `legion-verdict`, require at least one approval at this head from a login other than the author's, and meet any higher required count. When they require `legion-verdict`, require its success at this head and any separately required approvals there. Meet "Approvals" too.
- A PR a dev-box session has open gets a full review at its head from a cross-family subagent its author dispatches. The approval comes from Legion's own reviewer: ask the INFRA Legion controller (the Envoy role `legion-infra-controller`) which running Legion reviewer reads the repository, and send that reviewer the PR and its head. Ask for no review issue, and send each new head you push.
- Nothing on a dev box posts as the Legion review App.

## theorem-labs/*

- Their own required checks and reviews; approvals as in "Approvals".
- On `theorem-labs/agent-infra` the CI reviewer App (`theorem-labs-ci-review`) reviews each head, and its approval meets the approval count; a path `CODEOWNERS` gives an owner also needs that owner's approval at this head, as "Approvals" says. Push, fix what it finds, and request no review App for your own reviewer. A cross-family review of your own is optional and posts as a comment.

## A repository another person maintains

The maintainer is not our quality gate. Send a PR only after our review passes at its head and its benefit is measured on their setup. Merge only a change that helps them, after one short note to them; close the rest. Do not hand it to them to judge.

## Other repositories

Their own required checks and reviews.

## Database migrations

Merge a PR that adds or changes a database migration by hand (`gh pr merge <N> --squash --match-head-commit <sha>`), not with auto-merge, until the repo has a merge-time migration check: two auto-merged migration PRs can leave main with two migration heads. A merge queue whose merge group runs the migration check is such a check.

1. Check that main has one migration head and the PR builds on it, then merge at once.
2. If main's head moved, merge main into the branch, run `alembic merge heads`, push, and merge by hand when green.
3. Do not re-parent or renumber an existing migration.
