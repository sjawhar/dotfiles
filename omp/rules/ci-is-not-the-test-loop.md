---
description: Re-running a long test, build or CI run to find out whether a fix worked
condition:
  - '(?i)(?:\\[nrt]|\b)run(?:s|ning)? r(?:[3-9]|[1-9]\d)\b'
  - '(?i)(?:\\[nrt]|\b)CI (?:would|will|should|could) (?:need|take) (?:another|an|one more|\d)'
  - '(?i)(?:\\[nrt]|\b)(?:e2e|end-to-end|integration|browser|playwright) tests? on (?:the |a )?(?:\w+ )?(?:CI )?runner\b'
  - '(?i)(?:\\[nrt]|\b)(?:won''t|will not|doesn''t|does not|didn''t) compile\b[^\n]{0,120}\b(?:restart\w*|rerun\w*|re-run\w*|again\b|kill\w*)'
  - '(?i)(?:\\[nrt]|\b)(?:errors?|mistakes?|bugs?) in my (?:own )?tests?\b'
  - '(?i)(?:\\[nrt]|\b)push\w*,? (?:and )?then (?:run|wait for|watch) (?:the )?(?:tests?|CI|checks)\b'
  - '(?i)(?:\\[nrt]|\b)(?:re)?start(?:ing)? (?:these|those|all) (?:\w+ )?(?:runs?|tests?|suites?|checks?|jobs?|builds?|three|two|four|five)? ?again\b'
  - '(?i)(?<!(?:won''t|will not|don''t|do not|not|no need to|never|without) )(?:\\[nrt]|\b)re-?run(?:ning)? (?:the )?(?:whole|full|entire|long|e2e|end-to-end|integration|browser|playwright|remote) (?:suite|tests?|build|run)s?\b'
  - '(?i)(?:\\[nrt]|\b)then re-?run it\b|(?:\\[nrt]|\b)(?:re-?)?run (?:those|them) alone\b'
scope: "text, thinking"
interruptMode: never
---
# CI and long runs confirm; they are not your edit-test loop

Find out whether a fix works from the smallest case that shows it, in seconds or minutes (`skill://legion-fast-feedback`):

- A function or module: its unit test, run by name.
- A command or API: one call against a local build or a stubbed backend.
- A page: the page on a running dev build against a mock backend. Read the page's DOM or a screenshot to get a selector right, then run only that browser test.
- A CI job: that job alone on a small fixture, on the build service.
- Your own test code: compile or type-check it (`go vet ./pkg/...`, `tsc --noEmit`, one `bazel build` target) before you start a long run with it.

Run the long suite or push to CI once, when the small case passes. After a failure, rerun only the failed test until it passes, then the suite once. A pass at an earlier head carries to a later push that changed no file the check reads (Sami, [INFRA-4989](dispatch://INFRA-4989/ask/8955a2d4-63fc-42fc-bb41-1c3ec6b7f9f3)).
