# One deployment per team

Teams are kept apart by running a separate **Deployment** for each one, not by restricting writes per run inside a shared deployment. **Managed repositories**, **Managed projects**, team memory, schedules, the people directory and the bot credentials are all deployment-wide. Within a deployment, any authorized caller can have the agent write anywhere in that scope. Separate deployments isolate all of this with no code changes. A shared deployment would need per-run write scoping in `use_github` and `use_jira`, a git credential per team in the sandbox, and memory, schedules and the portal split by team.

## Consequences

- Each team operates its own stack and its own Atlassian service account. The service account gets project roles only on that team's **Managed projects**, so Jira itself refuses writes elsewhere.
