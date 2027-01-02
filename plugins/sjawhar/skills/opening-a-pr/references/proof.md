# Step 4: prove it works

## The mandate

Dispatch a fresh `deep` agent with this text:

```text
You did not write this code. Run the shipped code path of each behaviour the change affects: the
real command, handler or page, not a mock of the thing that changed. A focused test or CI run
counts when it drives that path and shows the expected result. For each check, show a control:
put the fault back and see the check fail. Use staging only when the fault needs a condition a
lower level lacks: identity, data, deploy order, or a required service or runtime. Never prove
it in production.
Report what you ran, what you saw, and every defect.
```

## The surface

- Follow the repository's workflow for the kind of change (application, infrastructure, task authoring, task queueing). One kind's checklist is not proof for another. Exercise every boundary the change crosses.
- Every artifact has a consumer; prove it through that consumer. A skill or prompt: a fresh agent walks it. Config: apply it and observe the service. CI: trigger it. A doc: a person who did not read the diff follows it literally.
- Use the user's own access path, not a privileged shortcut: a minted cookie is not the SSO login.
- Test at the smallest place where the change's fault can show: a focused test or CI job that runs the shipped path, then a local or dev stack. Use staging only when the fault needs a condition a lower level lacks: identity, data, deploy order, or a required service or runtime. Never prove it in production.
- When the real path is hard to drive, build the test tooling, and any skill or driver the scenario needs. It is in scope.
- Trigger code that runs only after merge before the merge, from a test or a dev stack. For behaviour that only the deployment shows, name in `## Verification` the post-deployment check, its expected result and the job that runs it as a `POST-DEPLOY` row, and read its result after the deploy (`post-merge`).
- A step you must run by hand that the shipped product should run itself means the proof does not cover the product. Record that gap on the work's issue in Dispatch, the issue tracker the `dispatch` command writes to (`dispatch comment create`), not as a GitHub issue nobody asked for, and name it in `## Verification` beside the scenario that needed the step.
- A page or workflow: as each affected role, signed in as a test account of that role that you create, check each interaction the change affects and read what a user reads. Grep the e2e and spec suites for locators the change breaks, and update them.
- Fix the findings in this change.

## Scenarios

- Every change to what runs needs them, a pin, prompt, grader or workflow included. The affected scenarios are the ones the change adds, changes or claims to fix, and every existing one that exercises what it changed.
- In `## Verification`, record per scenario what ran and where, the outcome, the duration, a link, and one marker:
  - `RAN`: observed on the shipped path of the behaviour, with a control: the command, URL or record a user touches, or a focused test or CI run that drives that path. A test that mocks the changed code, a fixture or a log line is not `RAN`.
  - `BLOCKED`: the failed command and its authoritative record (the CI run, issue or record, linked), never a person's name. Check a blocker another session reports against that record. Not merge-ready.
  - `POST-DEPLOY`: behaviour only the deployment shows. The row names the post-deployment check, its expected result and the job that runs it, and `post-merge` reads the result after the deploy. It does not block readiness.
  - `WAIVED-BY-SAMI`: a named blocker that Sami explicitly waived, linked to his words. It covers that blocker on that change only.
- Size, kind, green CI and approvals are not waivers. Never skip a scenario because it is slow.
- This adds to the repository's required checks and replaces none of them.

## Merge-ready

- The PR links the pre-merge proof of each scenario that can run before the merge, and holds a complete `POST-DEPLOY` row for each that cannot. Without them, do not arm auto-merge.
- A scenario that can run before the merge and has not, or any open finding backed by a file, a command output or a trace, blocks readiness and merge. A scenario only the deployment shows does not, once the PR names its post-deployment check, expected result and job: that is not deferral.
- Surface not reachable: report "not merge-ready, verification blocked on X" with the failed command, do not open the PR for review, build the surface and run the scenario again.
- Do not ask Sami to drop a scenario or to accept a proxy for one. A blocker that survives that work goes to him as a pre-merge decision.

## Excuses that mean: run this step

- "CI is green" with no job that runs the changed path, "the mechanism says it works", "verified by inspection": you saw a mechanism, not a result.
- "Only a pin, a prompt, a doc", "too small to boot": what runs changed. Find its consumer and run it.
- "I verified it before the last fixes": those fixes are the diff now.
- "I disclosed the gap", "no test environment here": report not merge-ready, do not open it for review, and build the missing surface.
- "It gets verified after the merge" for a case that can run before it, "Sami wanted it fast", "separate PR", "follow-up issue?": that is deferral, and the change is unverified now. Do it now, and open no issue Sami did not ask for.
- "Nothing is actionable until you merge": usually false. Read this list again.
