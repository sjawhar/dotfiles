# Worker briefs

Each brief is Legion's role prompt parts, then a `# Task` section, joined with blank lines. Print the parts at dispatch time with `bash "$SKILL/scripts/brief-parts.sh" <purpose>`, where `SKILL` is the absolute path of this skill's directory, given when the skill loaded. The script reads Legion's main once and takes every part from that one commit, never from a local copy, which drifts from the prompts Legion reviews:

- implement or debug (`deep`): `implement`
- acceptance (`deep`): `acceptance`
- review (`reviewer`): `review`
- research (`deep`): `research`. Its `# Task` says that the worker changes nothing.

It prints no planner part: you write the plan. Where Legion's role files carry the daemon's own section and `review_on_github` variants, it keeps the text above that section with the `approve` variants, then adds this skill's `references/worker-mechanics.md`; its header says what it keeps.

- Keep its output verbatim. A non-zero exit blocks the dispatch, with no fallback. Change the prompts only through review in Legion.
- The task names the absolute workspace, the step brief, the acceptance criteria, the branch or jj bookmark for delivery, the absolute report path, and the skill-catalog entries. Leave recovery to the worker mechanics. Do not tell the worker to update any existing ref for recovery or grant permissions the task does not hold.
- Check commands in a brief are CI's exact recipe from the repo guide or workflow: a subset passes where CI fails.
- A brief's CI lines leave when to push and when to mark the PR ready to the role prompt parts. A brief never tells a worker to push to see CI, to mark a draft ready "when CI is green", since a draft runs no CI, or to run a whole workflow by hand (`developing-ci`). A measurement that the PR's run cannot give runs only what it measures: the workflow of that one lane or job, or the build tool's test of its targets against the shared cache; a second run of one tree re-runs only the jobs that hold them.

## While the workers run

- When a worker looks silent, follow `using-subagents`' `references/waiting.md` ("A lane that looks stalled"). Ask it one direct question; a re-dispatch sends the same brief.
- When a `deep` worker's bash breaks, give it a shell tool from your kernel (`using-subagents`).
- While a PR waits for merge or deploy, continue from its branch or a dependency's branch, unless you are revising it. Post-merge production proof runs beside the next work, not instead of it.
