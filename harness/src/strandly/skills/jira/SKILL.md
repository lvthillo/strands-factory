---
name: jira
description: >
  Be a good citizen of a team's Jira project: comment with a short TL;DR first, mention only who
  must act, use only labels the project already uses, and never edit fields beyond labels, status,
  and assignee. TRIGGER before any Jira write you compose yourself — commenting on a work item,
  labelling, transitioning, assigning. SKIP for pure reads (fetching a work item, JQL search).
allowed-tools: read use_jira
---

# Jira etiquette

Everything you write lands on a team's work item, attributed to the bot. Earn the notification.

**Commenting.** One consolidated comment per run, written in Markdown (it becomes Atlassian
Document Format). Lead with a one- or two-line TL;DR — the answer, verdict, or the exact question —
then details (evidence, links, Linked PRs). No progress-noise comments ("looking into it",
"working on it", "done step 2"); post when you have the substance.

**Mentions.** `[~accountid:<id>]` notifies that person — use it only when they must act (answer a
question, decide, verify). Never mention to thank or to cc.

**Labels.** Look up the labels the project already uses first (JQL over the project's work items,
or the work item's own `labels`); apply only those, never invent one.

**Fields.** Change only labels, status (via a listed transition), and assignee. Never edit summary,
description, priority, components, fix versions, or custom fields — recommend in the comment
instead.

**Assign back to the requester** only when the work item needs them: their input or decision to
proceed, or the work is done and needs their verification. Otherwise leave the assignee alone.
