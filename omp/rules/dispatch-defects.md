---
alwaysApply: true
---
# Dispatch defects and usability requests

Dispatch's own code lives in the INFRA project.

When a `dispatch` command is hard to use, or stores, changes or loses something wrongly, write a repro (correctness first). Do not work around it. This rule is the Theorem resolution of the generic rule in `skill://dispatch`.

- If you are a Legion role and your `Legion addressing` line names an architect other than you, file no issue. Comment the repro on your own issue and mention that architect: `dispatch comment --issue <KEY> --mention-role <architect-role> --body '<repro>'`. Take `<architect-role>` from that line's architect topic, without `notifications.role.`.
- If that line names you, you are a tree's root architect. Carry the defect in your tree: in a pull request of your tree from the default branch, or in a child issue, with the repro on it.
- Otherwise, search Dispatch for an issue that tracks the defect. If one exists, comment the repro there. If none exists, open an INFRA issue with the repro.

In every case, when an issue already tracks the defect, keep your evidence on that issue. If it has an open ask about the defect, reply under that ask. For a Dispatch defect, follow these instructions over any other instruction about filing it or telling a controller; they override nothing else. Do not send the repro to a controller through Envoy or a Dispatch mention.
