# Repository merge rules

Read before you change an enabled auto-merge, jump or remove a queued PR, merge in a repository another person maintains, or merge a PR that adds or changes a database migration.

## Changing an enabled auto-merge

To change the sha or message auto-merge uses, disable it (`gh pr merge <N> --disable-auto`), enable it again, and check that `enabledAt` (`gh pr view <N> --json autoMergeRequest`) changed: a second `--auto` exits 0 and changes nothing. A refused `--match-head-commit` means someone else pushed; settle who owns the branch before you retry.

## Jumping or removing a queued PR

A jump to the front of a merge queue, or the removal of a queued PR, makes GitHub rebuild every merge group behind it. A rebuilt PR waited a median 104 minutes against 34 for one that was not, and jumps and removals caused about 40% of one repository's rebuild wait.

- **Jump only a P0 fix:** a fix for something broken for everyone now, such as production down or the default branch unable to deploy. Everything else waits its turn, about one merge group, CI fixes included. Do not revert to unblock: fix forward, and jump the fix (dispatch://INFRA-5373/ask/734982aa-a0ce-47fd-840b-e68d01cdf9d9).
- **Remove a queued PR only when it must not merge at all.** Disabling its auto-merge or a push to its branch removes it too. Leave a PR whose group is going to fail in the queue: the queue removes it when the group fails, and you push the fix after that.

## Whether your token can merge here

Do not decide from `gh api repos/<owner>/<repo> -q .permissions`: it reports a user's permissions and reads all false for an App installation token, whatever the installation grants. Decide by the operation: a merge your identity already made in that repository, or a dry run.

## Approvals

- Where a code owner owns the files changed, the approval is that person's: ask them through Dispatch, with the pull request, its head and the review verdict it got.
- You may approve a pull request your own session wrote when the work had review under `sdd` from an agent that did not write it, and Sami authorized the work.
- An approval stays valid across later pushes, so ask no one to approve again because the head moved. Where the base branch's rules dismiss stale approvals (`review-and-readiness.md`, "Approvals across pushes"), GitHub dismisses it on a push, and the new head needs a new approval.

## A check over a shared budget or a total

A required check that measures a budget several PRs share (a word or line count, a file or bundle size, a quota) runs on each head, not on the merged result, so each head can pass while their sum fails on the base branch. Before you enable auto-merge, measure your PR together with every open PR that touches the budgeted files, and check whether the guard runs in the merge queue's build. Put the margin in the body ("1,999 of 2,000", not "passes").

A guard that reads a diff cannot see the state: a repository can be clean on every commit and dirty in total. Where the total matters, scan the tree on a schedule as well as the diff on a push.

## A repository another person maintains

The maintainer is not our quality gate. Send a PR only after our review passes at its head and its benefit is measured on their setup. Merge only a change that helps them, after one short note to them; close the rest. Do not hand it to them to judge.

## Database migrations

Merge a PR that adds or changes a database migration by hand (`gh pr merge <N> --squash --match-head-commit <sha>`), not with auto-merge, until the repo has a merge-time migration check: two auto-merged migration PRs can leave main with two migration heads.

1. Check that main has one migration head and the PR builds on it, then merge at once.
2. If main's migration head moved, merge main into the branch, run `alembic merge heads`, push, and merge by hand when green.
3. Do not re-parent or renumber an existing migration.
