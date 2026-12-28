---
description: The shared GitHub API budget for scripts that poll or read runs, jobs, checks, deployments or commits one at a time
condition:
  - 'xargs[^\n]*-P\s*\d+[^\n]*\bgh\b'
  - 'actions/runs/(\{|\$|%s|%d|"\s*\+|''\s*\+)'
  - 'actions/jobs/(?:\$\{?\w+\}?|\{[^}/\r\n]*\}|%[sd])(?:/logs\b|(?=["''\s);|&]|\\["nr]|$))'
  - '\bgh\s+run\s+view\s+["'']?\$\{?[A-Za-z_]'
  - '\bgh\s+run\s+list\b[^\n]*--commit[=\s]+["'']?\$\{?[A-Za-z_]'
  - '\bgh\b[^\n]*(pulls|commits|check-runs|check-suites)/(\{|\$\{?[A-Za-z_])'
  - 'check-runs/(?:\$\{?\w+\}?|\{[^}/\r\n]*\}|%[sd])/annotations\b'
  - '\b(?<url>[A-Za-z_]\w*)[ \t]*=[ \t]*f\\?["''][^"''\\\r\n]*check-runs/\{[^}/\r\n]*\}\\?["''][ \t]*(?:\r?\n|\\n)[ \t]*(?:(?!\\[nr])[^\r\n])*?\{\k<url>\}/annotations\b'
  - 'deployments/(?:\$\{?\w+\}?|\{[^}/\r\n]*\}|%[sd])/statuses\b'
  # Match repeated API reads in shell and Python loops. An opaque comparison URL
  # needs base...head in the path or an HTTP request in the same shell command.
  # Bound loop scans because Omp rechecks tool arguments as they stream.
  - '^(?=[\s\S]*(?:actions/|deployments/|compare/|gh\s+run\s+view))[\s\S]*?(?:^|"command":"|[;&|(\r\n]|\\[nrt])(?:[ \t]|\\t)*(?:for|while|until)\b(?:[^\r\n\\]|\\(?![nr]).){0,4096}?(?:;|\r?\n|\\n)(?:[ \t]|\\t)*do\b(?:[ \t\r\n]|\\[nrt])(?:(?!(?:\b|\\[nrt])done\b)[\s\S]){0,2048}?(?:(?:\b|\\[nrt])(?:for|while|until)\b(?:[^\r\n\\]|\\(?![nr]).){0,4096}?(?:;|\r?\n|\\n)(?:[ \t]|\\t)*do\b(?:[ \t\r\n]|\\[nrt])(?:(?!(?:\b|\\[nrt])done\b)[\s\S]){0,2048}?(?:\b|\\[nrt])done\b(?:(?!(?:\b|\\[nrt])done\b)[\s\S]){0,2048}?)??(?:(?:\b|\\[nrt])gh\s+(?:run\s+view\s+(?:\\?["''])?\d+|api\b(?:\\\r?\n|\\{3}n|(?!\\[nr])[^;&|\r\n]){0,2048}?actions/runs/\d+)|actions/workflows/[^/\s"''\\]+/runs|actions/jobs/\d+/logs|deployments/\d+/statuses|\b(?:repos|repositories)/[^"''\s\\]+/compare/[^/"''?\s\\]+|(?<![\w./$-])(?:\$\{?\w+\}?/|\{[^}/\r\n]{0,128}\}/?)compare/[^/"''?\s\\]+?\.\.\.[^/"''?\s\\]+|(?:\b|\\[nrt])(?:gh\s+api|curl)\b(?:\\\r?\n|\\{3}n|(?!\\[nr])[^;&|\r\n]){0,2048}?(?<![\w./$-])(?:\$\{?\w+\}?/|\{[^}/\r\n]{0,128}\}/?)compare/[^/"''?\s\\]+)(?=[/?"''\\\s);|&]|$)'
  - '(?:^|"code":"|\r?\n|\\n)(?<indent>(?:[ \t]|\\t)*)(?:while|for)\b(?:(?!\\[nr])[^\r\n]){0,400}?:(?:\r?\n|\\n)(?:\k<indent>(?:[ \t]|\\t)(?:(?!\\[nr])[^\r\n]){0,1024}(?:\r?\n|\\n)){0,64}\k<indent>(?:[ \t]|\\t)(?:(?!\\[nr])[^\r\n]){0,1024}?(?:deployments/\d+/statuses\b|actions/jobs/\d+/logs\b|\b(?:repos|repositories)/[^"''\s\\]+/compare/[^/"''?\s\\]+|(?<![\w./$-])(?:\$\{?\w+\}?/|\{[^}/\r\n]{0,128}\}/?)compare/[^/"''?\s\\]+?\.\.\.[^/"''?\s\\]+)'
