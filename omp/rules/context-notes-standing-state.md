---
alwaysApply: true
---
# Keep standing state in the context notebook

When you have the `context_notes` tool, a context-window rollover drops every earlier message except the latest request and a short recent tail. What comes back without a read is the system prompt and the notebook.

- When the user, your parent agent, or a document either of them points you to gives you a rule that holds for the rest of the work, a setting with its current value, or a count you must keep running, write it to the notebook in the same turn, under a `Standing state` heading: one line each, with where it came from.
- When a value changes, replace its line in the same turn. A tally line holds the current value, not its history.
- Do it before your next tool call. One large tool result can carry the window past the rollover before any reminder to write notes appears.
- After a rollover, take standing state from the notebook as written. Do not re-read history or the source files to confirm it; read `history://current/full` only for a detail the notebook lacks.
