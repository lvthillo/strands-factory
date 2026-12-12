"""Out-of-band Jira audit: can the bot's token write outside the Managed projects, and when does it expire?

``use_jira`` scopes every write to the Managed projects in-band, which cannot see a token granted
broader project permissions than the deployment needs. This scheduled Lambda asks Jira which
projects the token may write to (one query per write permission, because the permissions endpoint
answers projects where ALL listed permissions hold) and publishes any project outside the Managed
projects to the audit SNS topic. It also alarms when the token's recorded expiry is near, past, or
unreadable. A Jira error is itself a finding: a check that could not run must not pass silently.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

from strandly.ops.jira import JiraClient, JiraError
from strandly.ops.lambdas import configure_logging

if TYPE_CHECKING:
    from strandly.core.config import Config

logger = logging.getLogger(__name__)

WRITE_PERMISSIONS = ("ADD_COMMENTS", "EDIT_ISSUES", "TRANSITION_ISSUES", "CREATE_ISSUES")
EXPIRY_WARNING_DAYS = 30


def check_permissions(client: JiraClient, managed: set[str]) -> dict[str, list[str]]:
    """Projects outside ``managed`` -> the write permissions the token holds there."""
    drift: dict[str, list[str]] = {}
    for permission in WRITE_PERMISSIONS:
        for key in client.permitted_projects([permission]):
            if key not in managed:
                drift.setdefault(key, []).append(permission)
    return dict(sorted(drift.items()))


def check_expiry(raw: str | None, today: date) -> str | None:
    """A finding when the token expires within :data:`EXPIRY_WARNING_DAYS`, has expired, or is unreadable."""
    if not raw or not raw.strip():
        logger.warning("jira-audit: STRANDLY_JIRA_TOKEN_EXPIRES is unset; token expiry is not tracked")
        return None
    try:
        expires = date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return f"STRANDLY_JIRA_TOKEN_EXPIRES is not an ISO date: {raw!r}"
    days = (expires - today).days
    if days < 0:
        return f"the Jira token expired on {expires.isoformat()}"
    if days <= EXPIRY_WARNING_DAYS:
        return f"the Jira token expires on {expires.isoformat()} ({days} day(s) left)"
    return None


def run_audit(
    config: Config | None = None, *, now: datetime | None = None, sns: Any = None
) -> dict[str, Any]:
    """One audit pass; publishes every finding in one SNS message and returns the summary."""
    if config is None:
        from strandly.core.config import Config

        config = Config.load()
    settings = config.jira
    if not settings.enabled or settings.site is None:
        logger.info("jira-audit: disabled (no Jira site or token)")
        return {"status": "disabled"}

    today = (now or datetime.now(timezone.utc)).date()
    findings: list[str] = []
    drift: dict[str, list[str]] = {}
    try:
        client = JiraClient(settings.site, settings.token)
        drift = check_permissions(client, set(settings.managed_projects))
    except (JiraError, OSError) as e:
        findings.append(f"the permission check could not run: {e}")
    for key, permissions in drift.items():
        findings.append(f"the token can write to {key}, which is not a Managed project: {', '.join(permissions)}")
    expiry = check_expiry(settings.token_expires, today)
    if expiry:
        findings.append(expiry)

    summary: dict[str, Any] = {
        "status": "ok" if not findings else "alarm",
        "site": settings.site.host,
        "managed_projects": sorted(settings.managed_projects),
        "unmanaged_permissions": drift,
        "findings": findings,
        "notified": False,
    }
    if findings:
        logger.warning("jira-audit: %d finding(s): %s", len(findings), findings)
        summary["notified"] = _notify(summary, config.audit.sns_topic_arn, config.audit.region, sns)
    else:
        logger.info("jira-audit: clean (%s)", settings.site.host)
    return summary


def _notify(summary: dict[str, Any], topic_arn: str | None, region: str | None, sns: Any) -> bool:
    """Publish the summary; a failed publish is logged, never raised (the warning log still fires)."""
    if not topic_arn:
        logger.warning("jira-audit: no STRANDLY_AUDIT_SNS_TOPIC_ARN; findings are only logged")
        return False
    subject = f"\u26a0 strandly jira-audit: {len(summary['findings'])} finding(s)"
    try:
        if sns is None:
            import boto3

            sns = boto3.client("sns", region_name=region) if region else boto3.client("sns")
        sns.publish(TopicArn=topic_arn, Subject=subject[:100], Message=json.dumps(summary, indent=2))
        return True
    except Exception as e:  # noqa: BLE001 — notification is best-effort; the finding is logged above
        logger.warning("jira-audit: SNS publish failed: %s", e)
        return False


def lambda_handler(event: Any = None, context: Any = None) -> dict[str, Any]:  # noqa: ARG001
    """AWS Lambda entrypoint (every 6 hours)."""
    configure_logging()
    return run_audit()
