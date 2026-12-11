# Jira Cloud is integrated directly, not through GitHub Issues

Teams that track work in Jira Cloud reach the agent from **Work items** through their own ingress and tool, while code and pull requests stay on GitHub. We rejected syncing Jira into GitHub Issues as an intermediary because the synced comment is authored by the sync account, so the GitHub poller could only authorize that account, which would let anyone who can comment in Jira invoke the agent and its write token.

## Considered Options

- **GitHub Issues as intermediary** (Exalate, Unito, or custom sync): no new ingress, but it collapses caller authorization onto the sync account, adds 5–15 min of sync latency on top of the 5-minute mention poll, needs a paid app or custom sync code (GitHub for Atlassian links PRs, it does not sync issues), and keeps a second tracker nobody works in.
- **Direct integration**: a signed Jira admin webhook into an ingress that authorizes the commenter's Atlassian account against the people directory, the same shape as the Slack ingress.
