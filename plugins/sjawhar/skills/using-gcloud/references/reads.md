# Which identity reads what

Route 1 of `SKILL.md`, "A permission error": a read, never with a person's key.

- Google metadata, IAM policies, logs, spend rows and the other Google reads: `gcloud-reader`, whose header says which reader account reads which objects, and where.
- Azure resources: `az-reader`.
- The tailnet's devices (`devices`) or policy file (`acl`): agent-infra's `legion/checks/tailnet-read.sh`, run from a file, never from `<(...)`; its header gives the arguments and the reason it needs:
  `f=$(mktemp) && gh api 'repos/theorem-labs/agent-infra/contents/legion/checks/tailnet-read.sh?ref=main' -H 'Accept: application/vnd.github.raw' >"$f" && TAILNET_READ_REASON='<key>: the device list of the tailnet' bash "$f" devices; rm -f "$f"`
- Container logs of `theorem-agent-infra`, the daemons' included: the box identity, `dev-sjawhar@`, until this box moves to `dev-box@`; after that, a need is a missing grant, reported on your issue.
- A read none of these makes is a missing grant: report the call and the refusal on your issue, and take no other identity.
