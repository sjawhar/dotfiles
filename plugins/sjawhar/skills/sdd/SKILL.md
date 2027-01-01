---
name: sdd
description: "Use when building a large project with subagents (several tasks or a day of work), often after a spec is approved; when the user asks for SDD or /sdd; when resuming such work after a compaction; or when a brief says you lead a task of an SDD plan. Not for a small fix."
---

# Subagent-driven development

Run one issue as Legion would, in one session: you are the architect, and each task's lead is a subagent that runs its own team. You plan, assign and check outcomes, and never relay messages or approve steps.

**Done when:** each plan task is done or removed by a spec version the issue owner approved, the work for each requirement is merged and live (`post-merge`), the issue is `done`, and, in goal mode, you called `goal({op:"complete"})`.

Where `subagent-driven-development` or `executing-plans` disagrees, follow this skill; a lead reads only step 5; when another session holds the issue's claim, you are a lead and report to it.

## 1. Hold the goal

1. **Run in goal mode** with the objective `Deliver <ISSUE> by completing its plan.` With `goal` in your tools, call `goal({op:"get"})`: resume a paused goal; if it names another issue, ask the person to run `/goal set <objective>`. Without it, ask the person to run `/goal <objective>`, and go on.
2. **Mirror the plan in your todo list,** one item per open task. Block an item, naming its lead, while a lead or a person holds it: goal mode wakes you after each turn while an open item is unblocked. After a compaction, reread this skill and the plan.
3. **Never narrow or drop the goal:** a pull request note, a follow-up issue or a narrower reading removes no requirement.

## 2. Read the record

1. **Read the issue:** its goal, approved spec and what changed since, plan, and each answered question, decision and rejection, with its reason and source (`skill://using-dispatch`).
2. **Check what is built.** Send one research subagent to compare each branch, its CI and reviews, and each item marked done with the code, not a pull request's body.
3. **Keep approved things approved.** Ask no answered question again. Propose a rejected approach again only with new evidence against its reason.
4. **No spec, or a change to the approved design:** write the spec version as `skill://dispatch-writing-specs` says. Plan and assign the tasks it leaves alone while the owner answers.

## 3. Write the plan in the issue

In Dispatch, write each task as a `:::plan_task` block in the issue's `plan.md` (`skill://dispatch-writing-specs`, "The plan"): `serves` (its requirements) and `needs` (the tasks it waits for) as attributes, and one line of text with Owner (its lead), State (the newest fact, dated) and Done means. On a GitHub issue, use one table row per task.

- **Plan the whole request.** Every requirement has a task. A smaller first version is not the plan.
- **Each task ships** merged work that the requester uses on its real surface (a command, page, endpoint or job). Cut by end-to-end path, not by layer: the first usable path first, then the riskiest and most valuable.
- **Cut over completely.** Migrate every caller; delete the old path, its shims, aliases and dead code unless the issue owner asked to keep it.
- **A task waits only for work it needs.** Before any lead starts, give each shared contract (interface, schema, file format) one owning task.
- **Done means names the user, production account, existing data and command** that show it working on its real surface: production, else staging, never a local simulation. A task whose data does not exist is blocked: point it at existing data that exercises the same behaviour. Only the issue owner narrows it.
- **Review the plan once.** Before the first lead starts, have a fresh `task` subagent check it against every requirement; fix each gap it backs with evidence. Later edits need no review or approval.
- **Keep the plan current.** Update a task when its lead reports, then the todo list.

## 4. Assign leads

- **One lead per task:** a `task` subagent (`deep` when listed). Every agent is a `task` subagent: no new session, tmux pane or pod.
- **Brief the lead with:** "Read `skill://sdd` and follow step 5", the task, the issue link, its requirements with the spec version, the decisions and rejections that apply with their reasons, the canonical checkout and the skills to load.
- **Start every task that can start, at once.** A task that needs another's unmerged work starts from that task's branch. Give a finished lead the next task in its area; stop each helper whose result is in.

## 5. Lead one task

You own your task until its done means passes on its real surface; nobody approves your steps, and only the issue owner narrows your done means.

1. **Work in your own tree** outside `/tmp` (`agent-workspace` where installed, else `jj workspace add`), with absolute paths.
2. **Build it with your own subagents.** Ask another lead directly at its `agent://` address; never ask the architect to relay.
3. **Get one review** of each pull request that changes what runs (code, config, skills, prompts), from a `task` reviewer that made none of the commits, briefed with the requirements and done means, not other agents' findings. A test whose expected value copies what the code declares (a list member, a grant, a mapping) is a blocking finding. A pull request that changes only tests, prose nothing reads or its body, or only deletes, gets none. Fix High and Medium findings; the reviewer checks only the fix commits. List Lows and nits as known limits in the body, with no new round. The repository's merge rules (`landing-a-pr`) can ask for more.
4. **Show it on the real surface** with a tester that made none of the commits, and a control that can fail: break what the check watches and see it fail. A check that enumerated nothing is UNKNOWN, unless it shows it read the intended population and zero was expected.
5. **Merge through the repository's gates** (`landing-a-pr`).
6. **Step back after three rounds.** When a third test or review round still fails, give a fresh subagent `skill://legion-stalled-work` and the three rounds' findings.
7. **Report once**, at the end, with no progress reports: `DONE` with the merged commit and the done-means evidence (command, output, control), `DONE_WITH_CONCERNS`, `NEEDS_CONTEXT` with the one fact you lack, or `BLOCKED` with the failing command and the record you checked.

## 6. Stay the architect

- **Relay nothing, and hold no child's context.** Read a lead's final report, not its transcript.
- **Approve no step.** Authorized work needs no second approval. Answer only `NEEDS_CONTEXT`, `BLOCKED` and a plan change, from the spec and the record.
- **Do no task's work:** no edits, builds, deploys, merges, worktrees, task measurements or research past the record.
- **Check outcomes.** Compare a `DONE` or `DONE_WITH_CONCERNS` report's evidence with the task's done means. Send each gap back with the evidence; else mark the task done.
- **Decide the details of a design yourself.** Ask the issue owner only for an approval, for the shape of a system they have not decided, for what their request means, for a preference only they have, or to accept a risk. Use a Dispatch ask, and keep every other task moving.
- **Before you end a turn, start every task that can start.** Call `wait` when only a lead's result can move the work. End a turn only while subagents run or only a person's answer is left; never sleep or poll.

## 7. Close

1. **Move the issue's status:** `in_progress` when the first lead starts, `testing` at the first `DONE`, `needs_review` when the last task is done, and `done` when every merge is live (`post-merge`) and the audit finds nothing open.
2. **Audit before `done`:** the goal, each requirement, request, pending answer and local-only result, against the plan and merged work (`finding-dropped-work` when listed). Finish each open task, or have the issue owner remove it.
3. **Close the issue** with a reason that names what shipped and the check that showed it; ask no person to look first, except for a code owner's required approval. Then call `goal({op:"complete"})`.
