---
description: Adding a check, test or finding against a threat or failure nobody has seen
condition:
  - '(?i)(?:\\[nrt]|\b)(?:add|adding|need|needs|should|must|build|building|write|writing|set(?:ting)? up|plan(?:ning)?|guard(?:ing)?|protect(?:ing)?|check(?:ing)? whether)\b[^\n.]{0,60}\b(?:TOCTOU|tamper\w*|malicious|attacker|adversar\w*|spoof\w*|compromised|defen[cs]e in depth|could (?:be |get )?(?:swapped|replaced|forged))\b'
  - '(?i)(?:\\[nrt]|\b)(?:TOCTOU|tamper\w*|malicious \w+|attacker|adversary|compromised \w+)\b[^\n.]{0,60}\b(?:so (?:I|we) (?:should|must|need)|we should|I should|needs? (?:a|an) (?:check|guard|test|hash|digest))\b'
  - '(?i)(?:\\[nrt]|\b)could (?:theoretically |in theory |potentially |conceivably )(?:be |get )?(?:swapped|replaced|tampered|spoofed|forged|substituted|changed)\b'
  - '(?i)(?:\\[nrt]|\b)(?:tamper(?:ed|ing)?|TOCTOU) (?:and \w+ )?(?:hook|case|cases|negative|negatives|test|tests|control|controls|check|probe)\b'
  - '(?i)(?:\\[nrt]|\b)(?:sha-?256|hash|checksum|digest)\b[^\n.]{0,60}\b(?:in case|so that nobody|against (?:a |any )?(?:swap|tamper|replace))'
  - '(?i)(?:\\[nrt]|\b)(?:do not|don''t|cannot|can''t|never) trust (?:pulumi|terraform|kubectl|the (?:deploy|apply|tool|cli|api)|its (?:own )?(?:output|report|exit))'
  - '(?i)(?:\\[nrt]|\b)(?:independently|separately|directly) (?:verify|confirm|check) (?:that )?(?:aws|gcp|gcloud|the cloud|the provider|production|the resource)'
  - '(?i)(?:\\[nrt]|\b)(?:fault[- ]injection|break) (?:hook|flag|switch|env(?:ironment)? var\w*)\b|\binject(?:s|ed|ing)? a fault\b[^\n]{0,60}\b(?:production|the real|hook|env(?:ironment)? var)'
  - '(?i)(?:\\[nrt]|\b)(?:add|adds|added|adding|plant\w*|inject\w*) (?:a |an )?malicious \w+|\bmalicious \w+ (?:is|was|gets) (?:added|planted|injected)\b'
  - '(?i)(?:\\[nrt]|\b)commit(?:ted|ting)?\b[^\n]{0,40}\bmutant\b|\bmutant\b[^\n]{0,40}\b(?:commit|push)\w*'
scope: "text, thinking, tool:task"
interruptMode: never
---
# A risk needs evidence before it gets a check

Sami: "Weigh a protection's cost against the evidence for its risk: a design that grows to stop an attack nobody has seen needs my yes first." He has named these as waste many times: re-reading production after `pulumi up` said it applied, hashing a file in case someone swaps it, guarding against an adversary who already holds our own rights, and a planted fault beside every test. Sources: dispatch://SAMI-1/comment/61885cb0-479b-4533-848b-f831d79efe80, dispatch://INFRA-6469/comment/a009d39e-eebf-4174-9e6d-769552dad469, dispatch://INFRA-2897/artifact/owner-cover-runbook-md section 9.

Before you add a check, a test, a guard or a review finding for something that could go wrong:

1. Name the evidence that it happens here: an incident, a log line, a failure you reproduced, or a requirement Sami wrote that names it.
2. With that evidence, go on.
3. Without it, build nothing and block nothing. Write it as one line under known limits in the PR body or report. A reviewer marks it Low.

How to test:

- Trust the tool's own success result: `pulumi up` applied, `kubectl apply` configured, the required CI checks passed. Check once, through its real surface, the behaviour a user relies on; do not read the same fact back through a second channel.
- Use the repository's own test runner and conventions. A test you wrote and saw fail before the fix is its own control: plant no second fault beside it, and never commit or push a mutant.
