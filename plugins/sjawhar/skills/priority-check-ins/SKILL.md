---
name: priority-check-ins
description: "Use when you own a priority project that a person checks in on: when the person asks you to step back or refresh your plan (often right after compacting you), at each 2-hour check-in, and before you post a status in a check-in thread."
---

# Priority check-ins

Keep a priority project moving fast on a current plan, and let the person see where it stands without having to ask.

Your check-in thread is the thread where the person checks in on your project; a refresh request names it.

**Done when:** your check-in thread holds your current prioritized task list, and a check-in from the last 2 hours in the form of "Check in" step 3, with what its red-team changed under Doing.

## Refresh: when asked to step back or refresh your plan

1. **Step back.** Re-read what you and the person agreed are the priorities, at the start of today and over the past two days: in your check-in thread and in their comments on your issues. Find anything important that was dropped.
2. **Write a new prioritized task list.** Give one line per task: the task, the tasks it needs first, its state, and what done means. Put first what moves the goal most.
3. **Red-team the list.** Dispatch one subagent that did not write it, with the list and the sources from step 1. Have it look for:
   - false blockers: a wait you could remove yourself;
   - dependencies that are not real;
   - a task that looks in progress but has not moved;
   - a task left unstarted whose wait has already cleared, or never needed the wait;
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
   - Is each task the list shows as in progress actually moving, by its last commit, run or message?
   - For each task not in progress, why not now? If it waits on something, has that already happened, has the task's own result already happened, or does it need the wait at all?
   - Is the order still right?
   - Is any work beyond what was asked, or hand-rolling the standard thing?
   - Where can the work go faster?
   - Has one item, blocker or promise appeared in three check-ins in a row?
2. **Act on what it finds** in the same turn. An item in its third check-in gets a new approach, not another promise.
3. **Post the check-in** as a reply in your check-in thread, in this form. Keep the bold words. Write one or two short sentences a line, and under 150 words above the tasks.
   - **Overall:** First answer each question in this thread that the person asked and nobody answered: yes or no, then why. Then say if the work meets its deadline: on time, late or stuck, by how much, and the main reason. Without a deadline, name the next thing that the person can use, and what stands before it.
   - **Finished:** What the person can now use or see that is new since your last check-in. A review that passed is not such a thing. If nothing: "nothing new".
   - **Doing:** What is being made now, what the red-team changed, and your own next step.
   - **Blocked:** Only work that stands still until a person or a system outside your team acts. Say who, what you asked them, and when. If you do not know the cause, say so, and say what you do to find it. Else "nothing".
   - **From you:** The one decision or act that you need from the person now, with your recommendation. If they can decide it today, ask today, also for a fallback. If you need one later: "nothing now", then what comes and when. Else "nothing".
   - **Tasks:** One line for each task under way: its name in plain words, what works now, and what is left before it is done.

   Before you post:
   - **Write for a person who reads on a phone and has never seen the code.** They know the goal and this thread, not your notes, your agents or your task names. Do not name a part, a test or a fix. Say what the person can now do with it, or what goes wrong without it. No task ids, agent names, commit ids, file names or issue keys.
   - **Find the note, record or output behind each time, name, cause and "done".** If there is none, take it out, or say "I expect" or "not known". Do not make up a date.

## How to work

- **Use `skill://sdd`** to carry out the list.
- **Keep WIP low.** Finish what is open before you start more.
- **Stop at 3 rounds.** When a third review or test round still finds problems, make a new plan at the root cause instead of starting a fourth.
- **Do the work yourself.** Do not hand it to another issue or a peer agent, and do not name an issue as the reason it is not done.
- **Do the standard thing.** Before you build something, check whether a standard tool or practice already does it.
- **Decide what you can decide.** Ask the person only for their authority, their taste or their risk appetite.
