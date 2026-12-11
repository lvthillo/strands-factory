# Jira access goes through a repo-owned `use_jira` tool, not the Rovo MCP server

The agent reads and writes **Work items** through `use_jira`, a tool in this repo built like `use_github`. Each call fixes the host to the deployment's site, checks the target against the managed projects, allows only listed operations, converts Markdown to ADF, and counts writes against a daily cap. We chose this over Atlassian's hosted Rovo MCP server because we can't control how its tools pick their targets, so the allow-list would need a wrapper around every MCP tool anyway. Rovo MCP also needs an org admin to enable API-token access, and some of its tools use up Rovo credits.

## Considered Options

- **Rovo MCP server** (`mcp.atlassian.com`, service-account API key): no tool code to write, but the per-call write guardrail would live outside the tool and could break silently when Atlassian changes the tool surface.
