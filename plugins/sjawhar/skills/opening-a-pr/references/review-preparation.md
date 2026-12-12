# Review preparation

Read before step 1 of SKILL.md.

## The procedure

Do every step, in order, on every change. A skill named in a step (`analyze`, `updating-docs`, `pr-preflight`, `landing-a-pr`) supplies that step's mechanics and never replaces the step. The diff sets how much evidence a step needs, through the scenarios it affects (step 4); it never sets how many steps you do. "Later" means after the step 4 proof and before human review, never after the merge. Read each step's reference at that step, not from memory: the references change.


## Review agents

Steps 2, 4 and 6 each use a fresh, strong agent: it did not write the change, it runs a strong model rather than a cheap one (`using-subagents`), and it is from a different model family than the author's where your stream's brief permits one. Your stream's brief is the standing instructions your stream's agents work from (the task this session started from names it). It maps each capability to an agent type, for example `oracle` for review and `deep` for proof; a Claude-only brief gets a fresh Claude.

## The hardening ledger

Finish each shortcut, or name its blocker: missing access, or a decision only Sami can make. A follow-up or a GitHub issue does not clear a row. Diff against the target branch and the plan or issue, and finish anything promised but absent. No ledger (no plan with a `## Hardening ledger` section, which `sdd` plans carry)? Write one now: the request, the settled decisions, every shortcut, every part you are unsure you covered. Where the repository's own instructions require pre-PR checklists, each item of a checklist they require is a ledger row until it is done.

## Analysis findings

Run `analyze`. Fix every critical and high finding, then run it again. When one finding survives three rounds, write tried / failed / learned into the ledger, then change approach or bring Sami options with your recommendation.

## Capture the learning

A gotcha that cost more than half an hour or contradicted the docs: run `ce-compound mode:non-interactive`. Otherwise say so in one line.
