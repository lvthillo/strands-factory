"""Jira ingress — the push-based Jira Cloud trigger for the deployed runtime.

API Gateway (HTTP API) → this Lambda: verify the webhook signature, keep only mentions of the
agent in Managed projects, authorize the author, dedup the delivery, and dispatch the deployed
AgentCore runtime fire-and-forget. Part of the ``ops`` **strands-free zone** (stdlib + boto3 only —
CI-enforced by ``tests/harness/ops/test_import_hygiene.py``).
"""
