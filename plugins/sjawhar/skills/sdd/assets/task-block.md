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
2. **Get independent checks.** Launch a tester and reviewer who made none of the commits as your own `task` subagents. Brief the tester with the output of `bash <brief-parts.sh path> acceptance`; use `deep` when listed, otherwise omit `agent`. Tell the tester to report UNKNOWN, not a pass, if a check enumerates nothing, unless it proves it read the intended population and zero was expected. Brief the reviewer with `... review` output and omit `agent` so it can launch independent reviewers and write its report. Tell the reviewer that a test the change adds, changes, moves or restores is a blocking finding when its expected value copies what code declares, such as a hand-kept list of members, a grant, a mapping or prose. Give each the fields above and its own report path, without another agent's findings. Use `wait` for their reports. Fix what they find and resume each with the new head, still without sharing findings.
3. **Step back after three rounds.** When a third test or review round still finds a fault, give a fresh subagent `skill://legion-stalled-work` and the three rounds' findings, and change how you repair it.
4. **Report the passed head.** When the tester passes a head and the reviewer approves it, report `DONE`, or `DONE_WITH_CONCERNS` with your concerns, with that head and the pull request. Message your coordinator only with a report that carries a status from "Reporting" above (`DONE`, `DONE_WITH_CONCERNS`, `NEEDS_CONTEXT` for a fact you lack, or `BLOCKED`), with the merged commit, or with a report that the parts above require a subagent to give its caller, such as the count and reason of a large batch of GitHub calls, or the path and text of a malformed hold file.
5. **Merge it after acceptance.** Merge through the repository's checks, required reviews and merge queue. Use `landing-a-pr` when listed. Report the merged commit.
