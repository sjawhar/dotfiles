---
description: Creating a new git branch, worktree, jj bookmark or jj workspace
condition:
  - '(?:^|[\s;&|(`{"]|\\[nrt])git(?:\s+-C\s+\S+|\s+-c\s+\S+|\s+--no-pager)*\s+checkout\s+(?:(?:-q|--quiet|--no-track|--track|-f|--force)\s+)*-[bB]\s'
  - '(?:^|[\s;&|(`{"]|\\[nrt])git(?:\s+-C\s+\S+|\s+-c\s+\S+|\s+--no-pager)*\s+switch\s+(?:(?:-q|--quiet|--no-track|--track|-f|--force|--discard-changes)\s+)*(?:-[cC]|--create|--force-create)[\s=]'
  - '(?:^|[\s;&|(`{"]|\\[nrt])git(?:\s+-C\s+\S+|\s+-c\s+\S+|\s+--no-pager)*\s+worktree\s+add\s+(?:[^\s;&|]+\s+){0,4}?-[bB]\s'
  - '(?:^|[\s;&|(`{"]|\\[nrt])git(?:\s+-C\s+\S+|\s+-c\s+\S+|\s+--no-pager)*\s+branch\s+(?:(?:-f|--force|--no-track|--track|-q)\s+)*(?:\\?["''])?(?!(?:HEAD|origin|main|master)\b)[A-Za-z0-9_]'
  - '(?:^|[\s;&|(`{"]|\\[nrt])jj(?:\s+-R\s+\S+|\s+--repository\s+\S+|\s+--no-pager|\s+--ignore-working-copy|\s+--at-op\s+\S+)*\s+(?:bookmark|b)\s+(?:create|set|c|s)\s'
  - '(?:^|[\s;&|(`{"]|\\[nrt])jj(?:\s+-R\s+\S+|\s+--repository\s+\S+|\s+--no-pager|\s+--ignore-working-copy|\s+--at-op\s+\S+)*\s+workspace\s+add\s'
scope: "tool:bash"
interruptMode: never
---
# A branch that is not on GitHub is not work

Nobody can review, merge or find a local branch, and a test run on it counts for nothing. Before you run any test or build on this branch:

1. Commit, then push it to its own branch on GitHub: `git push -u origin <branch>`, or `jj git push --bookmark <name>`. A new branch is not the PR head a reviewer is judging, so pushing it does not disturb a review.
2. Keep one branch per deliverable. Do not start another while one of yours holds commits that are not on GitHub: push it, fold it into the branch it belongs to, or delete it (`git branch -D <name>` on your own branch).
3. Report a result with the pushed commit it ran on. A result from an unpushed commit is not evidence.
