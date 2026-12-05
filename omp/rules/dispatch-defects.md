---
alwaysApply: true
---
# Dispatch defects and usability requests go to INFRA

Dispatch's own code lives in the INFRA project.

When a `dispatch` command is hard to use, or stores, changes or loses something wrongly, write a repro (correctness first). Do not work around it. This rule is the Theorem resolution of the generic rule in `skill://dispatch`.

- A Legion role files no issue. It comments the repro on its own issue and mentions the architect its `Legion addressing` line names: `dispatch comment --issue <KEY> --mention-role <architect-role> --body '<repro>'`. Take `<architect-role>` from that line's architect topic, without `notifications.role.`.
- Other sessions search Dispatch for an issue that tracks the defect. If one exists, comment the repro there. Otherwise, open an INFRA issue with the repro.

Keep evidence on an issue that already tracks the defect, or reply under its existing ask. These instructions replace only filing and controller notifications for Dispatch defects. Do not send the repro to a controller through Envoy or a Dispatch mention.
