---
alwaysApply: true
---
# Wait for GitHub events; do not read GitHub on a timer

Sessions that use the same GitHub App installation share its API budget (INFRA-3663). A read that you repeat while you wait for a change spends that budget, and it usually gets an object that did not change.

- Do not read the same GitHub object again while you wait for it to change: not `sleep N` and then a read, not `gh run watch`, not `gh pr checks --watch`, not a loop of `gh pr view`, `gh pr checks`, `gh run view` or `gh api`. This applies to your scripts, your background jobs and your subagents too.
- Wait for the event. Subscribe on Envoy (`skill://envoy`) before you read the first state. Write each dot in the owner, the repository and the file name as `_`.
  - The CI of a pull request: `github.<owner>.<repo>.pr.<n>.checks`. Match its `sha` to the head that you wait for.
  - Other changes to a pull request: `github.<owner>.<repo>.pr.<n>.>`.
  - A workflow run: `github.<owner>.<repo>.workflow.<file>.completed`. Match `run_id` and `run_attempt`.
  - One job: `github.<owner>.<repo>.job.<run id>.completed`. Match `job_id`. This event ends one job, not the run.
- Use the facts in the event. Read GitHub only for a fact that the event does not give, one time for each event that changes it. Ignore a delivery that you already have.
- Read the state of runs and jobs from the event store (`tq sql`, `events.ci_runs_public` and `events.ci_jobs_public`), not from GitHub.
- Keep a finished result on disk (a completed run attempt, a job's result and its log, a merge commit ID) and use the saved copy. Do not read it from GitHub again.

For deadlines, batch limits and the store coverage, read `rule://github-api-budget`.
