"""JiraStack: the Jira Cloud ingress, an HTTP API and Lambda that dispatch the agent runtime.

Jira posts signed webhooks (comment created/updated, work item created) to ``POST /jira/events``;
``strandly.ops.lambdas.jira_ingress.handler`` verifies the signature, authorizes the author,
deduplicates and invokes the runtime fire-and-forget. Modelled on SlackStack. See docs/deploy.md.
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from .common import SINGLE_INVOKE_LAMBDA_TIMEOUT_S, Naming, dynamodb_table_arn

_DEFAULT_ASSET = Path(__file__).resolve().parents[1] / "build" / "poller"

EVENTS_PATH = "/jira/events"


class JiraStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        naming: Naming,
        runtime_arn: str,
        jira_secret_arn: str,
        poller_asset: str | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # The Data stack's dedup and people tables by deterministic name (no cross-stack import),
        # as in SlackStack. People is Query-only on the table and its indexes (``by_atlassian``).
        dedup_table = dynamodb.Table.from_table_attributes(
            self,
            "DedupRef",
            table_arn=dynamodb_table_arn(
                naming.dedup_table, region=self.region, account=self.account
            ),
        )
        people_table = dynamodb.Table.from_table_attributes(
            self,
            "PeopleRef",
            table_arn=dynamodb_table_arn(
                naming.people_table, region=self.region, account=self.account
            ),
            grant_index_permissions=True,
        )

        asset_path = Path(poller_asset) if poller_asset else _DEFAULT_ASSET
        if not asset_path.is_dir():
            raise FileNotFoundError(
                f"poller Lambda asset not found at {asset_path}. Build it first:\n"
                "  infra/scripts/build-poller-package.sh --local infra/build/poller\n"
                "or pass -c poller_asset=<dir>."
            )

        log_group = logs.LogGroup(
            self,
            "JiraIngressLogGroup",
            log_group_name=f"/aws/lambda/{naming.jira_function}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # The site, bot account, Managed projects and allow-lists arrive with the profile defaults
        # (app.py's STRANDLY_PROFILE_DEFAULTS); the webhook secret lives in the Jira secret.
        fn = lambda_.Function(
            self,
            "JiraIngressFunction",
            function_name=naming.jira_function,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="strandly.ops.lambdas.jira_ingress.handler.lambda_handler",
            code=lambda_.Code.from_asset(str(asset_path)),
            # Same reasoning as SlackStack: one worst-case cold InvokeAgentRuntime + margin; Jira's
            # redeliveries of the same webhook identifier hit the dedup row.
            timeout=Duration.seconds(SINGLE_INVOKE_LAMBDA_TIMEOUT_S),
            memory_size=256,
            environment={
                "STRANDLY_RUNTIME_ARN": runtime_arn,
                "STRANDLY_JIRA_SECRETS_ARN": jira_secret_arn,
                "STRANDLY_DEDUP_TABLE": dedup_table.table_name,
                "STRANDLY_PEOPLE_TABLE": people_table.table_name,
                "STRANDLY_METRICS_NAMESPACE": naming.metrics_namespace,
            },
            log_group=log_group,
        )

        # Least privilege: RW the dedup table (DeleteItem for intent rollback), Query the people
        # directory, invoke the one runtime (+ its sessions), read ONLY the Jira secret — never the
        # config secret holding the agent's tokens.
        dedup_table.grant(fn, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem")
        people_table.grant(fn, "dynamodb:Query")
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[runtime_arn, f"{runtime_arn}/*"],
            )
        )
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"], resources=[jira_secret_arn]
            )
        )

        # One POST route, no authorizer: Jira signs the body and the handler verifies it.
        http_api = apigw.HttpApi(self, "JiraEventsApi")
        http_api.add_routes(
            path=EVENTS_PATH,
            methods=[apigw.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("JiraIngressIntegration", fn),
        )

        # Register this as the Jira webhook URL.
        CfnOutput(self, "EventsUrl", value=f"{http_api.api_endpoint}{EVENTS_PATH}")
        CfnOutput(self, "JiraIngressFunctionArn", value=fn.function_arn)
