"""Jira audit Lambda: permission drift, token expiry and failed checks all alarm; clean passes don't."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fake_jira import CLOUD_ID, HOST
from strandly.core.config import Config
from strandly.ops.lambdas.jira_audit.handler import run_audit

TOPIC = "arn:aws:sns:us-east-1:123456789012:audit"
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
PERMS = "/rest/api/3/permissions/project"


class FakeSNS:
    def __init__(self) -> None:
        self.published: list[dict] = []

    def publish(self, **kwargs) -> None:
        self.published.append(kwargs)


def _config(**extra: str) -> Config:
    values = {
        "STRANDLY_JIRA_HOST": HOST,
        "STRANDLY_JIRA_CLOUD_ID": CLOUD_ID,
        "STRANDLY_JIRA_TOKEN": "tok",
        "STRANDLY_JIRA_MANAGED_PROJECTS": json.dumps({"PAY": ["o/r"]}),
        "STRANDLY_ALLOWED_OWNERS": "o",
        "STRANDLY_MANAGED_REPOSITORIES": "o/r",
        "STRANDLY_AUDIT_SNS_TOPIC_ARN": TOPIC,
        "STRANDLY_JIRA_TOKEN_EXPIRES": "2027-06-01",
    }
    values.update(extra)
    return Config(values=values)


def _grant(fake_jira, by_permission: dict[str, list[str]]) -> None:
    def answer(request):
        [perm] = request.json["permissions"]
        return 200, {"projects": [{"key": k} for k in by_permission.get(perm, [])]}

    fake_jira.on("POST", PERMS, handler=answer)


def _message(sns: FakeSNS) -> dict:
    [published] = sns.published
    assert published["TopicArn"] == TOPIC
    return json.loads(published["Message"])


def test_write_permission_outside_managed_projects_alarms(fake_jira):
    _grant(fake_jira, {"ADD_COMMENTS": ["PAY", "HR"], "CREATE_ISSUES": ["HR"], "EDIT_ISSUES": ["PAY"]})
    sns = FakeSNS()
    summary = run_audit(_config(), now=NOW, sns=sns)
    assert summary["status"] == "alarm"
    assert _message(sns)["unmanaged_permissions"] == {"HR": ["ADD_COMMENTS", "CREATE_ISSUES"]}
    # Each permission is queried alone: the endpoint answers projects where ALL listed ones hold.
    assert sorted(r.json["permissions"][0] for r in fake_jira.calls("POST", PERMS)) == sorted(
        ["ADD_COMMENTS", "EDIT_ISSUES", "TRANSITION_ISSUES", "CREATE_ISSUES"]
    )


def test_only_managed_projects_is_clean(fake_jira):
    _grant(fake_jira, {p: ["PAY"] for p in ("ADD_COMMENTS", "EDIT_ISSUES", "TRANSITION_ISSUES", "CREATE_ISSUES")})
    sns = FakeSNS()
    assert run_audit(_config(), now=NOW, sns=sns)["status"] == "ok"
    assert sns.published == []


def test_token_expiring_within_30_days_alarms(fake_jira):
    _grant(fake_jira, {})
    sns = FakeSNS()
    run_audit(_config(STRANDLY_JIRA_TOKEN_EXPIRES="2027-01-10"), now=NOW, sns=sns)  # 30 days
    assert "2027-01-10" in _message(sns)["findings"][0]


def test_token_expiring_in_31_days_is_clean(fake_jira):
    _grant(fake_jira, {})
    sns = FakeSNS()
    assert run_audit(_config(STRANDLY_JIRA_TOKEN_EXPIRES="2027-01-11"), now=NOW, sns=sns)["status"] == "ok"
    assert sns.published == []


def test_expired_or_unreadable_expiry_alarms_but_unset_does_not(fake_jira):
    _grant(fake_jira, {})
    for raw, alarms in (("2026-12-01", True), ("next spring", True), ("", False)):
        sns = FakeSNS()
        run_audit(_config(STRANDLY_JIRA_TOKEN_EXPIRES=raw), now=NOW, sns=sns)
        assert bool(sns.published) is alarms, raw


def test_jira_api_failure_alarms(fake_jira):
    fake_jira.on("POST", PERMS, {"errorMessages": ["boom"]}, status=500)
    sns = FakeSNS()
    summary = run_audit(_config(), now=NOW, sns=sns)
    assert summary["status"] == "alarm"
    assert "could not run" in _message(sns)["findings"][0]


def test_disabled_is_a_noop(fake_jira):
    sns = FakeSNS()
    assert run_audit(_config(STRANDLY_JIRA_TOKEN=""), now=NOW, sns=sns) == {"status": "disabled"}
    assert sns.published == [] and fake_jira.requests == []
