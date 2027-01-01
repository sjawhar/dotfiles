---
description: Starting a fourth review or test round on one spec, plan or change
condition:
  - '(?i)(?:\\[nrt]|\b)(?:review|test|tester|spec|doc|fix|re-?review|verdict|gate|reader)[- ](?:round|pass)s?[ #:-]*(?:[4-9]|[1-9]\d+)\b'
  - '(?i)(?:\\[nrt]|\b)round[ -]?(?:[4-9]|[1-9]\d+)\b(?![.,:]\d)[^\n]{0,24}\b(?:review|verdict|findings?|re-?review|fix(?:es)?)\b'
  - '(?i)(?:\\[nrt]|\b)(?:start|started|starting|begin|beginning|run|running|launch|launching|dispatch|dispatching|moving on to|on to|this is|enter|entering|need|needs|another|prepare|set up)\b[^\n.]{0,20}\bround[ -]?(?:[4-9]|[1-9]\d+)\b'
  - '(?i)(?:\\[nrt]|\b)round[ -]?(?:[4-9]|[1-9]\d+) (?:will be|is|would be|are) (?:needed|required|necessary)\b'
  - '(?i)(?:\\[nrt]|\b)(?:fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|(?:[4-9]|[1-9]\d)th) (?:review|test|fix|re-?review|reading|spec review|doc review) ?(?:round|pass)\b'
  - '(?i)(?:\\[nrt]|\b)rounds 1 ?(?:to|-|–|through|and) ?(?:[3-9]|[1-9]\d)\b'
  - '(?i)(?:\\[nrt]|\b)the loop (?:ends|stops|is done|finishes) when a round\b'
  - '(?:\\[nrt]|\b)[A-Z][a-z]*(?:Review|Rereview|Reread|Reader|Verdict)(?:V\d+)?[rR]?(?:[4-9]|[1-9]\d)\b'
  - '(?:\\[nrt]|\b)Round(?:[4-9]|[1-9]\d)[A-Z]'
scope: "text, thinking, tool:task"
interruptMode: never
---
# Three rounds, then stop the rounds

Sami's rule ([SAMI-1, 2026-12-16](dispatch://SAMI-1/comment/2460b00d-be7b-4ea4-8f78-8cc97b0a197e)): after three rounds of review or testing of one spec, plan or change, the rounds stop. A fourth round means the plan is wrong, not that one more fix is missing. "The work is converging", "each round had a different cause" and "this is not a formal round" are not exceptions.

If you own the work, do not dispatch a fourth reviewer or tester and do not start another fix round. Instead:

1. List every open finding: its severity, the round that raised it, and whether it is in new text or in a fix of an earlier fix.
2. Fix now only what would do harm once shipped: wrong behaviour, lost or wrong data, a false claim, or a security hole someone showed can happen. Write every other finding under known limits. It gets no round.
3. If nothing harmful is open, ship: send the spec for approval, or merge through the repository's gates.
4. If something is, give a fresh subagent `skill://legion-stalled-work` and the three rounds' findings, write one root-cause plan, and finish it in one pass with the reviewer and tester working with you. That pass is not round 4, and it has no round 5.

If you review a later round: check only what changed since the last round and the findings still open. Raise nothing new on unchanged text. A risk with no evidence that it happens is Low.
