"""Jira Cloud infrastructure: ingress gating and least privilege, the write cap, the Jira audit."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.audit_stack import AuditStack  # noqa: E402
from stacks.common import Naming  # noqa: E402
from stacks.data_stack import DataStack  # noqa: E402
from stacks.jira_stack import JiraStack  # noqa: E402
from stacks.runtime_iam_stack import RuntimeIamStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_RUNTIME = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/example_agent_preview_agent-x"
_JIRA_SECRET = "arn:aws:secretsmanager:us-west-2:111111111111:secret:example/jira-AbCdEf"
_CONFIG_SECRET = "arn:aws:secretsmanager:us-west-2:111111111111:secret:example/config-AbCdEf"
_WRITES = "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-jirawrites"


def _statements(t: Template) -> list[dict[str, Any]]:
    return [
        st
        for policy in t.find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def _listify(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _render(value: Any) -> str:
    """A resource (string or CFN intrinsic) as comparable text."""
    return value if isinstance(value, str) else json.dumps(value)


@pytest.fixture(scope="module")
def asset(tmp_path_factory: pytest.TempPathFactory) -> str:
    path = tmp_path_factory.mktemp("poller")
    (path / "index.py").write_text("")
    return str(path)


def test_people_table_has_the_sparse_atlassian_index_and_the_write_cap_table_exists():
    t = Template.from_stack(DataStack(cdk.App(), "Data", naming=_NAMING, env=_ENV))
    (people,) = t.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": _NAMING.people_table}}
    ).values()
    indexes = {g["IndexName"]: g for g in people["Properties"]["GlobalSecondaryIndexes"]}
    assert indexes["by_atlassian"]["KeySchema"] == [
        {"AttributeName": "atlassian_account_id", "KeyType": "HASH"}
    ]

    (writes,) = t.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": "example-agent-preview-jirawrites"}}
    ).values()
    props = writes["Properties"]
    assert props["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert props["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}
    assert props["BillingMode"] == "PAY_PER_REQUEST"


def test_runtime_may_only_append_to_and_count_the_write_cap_table():
    stack = RuntimeIamStack(
        cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["exec"],
        jira_write_table=_NAMING.jira_write_table, env=_ENV,
    )
    grants = [
        st for st in _statements(Template.from_stack(stack))
        if any("jirawrites" in _render(r) for r in _listify(st["Resource"]))
    ]
    assert len(grants) == 1
    assert sorted(_listify(grants[0]["Action"])) == ["dynamodb:PutItem", "dynamodb:Query"]
    assert _listify(grants[0]["Resource"]) == [_WRITES]


def test_jira_ingress_role_is_least_privilege(asset):
    stack = JiraStack(
        cdk.App(), "Jira", naming=_NAMING, runtime_arn=_RUNTIME,
        jira_secret_arn=_JIRA_SECRET, poller_asset=asset, env=_ENV,
    )
    t = Template.from_stack(stack)
    t.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": "POST /jira/events"})
    (fn,) = t.find_resources("AWS::Lambda::Function").values()
    assert fn["Properties"]["Handler"] == "strandly.ops.lambdas.jira_ingress.handler.lambda_handler"
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["STRANDLY_JIRA_SECRETS_ARN"] == _JIRA_SECRET
    assert "STRANDLY_SECRETS_ARN" not in env

    by_action: dict[str, list[str]] = {}
    for st in _statements(t):
        assert st["Effect"] == "Allow"
        for action in _listify(st["Action"]):
            by_action.setdefault(action, []).extend(_render(r) for r in _listify(st["Resource"]))
    assert all("*" != r for rs in by_action.values() for r in rs)
    assert by_action["secretsmanager:GetSecretValue"] == [_JIRA_SECRET]
    assert by_action["bedrock-agentcore:InvokeAgentRuntime"] == [_RUNTIME, f"{_RUNTIME}/*"]
    dynamo = {a: rs for a, rs in by_action.items() if a.startswith("dynamodb:")}
    assert set(dynamo) == {
        "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query"
    }
    for action in ("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"):
        assert all("table/example-agent-preview-dedup" in r for r in dynamo[action])
    # People is read-only: Query on the table and its indexes, nothing else touches it.
    assert all("table/example-agent-preview-people" in r for r in dynamo["dynamodb:Query"])
    assert not any(a.startswith(("dynamodb:*", "secretsmanager:*")) for a in by_action)


def _audit(asset: str, *, jira: bool) -> Template:
    return Template.from_stack(AuditStack(
        cdk.App(), "Audit", naming=_NAMING, secret_arn=_CONFIG_SECRET,
        poller_asset=asset, jira=jira, schedule_enabled=False, env=_ENV,
    ))


def test_jira_audit_runs_every_six_hours_only_with_jira(asset):
    without = _audit(asset, jira=False)
    assert "jira" not in json.dumps(without.to_json()).lower()

    t = _audit(asset, jira=True)
    fns = {
        f["Properties"]["Handler"]: f for f in t.find_resources("AWS::Lambda::Function").values()
    }
    jira_fn = fns["strandly.ops.lambdas.jira_audit.handler.lambda_handler"]
    env = jira_fn["Properties"]["Environment"]["Variables"]
    assert env["STRANDLY_SECRETS_ARN"] == _CONFIG_SECRET
    assert "STRANDLY_AUDIT_SNS_TOPIC_ARN" in env
    schedules = t.find_resources(
        "AWS::Scheduler::Schedule", {"Properties": {"Name": _NAMING.jira_audit_function}}
    )
    (schedule,) = schedules.values()
    assert schedule["Properties"]["ScheduleExpression"] == "rate(6 hours)"
    assert schedule["Properties"]["State"] == "DISABLED"  # respects schedule_enabled
    t.resource_count_is("AWS::SNS::Topic", 1)


def _synth(tmp_path: Path, asset: str, **extra: str) -> list[str]:
    app = Path(__file__).resolve().parents[2] / "infra" / "app.py"
    context = {
        "name": "example-agent", "env": "preview", "account": "111111111111",
        "region": "us-west-2", "with_kb": "false", "sandbox_bedrock_grants": "false",
        "secret_arn": _CONFIG_SECRET, "runtime_arn": _RUNTIME, "poller_asset": asset, **extra,
    }
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "STRANDLY_"))}
    environment.update({"AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                        "AWS_EC2_METADATA_DISABLED": "true", "CDK_OUTDIR": str(tmp_path),
                        "CDK_CONTEXT_JSON": json.dumps(context),
                        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1"})
    subprocess.run([sys.executable, str(app)], cwd=app.parent, env=environment, check=True)
    return [p.name for p in tmp_path.glob("*.template.json")]


def test_app_deploys_jira_only_with_its_secret(tmp_path, asset):
    plain = _synth(tmp_path / "plain", asset)
    assert not [n for n in plain if "-Jira-" in n]
    audit = (tmp_path / "plain" / "Example-agent-Audit-preview.template.json").read_text()
    assert "jira_audit" not in audit

    jira = _synth(tmp_path / "jira", asset, jira_secret_arn=_JIRA_SECRET)
    assert "Example-agent-Jira-preview.template.json" in jira
    audit = (tmp_path / "jira" / "Example-agent-Audit-preview.template.json").read_text()
    assert "jira_audit" in audit
