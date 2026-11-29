# agent-secrets

- Never start a second helper: `agent-secrets/agent-secrets-helper` with no arguments runs `serve`, and a second `serve` takes the helper's socket and pins every live session again. The helper's header says how to call it without starting one.
- Never copy the machine login (`agent-secrets-helper.service` names its file) to another machine or into a box: a second helper that spends its refresh token ends the login, and only the operator can approve a new one.

Where this file and the code disagree, the code is right: follow the code and correct this file.
