---
description: Opening a Dispatch ask, whose text does not choose who it reaches
condition:
  - '\bdispatch\s+ask\s+create\b'
scope: "tool:bash, tool:eval"
interruptMode: never
---
# A Dispatch ask's text does not choose who it reaches

`dispatch ask create --help` says whom an ask waits on. Its text is not a routing instruction: an ask that opens "Aengus: ..." on an issue assigned to Sami reaches **Sami**, and an ask meant for another agent reaches a person as a decision for them.

Before an ask, read who it will actually reach:

```sh
dispatch read <KEY> | grep -E '^(Assignee|Claimed)'
```

- **Meant for an agent?** Do not use an ask (`skill://using-dispatch`, "Keep waits visible").
- **Meant for a person who is not the assignee?** The ask will not reach them. Say the name in a comment on the issue instead, or open the ask on an issue that person is assigned.
- **Meant for the assignee?** Go ahead.
