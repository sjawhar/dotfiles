---
alwaysApply: true
---
# Dispatch defects and usability requests go to INFRA

Dispatch's own code lives in the INFRA project. When a `dispatch` command is hard to use, or stores, changes or loses something wrongly, search Dispatch for the defect. Record a repro on its owning issue (correctness first), rather than working around it. Open an INFRA issue only when no existing issue covers it.

This is the Theorem resolution of the generic rule in `skill://dispatch`. A Legion role sends the recorded finding to its architect on that issue, not to a controller (`skill://legion-worker/references/findings.md`).
