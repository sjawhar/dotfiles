---
name: reflect
description: "Use when reviewing a window of agent sessions for where agents failed Sami: a retrospective, a daily or weekly review, recurring corrections, broken preferences, automation chances, or whether last run's fixes held. Also when a reflection came back generic, or to choose the window."
---

# Reflect

A run reads every message Sami sent agents in one window, each with the agent work around it, and returns the failures it finds, each with its quotes. Propose a fix only after step 5: a run that starts landing changes reports categories instead of failures.

- Keep scratch on a large disk (`/mnt/nvme/<user>/<run>/`), not `/tmp`: records run to tens of MB.
- Run every reader, checker and coder, and the synthesis, on the session's strongest model. Fast models do inventory only (counting, globbing, listing): a reader that skims returns findings the checker cannot verify.

## 1. Enumerate his messages, and pick the window by them

Run three scripts of `scripts/` over the same window, each with the arguments its `--help` gives: `fetch-legion.py`, which copies Legion's sessions; `enumerate-messages.py`, given `fetch-legion.py`'s rows, writing `messages.jsonl`; and `extract-dispatch-human.py`, from the window's start, writing its readable transcript to `dispatch-events.md`.

- Pick the window by his messages, not by active time: set it around the day or week of his messages you mean to review, and keep the window only when the enumerator counts at least one message to read. A window of agent activity with none of his messages returns tool trivia.
- `enumerate-messages.py` reads the transcript store (`using-transcript-store`). Do not grep the sessions tree: a grep finds the phrase you guessed, not the message you missed. The store holds the omp sessions of the hosts `tq sql "SELECT host, count() FROM sessions GROUP BY host"` lists, and Claude Code and Codex logs from some of them. Read by hand, or name in the report as unread, each session the store does not hold: one on another host, an OpenCode session, or a Claude Code log it did not copy.
- `fetch-legion.py` prints how many Legion volumes no pod mounts. Put that count in the report as unread; do not create a pod to read them.
- Print the enumerator's counts before any reading: messages to read, rows excluded per reason, and whether Legion was read.
- Open five excluded rows per reason and judge each; put any real message of his back into `messages.jsonl`. `agent-sent` and `single-prompt` exclude a real message he writes once to a fresh session.

## 2. Build one record per message

Run `build-records.py` on `messages.jsonl` into `records/`, then `assign-readers.py` on `records/`, each with the arguments its `--help` gives.

- A record is his message in full with the agent's turns before and after it, uncut: "A", "Why?" or "False" mean nothing without the turn they answer. Do not add a cut to these scripts or pass records through a summarizer.
- Code assigns the records; a reader never picks its own, because readers that choose pick the short ones.
- `dispatch-events.md` holds his comments and ask answers, some of which reached no session. Add each of those as a Dispatch-only record (an `M9xxx` id, a `## His message (verbatim)` section, the thread it answers), indexed in `records/records-dispatch.jsonl`, and give those records to a reader too.

## 3. Read

- Start one fresh subagent per batch. Paste `references/reader.md` whole, then one line naming that batch's record paths in order and its output file.
- A reader does not grep, search `tq` or keyword-match: the record is its evidence.

## 4. Check what was read

- A fresh agent that read no records runs `references/checker.md`, pasted whole: a reader that skipped a record also skips reporting it.
- When `check-findings.py` flags more than 20 items, split them across fresh checkers, each returning a fix or a rejection per item, and merge their answers into one `verdict.json`.
- Re-run only the batches the checker names, with fresh readers, at most three rounds. Do not re-check a record that passed.

## 5. Code the findings into types

Run `count-types.py export` over `records/` and the readers' rows, writing `findings.jsonl`; then `count-types.py count` with `types.jsonl` and last run's `counts.json` as the prior, writing `counts.json` (`count-types.py --help` gives the arguments).

- Between the two commands, a fresh agent with `references/coder.md` pasted whole writes `types.jsonl`. It starts with no category list: a fixed codebook finds only the failures it already names.
- Report a pattern type only when `count` marks it `enough` (`count-types.py --help`).
- Before you name a type's cause, read its findings back in 2 to 4 of their records and say what the agent had loaded there.

## 6. Fix only what recurs

1. Compare with last run first. For each type in `counts.json`, take this run's rate per 100 records less last run's: the type has held when that difference is below -1, is unchanged when it is from -1 to 1, and has regressed when it is above 1. A type with no rate last run is new. A type that the prior `counts.json` has and this run's lacks has a rate of 0 now: classify it the same way.
2. Propose a fix only for a type `count` marks `recurs`: text costs every session that loads it.
3. Take the first home that would have stopped every finding of the type: delete or rewrite the text that caused it; point to the right text from the skill or tool the agent opens there; a mechanical gate (a refusal, a lint, a default); a rule, with `~/.dotfiles/.claude/CLAUDE.md` last.
4. Write a rule with no incident, date or quote, and give a reason only where the rule would look arbitrary, in one clause. Write "always" or "never" only for a rule with no exception. Tighten existing text before you add a paragraph (`writing-agent-skills`).
5. A fix that changes omp's own behavior ships behind a per-session gate in `~/.dotfiles/omp/extensions/experiments/gates.json`; measure it as `skill://writing-agent-skills/references/testing.md`, "Measuring a harness change", says.

## 7. Report

1. Order: the window's counts; each type with its count, its sessions, what it cost him and two example records, costliest first, where its cost is the findings he pushed back on, which `counts.json` counts; Sami's patterns, as observations for him to judge, not rules; the fixes proposed; what the run could not read.
2. Coverage: messages in the window, records read, findings kept, findings the checker rejected, records nobody read, and any agent that failed.
3. Each finding's source: its record id and the `FILE:LINE` the record names.
4. One line per workstream (the records that share an issue in `records/records.jsonl`, or a repository when they have none): what it tried to do, where its hours went (`tq time`, per session), and the shortest path that would have worked. Without these lines a failure list reads as generic.
5. Read `references/experiments.md` when a gate in `gates.json` was `random` during the window (`git log -p` over it).
6. Post the report with `dispatch artifact upload` (`skill://using-dispatch`) on the run's issue: the Dispatch issue that asked for this run, or one you file for it when none did. Attach the evidence files it cites to that issue, text a reader should find by search as a Markdown document, since search reads no other file. Put one over 25 MiB, the most Dispatch takes, in `gs://theorem-build-io/results/<KEY>/` with `gcloud storage cp --no-clobber`, and link `https://storage.cloud.google.com/theorem-build-io/results/<KEY>/<file>` (dispatch://INFRA-6331/comment/35442d72-7fc0-4b68-a448-affefdd45003). Keep a copy at `~/.dotfiles/.claude/session-analysis/YYYY-MM-DD.md`.
7. Read `references/presenting.md` before you write the message that carries the report, and before any later message that asks him to decide.
8. Groom memory last (read `references/memory-grooming.md` then), and `retain` three to five durable facts from the window.
