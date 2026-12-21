# agent-secrets

- Never start a second helper: `agent-secrets/agent-secrets-helper` with no arguments runs `serve`, and a second `serve` takes the helper's socket and pins every live session again. The helper's header says how to call it without starting one.
- Never copy the machine login (`agent-secrets-helper.service` names its file) to another machine or into a box: a second helper that spends its refresh token ends the login, and only the operator can approve a new one.
- Two files hold a rule each: `broker-url.sh` says where the broker is, and `machine-route.sh` says which identity this machine proves and which file that is read from (`~/.config/agent-secrets/env.local`, else `/etc/profile.d/agent-secrets.sh`, which provisioning writes and only a login shell reads). A launcher or a client sources the file it needs instead of reading those two itself; `installers/agent-secrets-local.sh` and `installers/agent-secrets.sh` read `env.local` directly on purpose, and say why.

Where this file and the code disagree, the code is right: follow the code and correct this file.
