# Strands Factory

An autonomous maintainer agent that people reach from several surfaces and that works on the code they track in GitHub or Jira Cloud.

## Language

### Scope

**Team**:
The people one **Deployment** serves; they share its memory, schedules, and write scope.
_Avoid_: Tenant, org

**Deployment**:
One installation of the agent with its own bot accounts, credentials, **Managed repositories**, and **Managed projects**; the boundary between **Teams**.
_Avoid_: Instance, environment

**Managed repository**:
A GitHub repository the **Deployment** may write to and answer **Mentions** in.
_Avoid_: Allowed repo

**Managed project**:
A Jira project, by key, whose **Work items** the **Deployment** may write to and answer **Mentions** in; it maps to the set of **Managed repositories** its work lands in.
_Avoid_: Allowed project, Jira space

**Person**:
A row in the **Deployment**'s people directory that links one human's identities on each surface: GitHub login, Slack user id, Atlassian account id.
_Avoid_: User, member, account

### Work

**Work item**:
A Jira Cloud issue the agent is asked to work on, identified by its key (`PROJ-123`).
_Avoid_: Issue, ticket, Jira issue

**GitHub item**:
A GitHub issue, pull request, or discussion the agent is asked to work on.
_Avoid_: Issue (unqualified)

**Mention**:
An @mention of the agent's own account in a comment on a **GitHub item** or a **Work item**; the trigger that starts a run from either tracker.
_Avoid_: Ping, tag

**Linked pull request**:
A pull request opened for a **Work item**, carrying its key in the branch name and title; it keeps its own session and reaches the **Work item** through that key.
_Avoid_: Jira PR
