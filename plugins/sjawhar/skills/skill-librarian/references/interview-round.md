# Interview round

Step 4 of every wake in `SKILL.md`. Do these steps in order.

1. Candidates: `~/.omp/agent/sessions/-*/*.jsonl`, except your own (`_<$OMP_SESSION_ID>.jsonl`).
2. Skip a file whose mtime is before its `last interview (UTC)`: it did nothing since.
3. Run `omp-session-active` on the file, counting from its `last line` when it has a row; with no row its stretch starts at 1 (`omp-session-active --help` gives the option and the output fields). It is due when its active seconds since that line, or with no row its active seconds, reach 10800. N is its line count.
4. For each due session, from its last line (or 1) to N:
   - Consult: one `task` call with `agent: "seance"`, `sourceSession` = `<file>` (its path, or the session id), and the full text of `references/interview-question.md` as the task text, naming the stretch it covers: lines `<last line>` to N and the UTC timestamp of line N. One task per session; several sessions may go in one `tasks[]` batch. `last line` = N.
   - Reader: dispatch one `task` agent with the brief in `references/reader-brief.md`: START = last line (or 1), END = N, SCRATCH = a fresh `mktemp -d` for it alone.
5. Insert or update the Sessions row (session, harness, machine, title, `last interview (UTC)` = now, `last line` = N). Read it back before any later ledger update or routing.
