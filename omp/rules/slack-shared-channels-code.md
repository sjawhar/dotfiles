---
description: Sending a Slack direct message to a person in Sami's name from bash or eval code
condition:
  - '(mcp__slack_|mcp-slack\s+|slack\.)(slack_)?(send_message|send_message_draft|schedule_message)\b(\s+\W{0,6}|[^|;&]{0,400}channel[-_]id\W{0,12})[UD][A-Z0-9]{8,}\b'
scope: "tool:bash, tool:eval"
interruptMode: tool-only
---
# Post in a shared channel, not a direct message

The Slack tools post as Sami, and a channel id that starts with `U` or `D` is a direct message to one person. Write to people in shared channels, so the whole team can see the request and its answer.

- Post in the project's channel, or the channel the topic already lives in, in a thread when one exists. Mention the person there.
- Send a direct message only when Sami has said yes to that message, because a direct message speaks for him privately and nobody else can see what was asked.
- To ask a person for a review or a reply on Dispatch, comment on the document or issue and mention them; that reaches them without Slack.
