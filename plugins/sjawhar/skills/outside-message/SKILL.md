---
name: outside-message
description: "Use when text goes to someone outside Theorem: a GitHub issue or pull-request comment an outside person reads, an email, another company's Slack, a release note, an enrollment reply, a bug report, a disclosure. Also before asking Sami to approve it. Not for Sami, agents or Theorem staff."
---

# A message to someone outside Theorem

**Check the pull request's base repository.** Opening a pull request for authorized work in a repository Sami owns is part of the work, public or private. Do not ask for separate permission to open it. Keep public leak checks and branch protection. A pull request into someone else's upstream is still outside contact even if its head is on Sami's fork.

Sami approves outside contact by default. Public visibility alone does not make a message outside contact. A reply to a contributor is outside contact if that contributor is outside Theorem, even on a repository we own.

A narrower decision of his, where one exists, is recorded in the project's AGENTS.md or goals document with the ask that made it; do not assume one without that record. `opening-a-pr` covers upstream pull requests.

## Oh My Pi

Messages to Oh My Pi (`can1357/oh-my-pi`), on our pull requests and on contributors', need neither his approval nor the two steps below. The public leak check still runs, since these comments are public. A fresh cut by a session that did not write the text is recommended, not a gate.

The pi-envoy plugin's own `outside-message` skill states this exception only generically ("a project the operator has excluded by name"); the project name lives here on purpose.

## Goes without his approval

Skip a new ask only for an approved template in a flow we control: a pull request or maintainer comment for an enrolled project, or an enrollment thank-you or review-start note to someone who enrolled.
Change only the names, links and numbers the template expects, and complete both steps below.
Check the owning stream's enrollment record; a prior friendly reply does not establish enrollment.

## Waits for him

For outside contact, any one of these requires approval, except as specified above for Oh My Pi:

- First contact or contribution to a project we do not run that has not enrolled.
- No approved template, a departure from it, or doubt about whether the exception applies.
- A promise, deadline, disclosure or other statement that commits Sami or represents his position.
- A program that posts to outsiders, including Oh My Pi: have Sami review its fixed text and model prompt before it posts, after checking both for promises nobody approved.

Send no second pull request to an unenrolled project until Sami sees the first one's reception, even if nobody replied.
Record a decision to exempt a project's captured routines in the owning stream's enrollment record.

## The two steps

1. Research the reader, then write in their conventions.
   - On a repository, read its contributing guide, issue and pull-request templates and code of conduct; its last ten issues or pull requests and how the maintainers write there; and what was already discussed about your subject. Use their pull-request template for a pull request and their issue template for an issue, and match the thread for a reply.
   - Off a repository (an email, a Slack message to another company, a release note, a disclosure), read every earlier message between Theorem and this reader; the page where they say how to contact them (a security policy, `SECURITY.md`, a contact page, disclosure rules); and how they write (release notes, blog, their messages in the thread). An email answers the email it replies to; a first contact says in one line who is writing and why.
   - Where the stream that owns the relationship keeps form rules (in its project's `AGENTS.md`, `.claude/skills/` or brief), those rules decide how the message reads, over the writing skills below. Send a change to the form there, not into this skill.
   - Run `asd-ste100`, `ce-noslop` and `plain-words` over the text. Avoid "we" (Sami's preference): name Theorem or the tool, or write the sentence with no actor.
2. A fresh reviewer cuts it. A session that did not write the message (the `astra` agent, or an Opus model where it is unavailable) gets the draft, the recipient's last message and, for text in Sami's name or on his behalf, the "Never write" list of `speaking-as-sami`, and nothing else. It removes everything the reader does not need to understand the core message, and rewrites each "Never write" form. Use its version. A reviewer that reads only to approve has not done this step.

The text he approves, or that goes out, is the text the reviewer cut, byte for byte. Any edit after the cut, even one line of fact, goes back through step 1 and a new review.

## Ask for approval

Give the reader and what they already know, the channel and sending account, the exact text, what the reviewer removed (or that they removed nothing), and what changes if Sami declines.
Link research, not a substitute for the message.
Send only the approved text.

For public text, run `public-leak-check.sh check-public-text -- <file>` (or `-` for standard input), whether or not it needs an ask.

## What this skill does not cover

- How the text reads: `plain-words` for empty verb phrases, `speaking-as-sami` for text in Sami's name.
- A message to another agent or to Sami: write it plainly and send it; no approval step.
- Sami's personal admin (sellers, vendors, couriers, taskers, family) in the omp `personal` profile: `contacting` holds its identity and approval rules.
