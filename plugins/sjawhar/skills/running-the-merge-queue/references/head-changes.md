# Evidence when the head changes

Read when a verdict, packet, run or branch tip names a different SHA. This never authorizes you to rewrite an owner's branch or review its hunks. Use `using-jj` before version-control operations, in a workspace you own.

## 1. What carries

- An approving review stays valid for its PR across later pushes: a base merge, a conflict resolution, a fix, an amend or a rebase. Ask no reviewer to confirm the new head, and do not require a verdict to name it. Where the base branch's rules dismiss stale approvals, follow GitHub (`landing-a-pr`'s review-and-readiness reference, "Approvals across pushes"); `pr-gate` applies that rule.
- A rejection stands at every later head until a later approval supersedes it.
- Every shape still needs current required CI and the changed-path acceptance at the intended head, unless a scoped `WAIVED-BY-SAMI` covers it. None of this licenses an unnecessary rebase.

## 2. Identify both commits

- A missing SHA needs clarification, not a comparison against an empty string.
- The PR's head association and the head repository's branch ref can briefly disagree. Pin the intended remote head. Local `HEAD`, a short log, push time and the title do not show what the PR contains.
- Ask the graph. The intersection returns the old SHA only for an ancestor:

```bash
jj log --no-graph -r '<old-sha>' -T 'commit_id ++ "\n"'
jj log --no-graph -r '<current-head>' -T 'commit_id ++ "\n"'
jj log --no-graph -r '<old-sha> & ::<current-head>' -T 'commit_id ++ "\n"'
```

- Resolve both inputs first. An absent object or a failed command is not a negative result.
- In another owner's store, add `--ignore-working-copy` so your read does not snapshot their files. It cannot show work they have not snapshotted.

## 3. Compare the PR's own contribution

Compare to find what the change since the last proved head touches, for the acceptance rerun, and to check that a rebase kept the PR's content.

- Record four reachable endpoints with commit lists: old base, actual pre-update tip, new base, current tip. A last-seen head can omit a later commit. For a stacked PR the base is its intended published parent or fork point, not trunk.
- An old commit that exists only locally: the owner makes it reachable by an authorized ref, or that part of the proof is unverifiable. An unreachable side never counts as identical.

```bash
jj diff --git --from <old-base> --to <old-tip>
jj diff --git --from <new-base> --to <new-tip>
```

- Prefer the repository's reproducible comparison tool: it names endpoints and keeps file boundaries and failed commands visible.
- Blob equality counts only if the surrounding file did not move. An old-tip/new-tip diff includes base movement, so whole-file inequality after a clean rebase is not by itself a PR change. A count or an owner's "identical" is not proof.
- A three-dot sibling comparison shows the contribution since the common base, not the amendment. A direct tree diff shows content differences.
- Explain file-set growth and shrinkage. A removed contribution may already be on main: read that content there. Running the comparison yourself is not a code-review judgment.
- After any head move, re-read remote files and commits against the packet. A reparented stale tree can look like reverts of later main changes and still pass CI. Compare the PR's file and commit counts with the packet and explain each difference; do not treat it as proof that a rebase destroyed content.
- Return unexplained differences to the owner or reviewer.

## 4. Record the head move

- Record the old head, the current head, the graph result, the comparison artifact and the acceptance rerun.
- Never say a verdict examined a tree it did not see.
