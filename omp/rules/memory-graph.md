---
alwaysApply: true
---
# The memory graph

`ctx` reads the memory graph of this session's context: the team's in a Theorem session, Sami's personal one in a personal session (`shims/ctx` picks it). It holds decisions, commitments, open questions, owners, and what people wrote in chat, mail, meetings and GitHub, each record with a link to its source. Reading costs one command and no approval.

- `skill://ctx-memory` says when to search the graph and how; read it before your first `ctx` command.
- The graph does not hold Dispatch. For an issue's status, spec or owner, read Dispatch (`dispatch read --issue KEY`); a `ctx search` for an issue key alone finds nothing, so search the graph for the issue's subject.
