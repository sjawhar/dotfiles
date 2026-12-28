---
description: Posting to or reading Slack with Legion's tool or Legion's token, from a session that is not one of Legion's own pods
condition:
  - '\bLEGION_SLACK_BOT_TOKEN\b'
  - '"channel"\s*:\s*"[CDG][A-Z0-9]{6,}"'
scope: "tool:bash, tool:eval, tool:slack_post, tool:write(xd://slack_post)"
interruptMode: tool-only
---
# Post and read Slack as Theorem Bot, not as Legion

The Legion Slack app and its token, `LEGION_SLACK_BOT_TOKEN`, serve Legion's own pods only: the controllers and workers in the `legion` namespace (dispatch://INFRA-9191). The `slack_post` tool posts as the Legion app with that token, so do not use it, and do not ask the broker for that token.

Post, read, and send direct messages as Theorem Bot, with the broker secret `THEOREM_BOT_SLACK_TOKEN`:

- Read `skill://posting-to-slack` from the `agent-infra@agent-infra` plugin (the `agent-infra` marketplace, theorem-labs/agent-infra) and follow it. Without the skill, the same text and its poster are in a theorem-labs/agent-infra checkout, at `plugins/agent-infra/skills/posting-to-slack/`.
- Post with its poster, `agent-secrets THEOREM_BOT_SLACK_TOKEN --reason "<why>" -- python3 -I <skill dir>/scripts/slack_post.py --channel <id> [--thread-ts <ts>] < message.txt`. It sends once. After exit 3, the message may already be posted: read the channel before you post again.
- Read a channel or a thread with `conversations.history` or `conversations.replies`, inside the same `agent-secrets THEOREM_BOT_SLACK_TOKEN` run.
- Theorem Bot reads and posts only in the channels people invited it to. A `not_in_channel` refusal means: ask the channel's people to `/invite @Theorem Bot`.
- The Slack MCP tools post as Sami. Do not use them in place of Theorem Bot.