scope: "tool:bash, tool:eval, tool:write"
interruptMode: never
---
# The GitHub API budget is shared

Every agent session reaches GitHub through one App installation per organization. Its REST budget is shared by every session on every machine, and a script that spends it stops every lane's `gh` until the hour resets. On 2026-11-03 three CI sweeps of `actions/runs/<id>/jobs` over about 10,000 runs spent the whole theorem-labs hour by 07:58Z.

- Run at most 4 GitHub API calls in parallel. Use events for polling and stored results for repeated reads.
- For a deploy wait, check the deployment with `dispatch deploys --repo OWNER/REPO`.
- Compare commits in a local clone with `git log BASE..HEAD` or `git diff BASE...HEAD`.

Actions runs and jobs are in the event store: it holds each run attempt's and job's newest state (largest `action_rank`), including queued and running, within seconds of each change for repositories the GitHub App sees, since 19 Dec 2026 17:24Z. Use `tq sql` with `events.ci_runs_public` and `events.ci_jobs_public`; use `events.ci_job_steps_public` for step times. These public views exclude repositories named by private projects. Zero rows for an expected run mean the store does not cover it, not that no run exists. In a pod without `tq`, if the store URL is set and the token file is readable and nonempty, run `printf 'Authorization: Bearer %s\n' "$(cat "$TRANSCRIPT_STORE_TOKEN_FILE")" | curl -sS --fail-with-body -H @- "$TRANSCRIPT_STORE_URL" --data-binary '<query>'`. Ask GitHub once for a needed log or artifact.

Wait for a run attempt on its Envoy event, never on a loop of reads. For a run that gets a workflow event, subscribe to `github.<owner>.<repo>.workflow.<file>.completed` (dots in the file name as `_`) and match both `run_id` and `run_attempt`. Envoy skips a run that lists a pull request unless its path is `.github/workflows/ci-results.yaml` or `.github/workflows/ci-results-push.yaml`, or it runs on the repository's own default branch with a known trigger other than `pull_request` or `pull_request_target`. A `github.<owner>.<repo>.job.<run id>.completed` event ends one job, not the run. For a pull request's CI, subscribe to `github.<owner>.<repo>.pr.<n>.checks` and match its `sha` to the awaited head. Set the deadline past the run's expected end (its usual duration, plus margin). If no matching event arrives by the deadline, or no event is published, read the store once at the deadline for that run ID and attempt or pull-request head. Read GitHub once only if the store is unavailable, has no relevant rows, or still shows unfinished checks. If that read shows the run still going, set one new deadline past its new expected end, or report it as running. Unsubscribe once the run is known to have ended, by its event or a read, not at the deadline.

Before a script makes more than about 500 calls:

- Read `X-RateLimit-Remaining` and `X-RateLimit-Reset` from your own calls' responses (`gh api -i`, or `--include` on the first call of a batch), and keep at least 5,000 calls of the hour for the other sessions. Stop the script when `remaining` falls under that. **Do not use `gh api rate_limit` for this**: it can read a different counter from the one your calls spend. On 2026-11-27 theorem-labs' installation was refusing calls with `403` and `X-RateLimit-Remaining: 0` from 21:04Z, while `gh api rate_limit` at 21:12:26Z answered `core 14,601 remaining, reset 21:39:17Z`; the real reset was 21:16:17Z.
- A script that stops on the budget must tell a refusal from a result: a `403` body parses as an empty list, so a sweep that treats it as data reports "nothing found" instead of stopping. Print UNKNOWN on any error and test both ways before trusting it.
- Store each answer on disk and read the store before you fetch. A finished run attempt (`actions/runs/<id>/attempts/<n>/jobs`), a merged pull request and a commit do not change, so fetch each one once, ever. Look for an earlier sweep's store under `/mnt/nvme/<user>/tmp` and `/mnt/nvme/<user>/scratch` first.
- Use one GraphQL query for many objects (25 pull requests per query, with aliases) in place of one REST call each. GraphQL has a budget of its own.
