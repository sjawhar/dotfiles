---
name: sdd
description: "Use when building a large project autonomously with subagents (several slices or more than a day of work), usually after a spec is approved; when the user asks for SDD or /sdd by name, at any size; or when resuming such a project after a compaction. Not for a small fix."
---

# Subagent-driven development

Where this skill and a stock workflow skill (`subagent-driven-development`, `writing-plans`, `executing-plans` or another) disagree, follow this one. Load `subagent-driven-development` and `using-subagents`.

## Who does what

- Plan: you, with `writing-plans`. When the request has several independent avenues, one `planner` per avenue (`task` with `agent: "planner"`); you integrate their plans.
- Implement, debug, acceptance: `task` with `agent: "deep"`.
- Review plans and PRs: `task` with `agent: "reviewer"`.
- Bounded research or advice: `task` with `agent: "deep"` (read-only).

You do not implement, hand the plan to another session, or serialize disjoint work. Put no cheap agent (`sonic`, `scout`, a bare `task`) in these roles: its confident plan or review misses the decision the work turns on.

## 1. Adopt the existing work

1. Find the tracker that answers with a command that exits 0, such as `dispatch issue --help` or `gh issue list`. On Dispatch, search for related work first (`skill://using-dispatch`). None reachable: say what failed in one line, work from the repo (checked-in plans and specs, `git log`, the branch diff) and the conversation, and do not skip this step or restart approval.
2. Read what is settled and what is really built, and keep an approved design approved: read `references/adopting.md` before you plan.
3. Carry the decisions and rejections into the plan and every brief they apply to, each with its reason and where it was decided: a worker without them re-proposes what was rejected, and one without the reason cannot tell where a decision stops applying.

## 2. Classify each slice

Each slice has one class (platform or application, infrastructure, task authoring, task queueing), proven only its own way. Read `references/slice-classes.md` before you write the verification plan: a slice proven with another class's checks ships unverified.

## 3. List the skills

List the repo's skill directories (for example `ls .claude/skills .agents/skills ~/.dotfiles/plugins/sjawhar/skills`) and use only names they print. Load what planning needs yourself, and pick the design, implementation, testing and infrastructure skills for the rest: the plan's `## Skill catalog` maps each step to the skills its worker loads, and each brief names them. A step that adds or changes a CI workflow maps `developing-ci`, read before the first workflow edit: a workflow written without it runs the whole suite on every push.

## 4. Write the plan

- Write the first draft from what step 1 read before you open more files, then fan subagents out to fill the gaps it names. Research never restarts an approved design, and a research brief never asks for a plan.
- Reuse an existing spec, plan or review: repair its gap, then have a `reviewer` check what the repair affects.
- The plan lives in the issue (its Dispatch document or GitHub issue body), not in a repo file or a PR.
- Plan the full request. Split parallel work into units no two workers edit, and name the shared contracts before dispatch: two workers who meet an interface mid-flight both rewrite it.
- Check every claim about existing code against what it names and cite file:line. A number read in a skill is a claim too.
- Each slice merges as one PR and ends in something the requester can try: a command that runs, a page that renders, a real record that moves. Cut thin end-to-end paths, not layers; ship the first usable one first. A slice is a merge and acceptance boundary, not a work assignment: its tasks still split, and independent slices run at once. Later slices extend the contracts named up front. A slice that needs scaffolding you would later delete merges with the next.
- Cut over completely: migrate every caller and remove obsolete paths, shims, aliases and dead code, unless Sami requires compatibility.
- Read `references/plan-sections.md` when you write the plan: its sections, workspaces, and a major design change.
- A `reviewer` gates every new plan before implementation, and, before it is built, every later plan edit that changes a slice, a shared contract, an acceptance scenario or which requirement a step meets. It checks the plan against the issue's goal and every requirement, not only whether it can be built. A requirement the plan leaves out fails unless the requester recorded it as out of scope.

## 5. Dispatch the work

Read `references/briefs.md` before the first dispatch, and `references/acceptance.md` for the scenario every brief carries. Dispatch independent work at once and keep unblocked work moving.

## 6. Acceptance after each slice

Once a slice's tasks are merged into its branch, dispatch `deep` acceptance for its outcome; the last slice runs every driver in the plan (the script or command that runs a scenario through the real surface). The acceptance worker dispatches no reviewer: it writes a failing test for each defect and sends both to the implementer session that built the slice. Mark every scenario with its marker as `references/acceptance.md` says. A `BLOCKED` scenario holds that slice's merge until every scenario runs or Sami waives its named blocker; independent work continues.

## 7. Review, then merge

Run `ce-simplify-code` once for a runtime change, scoped to the PR's diff, before the reviews (a change it applies is the new head for CI, review and proof); then run the final `reviewer`, `thermonuclear-deep-review` and `thermonuclear-code-quality` at that one head, in parallel. Fill the gate ledger and send the merge packet (`running-the-merge-queue`). Read `references/review-and-merge.md` before the final review.

The reviewers and the implementer talk to each other; you relay nothing between them. Each review brief names the implementer's agent and the other two reviewers' agents (`write agent://<name>`), and the implementer's brief names the reviewers. The other two send their findings to the final reviewer, which weighs them before it posts its verdict or approves. Each reviewer sends what must change straight to the implementer, as an exact change where it can. The implementer sends each new head straight to the reviewers whose findings it answers, and they judge it themselves. Only the final verdict at the final head, and the gate ledger, come back to you.

Judge the result against the issue's goal and every requirement, not only the plan's scenarios, and say so in each review brief. What passes, and what the `reviewer`'s verdict must hold: `references/review-and-merge.md`, "Judging the result".

## 8. Keep the issue status current

- Move the root and every child issue you own at each transition: `in_progress` when implementation starts, `testing` when acceptance starts, `needs_review` once the PR is open and its merge packet sent, `done` when your own check through the real surface (what a user of the change touches, not a test, fixture or log line) shows it working in production. A green suite, a harness screenshot or a merge is groundwork, not `done`. On another tracker keep the same states.
- A wait on Sami is an ask on the issue.
- Read `references/review-and-merge.md` before each status move: it holds the other status rules and producer-contract visibility.

## 9. Finish

Before you report anything done or move an issue to `done`, run `finding-dropped-work` over this session's transcript, close each row it finds as that skill says, and report its row counts.
