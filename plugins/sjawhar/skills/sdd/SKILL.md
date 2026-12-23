---
name: sdd
description: "Use when building a large project autonomously with subagents (several slices or more than a day of work), usually after a spec is approved; when the user asks for SDD or /sdd by name, at any size; or when resuming such a project after a compaction. Not for a small fix."
---

# Subagent-driven development

Run Legion's workflow inside this session. You are the architect of one issue, from its plan until its production check closes it. Each task of the plan gets a lead: a `task` subagent that builds it with its own subagents, has its own tester and reviewer check it, and lands it. You plan, unblock and accept.

**Done when:** each requirement of the issue is met at the merged head and works on its real surface in production, the issue is `done`, and `finding-dropped-work` finds nothing open; or when the only thing left is a person's answer, waiting as an open ask on the issue.

Where a stock workflow skill (`subagent-driven-development`, `executing-plans`) disagrees with this one, follow this one.

## 1. Adopt the work

1. **Read the record.** Read the issue's goal, its approved spec and what changed since, its plan, and each answered question, decision and rejection with its reason and source (`using-dispatch`). With no tracker reachable, say in one line what failed, and read the repository (checked-in plans and specs, `git log`, the branch diff) and the conversation.
2. **Have a research subagent read what is really built:** each branch's diff, CI and reviews, each item marked done, and each claim about existing code, checked against the code, not a pull request's description.
3. **Keep approved things approved.** Ask no answered question again. Propose a rejected approach again only with new evidence against its reason. Reuse an existing spec, plan or review, and repair its gaps.
4. **No spec, or a change to the approved design:** write the spec version as `dispatch-writing-specs` says. While Sami answers, plan and launch the tasks it does not touch.

## 2. Write the plan

Write the plan in the issue (its Dispatch plan document, or the GitHub issue body) with `writing-plans`, and skip its execution handoff: you run the plan. Write the first draft from the record before you open more files, and send a research subagent for each gap it names.

- **The whole request.** Plan every requirement. A smaller first version is not the plan.
- **Decisions travel.** Carry each decision and rejection, with its reason and source, into the plan and into each brief it applies to.
- **Tasks that ship.** Each task ends in merged work that the requester can try on its real surface: a command, a page, an endpoint, a job. Cut by end-to-end path, not by layer. Ship the first usable path first, then the riskiest and most valuable.
- **Complete cutover.** Migrate every caller, and delete the old path, its shims, aliases and dead code, unless Sami asked to keep it.
- **Parallel by default.** A task waits only for work it needs. Give each file one writer. Name each shared contract (interface, schema, file format) and its one owner before any dispatch.
- **Each task names** the requirements it carries and the skills its agents load. Name only skills that your skill listing or `ls .claude/skills .agents/skills ~/.dotfiles/plugins/sjawhar/skills` shows.
- **Each task names its acceptance scenario:** who uses it and with which production account, how they reach it, the existing data that show it working, and the script or command that runs it. Before merge, run it where it runs for real: production, else a shared environment such as staging, never a local simulation.
- **A scenario whose data does not exist is blocked.** Point it at existing data that exercises the same behaviour. Only Sami can narrow, swap or defer a scenario.
- **Keep the plan current:** each task's lead, branch, pull request and state. After a compaction, re-read this skill and the plan before you act.

## 3. Launch the leads

Load `using-subagents` before you brief.

- **Every agent is a `task` subagent** under this session. A plan step gets no new session, tmux pane or pod. Set `task.maxRecursionDepth` to at least 3 before the session starts so a lead's tester and reviewer can spawn their own checks. Leads use the general-purpose task agent for their reviewer.
- **One lead per task,** with `agent: "deep"`. Its brief is the output of `bash "$SKILL/scripts/brief-parts.sh" implement`, verbatim, where `SKILL` is this skill's directory, then `assets/task-block.md` filled in, with the script's absolute path. A non-zero exit stops that dispatch.
- **Research** that changes nothing: `agent: "deep"`, briefed with `brief-parts.sh research`.
- **Workspaces.** Each lead makes its own tree with `agent-workspace` (`agent-workspace --help`), outside `/tmp`. You make none.
- **Launch every task that can start, at once.** A task that needs another's unmerged work starts from that task's branch.

## 4. Stay out of their loop

- **Each lead runs its own loop.** Its tester and reviewer report to it, and it fixes what they find. Relay nothing between a lead and its agents.
- **Answer only what needs the architect:** a lead's missing fact (`NEEDS_CONTEXT`), a plan change, your acceptance. Answer from the spec and the record. Ask Sami only for his authority, taste or risk appetite, with a Dispatch ask, and keep every other task moving while it waits. Authorized work needs no second approval.
- **Do no task work yourself:** no edits, builds, deploys, merges, worktrees, task measurements, or research past the record. Your own runs are your acceptance and the production check. A failing task goes back to its lead with the evidence.
- **Before you end a turn, start every task that can start.** Until the issue is `done`, end a turn only while subagents run or while only a person's answer is left. Subagent results arrive on their own: run no sleep or polling loop.
- **Message a person or a session only** with a question, a plan change, your acceptance or the close.

## 5. Accept against the goal

When a lead reports a head that its tester and reviewer passed:

1. **Red-team the goal.** Give `task(agent="goal-red-team")` the goal, the requirements the task carries, the plan and the diff. Before `done`, give it the goal, every requirement and the merged result.
2. **Answer each gap.** For each requirement it reports unmet, cite the file, test or run at that head that meets it, or send the gap to the lead.
3. **Hold the bar.** A requirement leaves the work only through a spec version Sami approved. A note in the pull request, a follow-up issue or a narrower reading removes nothing.
4. **Record and release.** Your acceptance comment on the issue names the head, each red-team finding and what you did with it. Then send the lead your acceptance, and it lands the pull request.

## 6. Merge and close

- **Leads land as `landing-a-pr` says.** The merge gates are `running-the-merge-queue`'s.
- **Move the issue's status,** and each child issue's you own, at each event. On another tracker, use its nearest states.

  | Event | Status |
  | --- | --- |
  | The first lead starts | `in_progress` |
  | Your first acceptance starts | `testing` |
  | You accept the last task | `needs_review` |
  | Your own check on the real surface in production shows it working | `done` |

  A merge or a green suite is not `done`. Close with a reason naming what shipped and the check that showed it. Ask no person to look at the result before `done`; a code owner's required approval is the one exception.
- **Finish.** Before you report done or move the issue to `done`, run `finding-dropped-work` over this session, close each row it finds, and report its row counts.
