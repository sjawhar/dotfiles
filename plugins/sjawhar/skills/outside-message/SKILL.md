---
name: outside-message
description: "Use when text goes to someone outside the company: a GitHub issue or pull-request comment an outside person reads, an email, another company's Slack, a release note, an enrollment reply, a bug report, a disclosure. Also before asking Sami to approve it. Not for Sami, agents or the company's staff."
---

# A message to someone outside the company

**Check the pull request's base repository.** Opening a pull request for authorized work in a repository Sami owns is part of the work, public or private. Do not ask for separate permission to open it. Keep branch protection. A pull request into someone else's upstream is still outside contact even if its head is on Sami's fork.

**A push to our own pull request is not outside contact.** Push a commit to a pull request we already opened, in any repository, without an ask, when the push leaves its title and description unchanged. A new comment on it, or a new title or description, is a message, and the rest of this skill covers it.

Sami approves outside contact by default. Public visibility alone does not make a message outside contact. A reply to a contributor is outside contact if that contributor is outside the company, even on a repository we own.

A narrower decision of his, where one exists, is recorded in the project's AGENTS.md or goals document with the ask that made it; do not assume one without that record. `opening-a-pr` covers upstream pull requests.

## Oh My Pi

Messages to Oh My Pi (`can1357/oh-my-pi`), on our pull requests and on contributors', need neither his approval nor the two steps below. A fresh cut by a session that did not write the text is recommended, not a gate.

## Goes without his approval

Complete both steps below, and skip the ask, for:

- **A repository where we already have pull requests of our own**: our pull requests there, their descriptions, and our comments on them.
  `gh pr list --repo <owner>/<repo> --author <account> --state all` lists ours, where `<account>` is the login they come from, usually `sjawhar`; one whose state is not `CLOSED` makes the repository count.
  While our only pull request there is still open and no maintainer has answered it, the next one waits for Sami.
- **An approved template in a flow we control**: a pull request or maintainer comment for a project the owning stream's enrollment record lists, or an enrollment thank-you or review-start note to someone who enrolled.
  Change only the names, links and numbers the template expects.

A maintainer's friendly reply is never the evidence: the pull-request history or the enrollment record is.

## Waits for him

For outside contact, any one of these requires approval, except as specified above for Oh My Pi:

- First contact or contribution to a project we do not run, where no pull request of ours counts (above) and no enrollment record lists it.
- No approved template, a departure from it, or doubt about whether an exception applies, for anything the section above does not cover. A bug report, a new issue, or a comment on someone else's issue waits, in any repository.
- A promise, deadline, disclosure or other statement that commits Sami or represents his position.
- A program that posts to outsiders, including Oh My Pi: have Sami review its fixed text and model prompt before it posts, after checking both for promises nobody approved.

Record a decision to exempt a project's captured routines in the owning stream's enrollment record.

## The two steps

1. Research the reader, then write in their conventions.
   - On a repository, read its contributing guide, issue and pull-request templates and code of conduct; its last ten issues or pull requests and how the maintainers write there; and what was already discussed about your subject. Use their pull-request template for a pull request and their issue template for an issue, and match the thread for a reply.
   - Off a repository (an email, a Slack message to another company, a release note, a disclosure), read every earlier message between the company and this reader; the page where they say how to contact them (a security policy, `SECURITY.md`, a contact page, disclosure rules); and how they write (release notes, blog, their messages in the thread). An email answers the email it replies to; a first contact says in one line who is writing and why.
   - Where the stream that owns the relationship keeps form rules (in its project's `AGENTS.md`, `.claude/skills/` or brief), those rules decide how the message reads, over the writing skills below. Send a change to the form there, not into this skill.
   - Run `asd-ste100`, `ce-noslop` and `plain-words` over the text. Avoid "we" (Sami's preference): name the company or the tool, or write the sentence with no actor.
2. A fresh reviewer cuts it. A session that did not write the message (the `astra` agent, or an Opus model where it is unavailable) gets the draft, the recipient's last message and, for text in Sami's name or on his behalf, the "Never write" list of `speaking-as-sami`, and nothing else. It removes everything the reader does not need to understand the core message, and rewrites each "Never write" form. Use its version. A reviewer that reads only to approve has not done this step.

The text he approves, or that goes out, is the text the reviewer cut, byte for byte. Any edit after the cut, even one line of fact, goes back through step 1 and a new review.

## Ask for approval

Give the reader and what they already know, the channel and sending account, the exact text, what the reviewer removed (or that they removed nothing), and what changes if Sami declines.
Keep the ask to those parts, a line or two each besides the text; put anything more in the linked research.
Link research, not a substitute for the message.
Send only the approved text.

## What this skill does not cover

- How the text reads: `plain-words` for empty verb phrases, `speaking-as-sami` for text in Sami's name.
- A message to another agent or to Sami: write it plainly and send it; no approval step.
- Sami's personal admin (sellers, vendors, couriers, taskers, family) in the omp `personal` profile: `contacting` holds its identity and approval rules.
