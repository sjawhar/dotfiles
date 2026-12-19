---
name: priority-check-ins
description: "Use when you own a priority project that a person checks in on: after a compaction, when asked to step back and replan, at each 2-hour check-in wake, and before you post a status in a check-in thread."
---

# Priority check-ins

Keep a priority project moving fast on a current plan, and let the person see where it stands without having to ask.

**Done when:** your check-in thread holds your current prioritized task list, and a check-in from the last 2 hours with its red-team findings.

## Refresh: after a compaction, or when asked to step back

1. **Step back.** Re-read what you and the person agreed are the priorities: the start of today, your check-in thread, and their comments on your issues over the past two days. Find anything important that was dropped.
2. **Write a new prioritized task list.** Give one line per task: the task, the tasks it needs first, its state, and what done means. Put first what moves the goal most.
3. **Red-team the list.** Dispatch one subagent that did not write it, with the list and the sources from step 1. Have it look for:
   - false blockers: a wait you could remove yourself;
   - dependencies that are not real;
   - wrong priorities;
   - work beyond what the person asked for;
   - something hand-built where the standard tool or practice would do.
   Fix the list from what it finds.
4. **Post the list** as a reply in your check-in thread, with one line on what the red-team changed.
5. **Work the list** as "How to work" says.

## Check in: every 2 hours

Set your own in-process timer to wake you every 2 hours for this.

1. **Red-team yourself.** Dispatch one fresh subagent with your task list, the thread since your last check-in, and the pull requests, merges and CI runs since then. It asks:
   - Is each blocker really a blocker, and each dependency real?
   - Is the order still right?
   - Is any work beyond what was asked, or hand-rolling the standard thing?
   - Where can the work go faster?
   - Has one item, blocker or promise appeared in three check-ins in a row?
2. **Act on what it finds** in the same turn. An item in its third check-in gets a new approach, not another promise.
3. **Post the check-in** as a reply in your check-in thread, in plain sentences and at most 200 words:
   - what merged or reached production since the last check-in, with links;
   - how the critical path moved, and any change to the list;
   - what stands in the way of the next step, and what you are doing about it;
   - what you need from whom;
   - what the red-team found, and what you changed.

## How to work

- **Use `skill://sdd`** to carry out the list.
- **Keep WIP low.** Finish what is open before you start more.
- **Stop at 3 rounds.** When a third review or test round still finds problems, make a new plan at the root cause instead of starting a fourth.
- **Do the work yourself, in your own tree.** Do not defer it to another issue, wait on another agent, or name an issue as the reason it is not done.
- **Do the standard thing.** Before you build something, check whether a standard tool or practice already does it.
- **Decide what you can decide.** Ask the person only for their authority, their taste or their risk appetite.
