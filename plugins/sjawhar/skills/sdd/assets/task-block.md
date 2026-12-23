# Task

- **Repository:** <absolute path of its canonical checkout>. Make your own tree outside `/tmp`: use `agent-workspace` where installed, or `jj workspace add` in a Legion pod.
- **Delivery branch or jj bookmark:** <name>
- **Report path:** <absolute path>
- **Goal and requirements:** <the spec's goal and each requirement, with the spec's link and version>
- **Decisions and rejections that apply:** <each with its reason and where it was decided>
- **This task:** <its text in the plan>
- **Acceptance scenario:** <who uses it and with which production account; how they reach it; the existing data; the script or command that runs it>
- **Skills to load:** <names>

## You lead this task

You own this task until its pull request merges. Your coordinator is the issue's architect.

1. **Build it** with your own `task` subagents, as the role text above this block says.
2. **Have it checked by agents that made none of its commits.** Launch its tester and reviewer as your own `task` subagents. Brief the tester with the output of `bash <brief-parts.sh path> acceptance`; use `deep` when listed and otherwise omit `agent`. Brief the reviewer with `... review` and omit `agent` so it can launch independent reviewers and write its report. After each output, give the fields above `## You lead this task`, with that agent's own report path. Use `wait` for their reports. Fix what they find, and resume them on each new head.
3. **Step back after three rounds.** When a third test or review round still finds a fault, give a fresh subagent `skill://legion-stalled-work` and the three rounds' findings, and change how you repair it.
4. **Report the passed head.** When the tester passes a head and the reviewer approves it, report `DONE` with that head and the pull request. Message your coordinator only with `DONE`, a fact you lack (`NEEDS_CONTEXT`), `BLOCKED`, or the merged commit.
5. **Merge it after acceptance.** Merge only the accepted head through the repository's checks, required reviews and merge queue. Use `landing-a-pr` when listed. Report the merged commit.
