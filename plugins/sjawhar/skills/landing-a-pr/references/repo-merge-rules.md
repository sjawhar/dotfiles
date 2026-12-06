# Repository merge rules

Read before you change an enabled auto-merge, merge in a repository named below, or merge a PR that adds or changes a database migration.

## Changing an enabled auto-merge

To change the sha or message auto-merge uses, disable it (`gh pr merge <N> --disable-auto`), enable it again, and check that `enabledAt` (`gh pr view <N> --json autoMergeRequest`) changed: a second `--auto` exits 0 and changes nothing. A refused `--match-head-commit` means someone else pushed; settle who owns the branch before you retry.

## Whether your token can merge here

Do not decide from `gh api repos/<owner>/<repo> -q .permissions`: it reports a user's permissions and reads all false for an App installation token, whatever the installation grants. Decide by the operation: a merge your identity already made in that repository, or a dry run.

## Approvals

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
- A PR a dev-box session has open gets a full review at its head from a cross-family subagent its author dispatches. The approval comes from a Legion reviewer: the one the PR's issue records, else one that runs on cybermonklabs/legion now. Do not ask a controller to select or forward the reviewer. Ask for the review this way:
  1. Find `<KEY>`, the Dispatch issue the PR links. If the PR links none, search Dispatch for one first, and create an issue for the review only when none exists. Ask for no separate review issue when the PR already links one.
  2. Read that issue's role holders: `dispatch api --path /api/v1/issues/<KEY>/role-holders`. In `holders`, find the entry whose `role` is `reviewer`. Its `session` is `<reviewer-id>`.
  3. Send that reviewer the PR and its head: `dispatch comment --issue <KEY> --mention session:<reviewer-id> --body '<PR URL> at <head>: review requested'`.
  4. If no reviewer is recorded, find a running Legion reviewer on cybermonklabs/legion, then send it the PR as in step 3:
     - List the live reviewers: `dispatch api --path /api/v1/agents | jq -r '.[] | select(.state == "live") | select(.title | startswith("Legion reviewer · ")) | "\(.session_id) \(.title | ltrimstr("Legion reviewer · "))"'`. Each line is `<session> <ISSUE>`.
     - Take the first line whose issue targets cybermonklabs/legion and is open (`dispatch api --path /api/v1/issues/<ISSUE> | jq -r '"\(.resolved_repo) \(.status)"'` prints `cybermonklabs/legion` and a status other than `done`), and whose `reviewer` entry in `dispatch api --path /api/v1/issues/<ISSUE>/role-holders` is that session. That session is `<reviewer-id>`.
     - If no line passes, no Legion reviewer runs now. Record on `<KEY>` that the PR waits for one: `dispatch comment --issue <KEY> --body '<PR URL> at <head>: waits for a Legion reviewer; none runs now'`. This comment reaches no one. Look again later, and send the PR when one runs.
  5. After each push, send the new head the same way, to the same reviewer while it runs; otherwise find one as in step 4.
- A PR that changes a path the base's `.github/CODEOWNERS` owns also needs that code owner's approval, as "Approvals" says, whether or not a reviewer is recorded. GitHub then requests the owner's review itself (`gh pr view <N> --repo cybermonklabs/legion --json reviewRequests`). Ask for it this way:
  1. Look in `dispatch read --issue <KEY>`, under `Open asks:`, for an open ask about this PR's approval.
  2. If there is none, open one `dispatch ask` on `<KEY>` with the PR URL, its head SHA and the review verdict at that head, and the options `Done` and `Can't`. It reaches the issue's assignee, else the project's default assignee. When that person is not the code owner, open the ask on an issue the code owner is assigned instead.
  3. After each push, if your session opened the open ask, change it to the new head and its verdict with `dispatch edit-ask`.
  4. Otherwise, open one new ask for the new head that names the earlier ask. If the earlier ask is still open, retract it: `dispatch resolve-ask --ask <its full id> --kind retracted --reason 'Replaced by <new ask> for <head>'`. Never keep two open asks for one PR.
- Nothing on a dev box posts as the Legion review App.

## theorem-labs/*

- Their own required checks and reviews; approvals as in "Approvals".
- On `theorem-labs/agent-infra` the CI reviewer App (`theorem-labs-ci-review`) reviews each head, and its approval meets the merge rule: push, fix what it finds, and request no review App for your own reviewer. A cross-family review of your own is optional and posts as a comment.

## A repository another person maintains

The maintainer is not our quality gate. Send a PR only after our review passes at its head and its benefit is measured on their setup. Merge only a change that helps them, after one short note to them; close the rest. Do not hand it to them to judge.

## Other repositories

Their own required checks and reviews.

## Database migrations

Merge a PR that adds or changes a database migration by hand (`gh pr merge <N> --squash --match-head-commit <sha>`), not with auto-merge, until the repo has a merge-time migration check: two auto-merged migration PRs can leave main with two migration heads.

1. Check that main has one migration head and the PR builds on it, then merge at once.
2. If main's head moved, merge main into the branch, run `alembic merge heads`, push, and merge by hand when green.
3. Do not re-parent or renumber an existing migration.
