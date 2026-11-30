# History, conflicts and push rounds

Read before you resolve a conflict, integrate a base, change a stack, or push after a review. `using-jj` has the commands and the shared-store rules.

## When to integrate the base

- Integrate for a real conflict, a required dependency, or a decision by the person who owns the work (or the stack's owner); not only to be up to date.
- Never rewrite another session's stack.
- When another session rewrites the parent PR, ask it for one parent sha it will not change before your next push, and build only on that sha.
- After a parent squash-merges, its old commits are not ancestors of the squash commit, though their content is there. Diagnose duplicate content before you pick a fix; do not replay or discard another session's commits on an ancestry guess.

## Forward fix of a published head

1. Read the remote head, base and ownership. Fetch through jj. Check which commit `@` is.
2. `jj new <published-head> <base>`. Use `jj new @ <base>` only when `@` is exactly that head.
3. Resolve each conflict by what both sides meant to change, not by picking one side's text. Recount any count the text states ("12 checks") in the merged tree. For a positional list, check its consumer (length, maximum index, unread slots): two clean appends can break it with no conflict marker.
4. Find the intended merge base from the graph, not by a blind pick in a criss-cross. Read `jj diff --git --from <merge-base> --to <head>` with concrete revisions, merge-resolution content included; a patch-id list misses that content.
5. Record what each side gave, what you kept, and the delta. Run the affected behavior at the new head, including earlier fixes a diff selector no longer picks.
6. Check that the old head is still an ancestor: `jj log -r '<published-head> & ::<candidate-head>'`; empty means lost. Read `jj git push --dry-run --bookmark <name>` in its own call, and stop on sideways, backwards or deletion.
7. Before every push to an open PR that a session opened outside a daemon workflow, as its owner or publishing delegate, disable auto-merge in that push's turn, dequeue if queued, then freshly confirm the expected head, auto-merge off and no queue entry, as "Reviewed-head auto-merge" in SKILL.md says. Failed or unread state stops the push. Daemon-owned PRs follow their role's procedure.
8. Push only that bookmark, and run `jj new` in the same `&&` chain. Check that `jj log -r '<name>@origin'` names the intended commit.
9. Request a verdict at the new sha over the real delta and all open findings. Ancestry permits a delta review; it does not certify behavior. Do not enable auto-merge on the new head before its own qualifying review.

Chain dependent mutations with `&&`. Run the check that decides whether you may push in its own tool call, and read its output before the push; do not gate a push on a paged pipeline's status.

## After every push

A push ends readiness. Rerun the step 4 proof at the new head for each surface that reaches a file changed since the last proved head (`jj diff --name-only --from <proved-head> --to <new-head>`), merge resolutions and base interactions included, update `## Verification`, and rerun the proof of each earlier fix the new diff no longer touches. Rerun it also when a base merge or a change to a deployed surface can change its result; never on a schedule.


## Verdicts and comparisons

- A verdict names a commit, not a bookmark. Check ancestry with `jj log -r '<verdict-sha> & ::<new-head>'`, and carry the verdict only as "Review gates tied to a head" in `review-and-readiness.md` says.
- Name the base and tip at both ends of a comparison, make both fetchable by other readers, and list the commits, not only a count. Mark as unverified any old-to-new commit mapping that rests on local state other readers cannot fetch.
- A two-commit diff and a merge-base diff answer different questions. To see what changed between two commits, read the files at both. For the PR's contribution, diff from the intended merge base, merge-resolution content included.
- Where a new base can change behavior, run one matrix on old base, old head, new base and new head, in one environment and window, and compare the patch effects. State what the matrix cannot see. A base change can explain an absolute difference, never a changed patch effect.

## One wave per round

- Before you request a head-bound review, read the state of the PR ahead of this one in the merge queue. If that PR, once merged, will conflict with this one or carry a change this one needs to build or pass, include that base integration in the next push. Do not wait on unrelated predecessors or a moving main.
- While a reviewer judges a held head, a plain jj read can snapshot the working copy and so rewrite a held commit you edited. Stage on an unpushed child or a scratch tree, and combine that work with a blocking fix only on purpose.
- A blocking defect after the readiness report: run `gh pr view <N> --json state` right before you post HOLD (your request to stop the merge). If it merged, fix it as a new change.
- Disclose an accidental rewrite or unrequested base merge; do not hide it with a force push. Recover forward with `using-jj`. In a shared store do not run `jj undo`, `jj op restore`, or a rewrite over a revset that matches commits you did not make.
