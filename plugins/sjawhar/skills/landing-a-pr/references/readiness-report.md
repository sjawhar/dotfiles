# The readiness report

Read before you run `pr-gate` and write the readiness report (the packet). Which verdicts count is in `review-and-readiness.md`.

## The gate

Run `pr-gate` on the PR (its header gives the arguments) and read its reasons, not only its exit code. Run it also before a review gate tied to a head, and after a base move that may conflict. Decide readiness from its output and cite that output in the report: a script or checklist of your own drifts from what the gate checks.

## The packet

- **Head and scope:** full sha, title, changed files, measured deploy consequence, production-behavior disclosure.
- **Verification:** scenarios, surface, outcome, duration and evidence links at this head. A waiver from the person who owns the work is a disclosed limit, never a pass.
- **CI:** full current-head check state and diagnosed failures.
- **Review state:** each review, comment and finding by its author's ID with its disposition: `fixed @ <commit>`, `rejected because <evidence>`, or `no reviews posted yet, waiting`. Cite verdicts by PR-comment URL, each bound to its sha, never by an agent message or session file.

## Notes

- `pr-gate`'s header lists what it checks. It does not read findings or prove paths. An initial UNKNOWN mergeability is not a conflict.
- Measure deploy consequence from the full file list and diff against the workflow filters, not the body or a stat, and read the incidental changes too.
- Reread each rollback, version and deploy claim when the event it waits on happens (the deploy, the release, the base move).
- Reread the PR title and body against the final head: the squash merge message is built from them, and old subjects or retracted claims carry into main. To set a merge message the title and body do not give, add `--subject`/`--body` to the `gh pr merge --auto` command.
- A missing required scenario is a blocker, not "remaining work".
- When no merge-queue controller (`running-the-merge-queue`) handles a PR that a session opened outside a daemon workflow, follow "Reviewed-head auto-merge" in SKILL.md. Only the owning session enables auto-merge, and only in the turn it receives or reads the last result needed to qualify this head, not after this report. Before every push to the open PR, its owner or publishing delegate disables auto-merge in that push's turn, dequeues if queued, then freshly confirms the expected head, auto-merge off and no queue entry. Failed or unread state stops the push. This applies to successor heads too. Daemon-owned PRs follow their role's procedure.
