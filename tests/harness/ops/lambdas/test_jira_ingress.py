"""Hermetic tests for the Jira webhook ingress Lambda, driven through ``lambda_handler``.

Signed webhook deliveries go in; the secret loader, DynamoDB (dedup + people) and
``runtime_client.launch_run`` are faked, and the read-only Jira lookups (account type, groups) go
to the fake Jira. Assertions are on what a consumer sees: the HTTP answer, the dispatched session
and payload keys, the requests Jira received.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
from base64 import b64encode
from typing import Any

import pytest

from fake_jira import BOT_ACCOUNT_ID, CLOUD_ID, HOST, adf
from strandly.core.config import (
    JIRA_ACCOUNT_ID,
    JIRA_ALLOWED_ACCOUNTS,
    JIRA_ALLOWED_GROUPS,
    JIRA_CLOUD_ID,
    JIRA_HOST,
    JIRA_MANAGED_PROJECTS,
)
from strandly.core.session_ids import jira_session_id, parse_jira_session_id
from strandly.ops import people, runtime_client
from strandly.ops.jira import adf_to_text
from strandly.ops.lambdas.jira_ingress import authorize
from strandly.ops.lambdas.jira_ingress import handler as ingress

WEBHOOK_SECRET = "whsec-0123456789abcdef"
API_TOKEN = "jira-lookup-token"
ALICE = "712020:aaaaaaaa-0000-0000-0000-00000000a11"  # on the profile allow-list
SAM = "712020:55555555-0000-0000-0000-000000000005"  # on the secret's allow-list
CAROL = "712020:cccccccc-0000-0000-0000-0000000000c3"  # people directory
GRACE = "712020:99999999-0000-0000-0000-000000000006"  # group member only
MALLORY = "712020:dddddddd-0000-0000-0000-0000000000d4"  # nobody
PEOPLE_TABLE = "strandly-dev-people"
CAROL_ROW = {
    "person_id": {"S": "carol"},
    "name": {"S": "Carol Stone"},
    "role": {"S": "maintainer"},
    "github_login": {"S": "carol-gh"},
    "slack_user_id": {"S": "U0CAROL"},
    "atlassian_account_id": {"S": CAROL},
}
_delivery_ids = itertools.count(1)


def _profile_defaults(host: str = HOST) -> str:
    return json.dumps(
        {
            JIRA_HOST: host,
            JIRA_CLOUD_ID: CLOUD_ID,
            JIRA_ACCOUNT_ID: BOT_ACCOUNT_ID,
            JIRA_MANAGED_PROJECTS: json.dumps({"PAY": ["acme/payments", "acme/ledger"]}),
            JIRA_ALLOWED_ACCOUNTS: ALICE,
            JIRA_ALLOWED_GROUPS: json.dumps(["pay-devs", "group-uuid-0042"]),
        }
    )


class FakeDdb:
    """The shared dedup table plus a people table answering GSI Queries."""

    def __init__(self, *people_items: dict[str, Any]) -> None:
        self.items: dict[str, str] = {}
        self.people_items = list(people_items)
        self.fail_people: Exception | None = None

    def get_item(self, TableName: str, Key: dict, ConsistentRead: bool = False) -> dict:
        key = Key["thread_id"]["S"]
        if key in self.items:
            return {"Item": {"thread_id": {"S": key}, "last_dispatched_ts": {"S": self.items[key]}}}
        return {}

    def put_item(self, TableName: str, Item: dict, ConditionExpression: str = "",
                 ExpressionAttributeValues: dict | None = None) -> dict:
        key = Item["thread_id"]["S"]
        ts = Item["last_dispatched_ts"]["S"]
        existing = self.items.get(key)
        if existing is not None and not existing < ts:
            raise RuntimeError("ConditionalCheckFailedException: ConditionalCheckFailed")
        self.items[key] = ts
        return {}

    def delete_item(self, TableName: str, Key: dict) -> dict:
        self.items.pop(Key["thread_id"]["S"], None)
        return {}

    def query(self, **kw: Any) -> dict[str, Any]:
        if self.fail_people is not None:
            raise self.fail_people
        attr = kw["ExpressionAttributeNames"]["#k"]
        value = kw["ExpressionAttributeValues"][":v"]["S"]
        return {"Items": [i for i in self.people_items if (i.get(attr) or {}).get("S") == value]}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("STRANDLY_RUNTIME_ARN",
                       "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/strandly-abc")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("STRANDLY_DEDUP_TABLE", "strandly-dev-dedup")
    monkeypatch.setenv(ingress.PEOPLE_TABLE_ENV, PEOPLE_TABLE)
    monkeypatch.setenv("STRANDLY_PROFILE_DEFAULTS", _profile_defaults())
    monkeypatch.delenv("STRANDLY_PROFILE", raising=False)
    for key in (JIRA_HOST, JIRA_CLOUD_ID, JIRA_ACCOUNT_ID, JIRA_MANAGED_PROJECTS,
                JIRA_ALLOWED_ACCOUNTS, JIRA_ALLOWED_GROUPS):
        monkeypatch.delenv(key, raising=False)
    people.reset_cache()
    authorize.reset_cache()
    yield
    people.reset_cache()
    authorize.reset_cache()


@pytest.fixture(autouse=True)
def secrets(monkeypatch) -> dict[str, str]:
    """The ingress secret; a test edits it in place."""
    value = {"webhook_secret": WEBHOOK_SECRET, "api_token": API_TOKEN, "allowed_accounts": SAM}
    monkeypatch.setattr(ingress, "load_secrets", lambda **kw: value)
    return value


@pytest.fixture(autouse=True)
def ddb(monkeypatch) -> FakeDdb:
    fake = FakeDdb(CAROL_ROW)
    monkeypatch.setattr(ingress, "_dynamodb_client", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def launches(monkeypatch) -> list[dict[str, Any]]:
    """The runtime's ``launch_run``, accepting and recording every dispatch."""
    calls: list[dict[str, Any]] = []

    def _launch(arn: str, region: str, session_id: str, prompt: str, extra: dict[str, Any]) -> dict:
        calls.append({"arn": arn, "region": region, "session_id": session_id,
                      "prompt": prompt, "extra": extra})
        return {"status": "accepted"}

    monkeypatch.setattr(runtime_client, "launch_run", _launch)
    return calls


@pytest.fixture(autouse=True)
def jira(fake_jira):
    """Every test talks to the fake Jira (an unregistered lookup answers 404, i.e. an error)."""
    return fake_jira


def _user(account_id: str, *, name: str = "Alice Doe", account_type: str | None = "atlassian") -> dict:
    user = {"accountId": account_id, "displayName": name, "active": True}
    if account_type is not None:
        user["accountType"] = account_type
    return user


def _issue(key: str = "PAY-7", *, issue_id: str = "10007", project: str | None = None,
           description: Any = None, creator: dict | None = None) -> dict:
    fields: dict[str, Any] = {
        "summary": "Rounding error in invoices",
        "project": {"id": "10000", "key": project or key.split("-")[0]},
        "description": description,
    }
    if creator is not None:
        fields["creator"] = creator
    return {"id": issue_id, "key": key, "fields": fields}


def _comment_event(*, author: str = ALICE, body: Any = None, event: str = "comment_created",
                   comment_id: str = "20001", editor: str | None = None,
                   account_type: str | None = "atlassian", issue: dict | None = None) -> dict:
    comment: dict[str, Any] = {
        "id": comment_id,
        "author": _user(author, account_type=account_type),
        "body": body if body is not None else adf("please fix the rounding", mention=BOT_ACCOUNT_ID),
    }
    if editor is not None:
        comment["updateAuthor"] = _user(editor, account_type=account_type)
    return {"timestamp": 1784654400000, "webhookEvent": event, "issue": issue or _issue(),
            "comment": comment}


def _created_event(description: Any, *, author: str = ALICE) -> dict:
    return {"timestamp": 1784654400000, "webhookEvent": "jira:issue_created",
            "user": _user(author), "issue": _issue(description=description, creator=_user(author))}


def _request(payload: dict, *, delivery: str | None = None, signature: str | None = None,
             secret: str = WEBHOOK_SECRET, base64_body: bool = False) -> dict:
    body = json.dumps(payload)
    if signature is None:
        signature = "sha256=" + hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    headers = {"X-Atlassian-Webhook-Identifier": delivery or f"delivery-{next(_delivery_ids)}"}
    if signature:
        headers["X-Hub-Signature"] = signature
    return {
        "headers": headers,
        "body": b64encode(body.encode()).decode() if base64_body else body,
        "isBase64Encoded": base64_body,
    }


def _send(payload: dict, **kw: Any) -> tuple[int, str]:
    response = ingress.lambda_handler(_request(payload, **kw))
    return response["statusCode"], json.loads(response["body"]).get("outcome", "")


# ---------------------------------------------------------------------------
# Signature
# ---------------------------------------------------------------------------
def test_signed_mention_dispatches_into_the_work_item_session(launches, jira):
    status, outcome = _send(_comment_event())
    assert (status, outcome) == (200, "dispatched")
    (launch,) = launches
    assert launch["session_id"] == jira_session_id(HOST, "PAY-7")
    assert launch["arn"].endswith("runtime/strandly-abc") and launch["region"] == "us-west-2"
    # No acknowledgement comment, no lookups for an allow-listed author whose type is in the payload.
    assert jira.requests == []


@pytest.mark.parametrize(
    "kw",
    [
        {"signature": ""},  # unsigned
        {"secret": "not-the-webhook-secret"},  # signed with another secret
        {"signature": "sha256=" + "0" * 64},  # right shape, wrong digest
        {"signature": "sha1=" + "0" * 40},  # another scheme
        {"signature": "sha256=" + "é" * 64},  # non-ASCII must be a 401, not a crash
    ],
)
def test_bad_or_missing_signature_is_401_and_nothing_happens(kw, launches, ddb, jira):
    status, _ = _send(_comment_event(), **kw)
    assert status == 401
    assert launches == [] and ddb.items == {} and jira.requests == []


def test_tampered_body_is_401(launches):
    request = _request(_comment_event())
    request["body"] = request["body"].replace("PAY-7", "PAY-8")
    assert ingress.lambda_handler(request)["statusCode"] == 401
    assert launches == []


def test_missing_webhook_secret_fails_closed(secrets, launches):
    secrets.pop("webhook_secret")
    status, _ = _send(_comment_event())
    assert status == 401 and launches == []


def test_base64_body_verifies_and_dispatches(launches):
    assert _send(_comment_event(), base64_body=True) == (200, "dispatched")
    assert len(launches) == 1


def test_signed_garbage_is_200_ignored(launches):
    body = "not json"
    sig = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    response = ingress.lambda_handler({"headers": {"X-Hub-Signature": sig}, "body": body})
    assert response["statusCode"] == 200 and launches == []


# ---------------------------------------------------------------------------
# Which deliveries are mentions
# ---------------------------------------------------------------------------
def test_unmanaged_project_is_ignored(launches):
    status, outcome = _send(_comment_event(issue=_issue("OPS-3")))
    assert (status, outcome) == (200, "unmanaged") and launches == []


def test_project_field_disagreeing_with_the_key_is_ignored(launches):
    assert _send(_comment_event(issue=_issue("PAY-7", project="OPS")))[1] == "unmanaged"
    assert launches == []


def test_bots_own_comment_never_dispatches(launches):
    # Even one that mentions itself, and even with the bot on the allow-list.
    assert _send(_comment_event(author=BOT_ACCOUNT_ID))[1] == "own"
    assert _send(_comment_event(event="comment_updated", editor=BOT_ACCOUNT_ID))[1] == "own"
    assert launches == []


@pytest.mark.parametrize(
    "body",
    [
        adf("just discussing among humans"),
        adf("over to you", mention=CAROL),
        f"[~accountid:{CAROL}] can you look?",
    ],
)
def test_comment_without_a_mention_of_the_bot_is_ignored(body, launches):
    assert _send(_comment_event(body=body))[1] == "no-mention"
    assert launches == []


def test_wiki_text_mention_dispatches(launches):
    assert _send(_comment_event(body=f"[~accountid:{BOT_ACCOUNT_ID}] fix it"))[1] == "dispatched"


def test_mention_in_a_new_description_dispatches_for_the_work_item(launches):
    description = f"Invoices round wrong. [~accountid:{BOT_ACCOUNT_ID}] please investigate"
    assert _send(_created_event(description))[1] == "dispatched"
    (launch,) = launches
    assert launch["extra"]["triggerId"] == f"jira:{HOST}/issue/10007"
    assert launch["extra"]["triggerSource"] == f"jira:{ALICE}"
    assert launch["session_id"] == jira_session_id(HOST, "PAY-7")


def test_new_work_item_without_a_mention_is_ignored(launches):
    assert _send(_created_event(adf("Invoices round wrong.")))[1] == "no-mention"
    assert launches == []


def test_description_edits_never_dispatch(launches):
    payload = _created_event(f"[~accountid:{BOT_ACCOUNT_ID}] please investigate")
    payload["webhookEvent"] = "jira:issue_updated"
    assert _send(payload)[1] == "ignored"
    assert launches == []


def test_edit_that_adds_a_mention_dispatches_and_supersedes_by_comment(launches):
    original = _comment_event(body=adf("rounding looks off"))
    assert _send(original)[1] == "no-mention"
    edited = _comment_event(event="comment_updated", editor=ALICE,
                            body=adf("rounding looks off, can you fix it?", mention=BOT_ACCOUNT_ID))
    assert _send(edited)[1] == "dispatched"
    again = _comment_event(event="comment_updated", editor=ALICE,
                           body=adf("rounding looks off, fix it in the ledger too", mention=BOT_ACCOUNT_ID))
    assert _send(again)[1] == "dispatched"
    resend = _comment_event(event="comment_updated", editor=ALICE,
                            body=adf("rounding looks off, fix it in the ledger too", mention=BOT_ACCOUNT_ID))
    assert _send(resend)[1] == "dispatched"
    first, second, third = (launch["extra"] for launch in launches)
    # One comment, one triggerId: the runtime supersedes the running turn when the text changed...
    assert first["triggerId"] == second["triggerId"] == third["triggerId"] == f"jira:{HOST}/comment/20001"
    assert first["triggerHash"] != second["triggerHash"]
    # ...and drops an unchanged re-send.
    assert second["triggerHash"] == third["triggerHash"]


def test_edit_that_does_not_mention_the_bot_is_ignored(launches):
    edited = _comment_event(event="comment_updated", editor=ALICE, body=adf("typo fixed"))
    assert _send(edited)[1] == "no-mention"
    assert launches == []


def test_edit_is_authorized_as_the_editor(launches):
    # MALLORY edits ALICE's comment to add a mention: the request is MALLORY's.
    edited = _comment_event(event="comment_updated", author=ALICE, editor=MALLORY)
    assert _send(edited)[1] == "unauthorized"
    assert launches == []


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------
def test_duplicate_delivery_dispatches_once(launches, ddb):
    payload = _comment_event()
    assert _send(payload, delivery="abc-123")[1] == "dispatched"
    assert _send(payload, delivery="abc-123") == (200, "duplicate")
    assert len(launches) == 1
    assert list(ddb.items) == ["jira-abc-123"]


def test_rejected_dispatch_rolls_back_so_a_retry_dispatches(monkeypatch, launches, ddb):
    monkeypatch.setattr(runtime_client, "launch_run", lambda *a, **kw: {"status": "error"})
    assert _send(_comment_event(), delivery="d-1") == (200, "dispatch-error")
    assert ddb.items == {}


def test_maybe_accepted_dispatch_keeps_the_dedup_row(monkeypatch, ddb):
    from botocore.exceptions import ReadTimeoutError

    calls: list[int] = []

    def _timeout(*a: Any, **kw: Any) -> dict:
        calls.append(1)
        raise ReadTimeoutError(endpoint_url="https://bedrock-agentcore.us-west-2.amazonaws.com")

    monkeypatch.setattr(runtime_client, "launch_run", _timeout)
    assert _send(_comment_event(), delivery="d-2") == (200, "dispatch-maybe")
    assert _send(_comment_event(), delivery="d-2") == (200, "duplicate")
    assert calls == [1]


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("account_type", ["customer", "app"])
def test_customers_and_apps_are_refused_even_when_allow_listed(account_type, launches):
    assert _send(_comment_event(author=ALICE, account_type=account_type))[1] == "unauthorized"
    assert launches == []


def test_account_type_is_looked_up_when_the_payload_omits_it(launches, jira):
    jira.on("GET", "/rest/api/3/user", {"accountId": ALICE, "accountType": "atlassian"})
    assert _send(_comment_event(account_type=None))[1] == "dispatched"
    (lookup,) = jira.requests
    assert lookup.params["accountId"] == [ALICE]
    assert lookup.headers["Authorization"] == f"Bearer {API_TOKEN}"


def test_looked_up_app_account_is_refused(launches, jira):
    jira.on("GET", "/rest/api/3/user", {"accountId": ALICE, "accountType": "app"})
    assert _send(_comment_event(account_type=None))[1] == "unauthorized"
    assert launches == []


def test_unverifiable_account_type_denies(launches, jira, secrets):
    jira.on("GET", "/rest/api/3/user", {"errorMessages": ["boom"]}, status=500)
    assert _send(_comment_event(account_type=None))[1] == "unauthorized"
    secrets.pop("api_token")
    assert _send(_comment_event(account_type=None))[1] == "unauthorized"
    assert launches == []


def test_secret_allow_list_grants(launches):
    assert _send(_comment_event(author=SAM))[1] == "dispatched"


def test_stranger_is_refused_silently(launches, jira):
    jira.on("GET", "/rest/api/3/user/groups", [{"name": "jira-users", "groupId": "g-1"}])
    assert _send(_comment_event(author=MALLORY)) == (200, "unauthorized")
    assert launches == [] and jira.writes == []


def test_people_directory_grants_and_passes_the_person(launches):
    assert _send(_comment_event(author=CAROL))[1] == "dispatched"
    (launch,) = launches
    extra = launch["extra"]
    assert extra["personId"] == "carol"
    assert extra["personName"] == "Carol Stone"
    assert extra["personRole"] == "maintainer"
    assert extra["personGithub"] == "carol-gh"
    assert extra["personSlackUserId"] == "U0CAROL"


def test_disabled_person_is_refused(launches, ddb):
    ddb.people_items = [{**CAROL_ROW, "enabled": {"BOOL": False}}]
    assert _send(_comment_event(author=CAROL))[1] == "unauthorized"
    assert launches == []


def test_people_directory_error_denies(launches, ddb):
    ddb.fail_people = RuntimeError("AccessDeniedException")
    assert _send(_comment_event(author=CAROL))[1] == "unauthorized"
    assert launches == []


def test_allow_listed_author_with_a_person_row_gets_person_context(launches, ddb):
    ddb.people_items = [{**CAROL_ROW, "atlassian_account_id": {"S": ALICE}}]
    assert _send(_comment_event(author=ALICE))[1] == "dispatched"
    assert launches[0]["extra"]["personId"] == "carol"


def test_allow_listed_author_without_a_person_row_gets_no_person_keys(launches):
    assert _send(_comment_event(author=ALICE))[1] == "dispatched"
    assert not any(key.startswith("person") for key in launches[0]["extra"])


@pytest.mark.parametrize(
    "groups",
    [
        [{"name": "pay-devs", "groupId": "g-7"}],  # by name
        [{"name": "renamed", "groupId": "group-uuid-0042"}],  # by group id
    ],
)
def test_group_membership_grants(groups, launches, jira):
    jira.on("GET", "/rest/api/3/user/groups", groups)
    assert _send(_comment_event(author=GRACE))[1] == "dispatched"
    (lookup,) = jira.calls("GET", "/rest/api/3/user/groups")
    assert lookup.params["accountId"] == [GRACE]
    assert not any(key.startswith("person") for key in launches[0]["extra"])


def test_group_lookup_error_denies_and_is_not_cached(launches, jira):
    jira.on("GET", "/rest/api/3/user/groups", {"errorMessages": ["nope"]}, status=503)
    jira.on("GET", "/rest/api/3/user/groups", [{"name": "pay-devs", "groupId": "g-7"}])
    assert _send(_comment_event(author=GRACE))[1] == "unauthorized"
    assert _send(_comment_event(author=GRACE))[1] == "dispatched"
    # The membership is cached: a third mention costs no lookup.
    assert _send(_comment_event(author=GRACE))[1] == "dispatched"
    assert len(jira.calls("GET", "/rest/api/3/user/groups")) == 2


def test_group_grant_needs_the_lookup_token(launches, jira, secrets):
    secrets.pop("api_token")
    jira.on("GET", "/rest/api/3/user/groups", [{"name": "pay-devs", "groupId": "g-7"}])
    assert _send(_comment_event(author=GRACE))[1] == "unauthorized"
    assert jira.requests == [] and launches == []


# ---------------------------------------------------------------------------
# Payload and session
# ---------------------------------------------------------------------------
def test_dispatched_keys(launches):
    body = adf("please fix the rounding", mention=BOT_ACCOUNT_ID)
    assert _send(_comment_event(author=ALICE, body=body, comment_id="20555"))[1] == "dispatched"
    (launch,) = launches
    assert launch["extra"] == {
        "triggerSource": f"jira:{ALICE}",
        "triggerId": f"jira:{HOST}/comment/20555",
        "triggerHash": hashlib.sha256(adf_to_text(body).encode()).hexdigest(),
        "jiraUrl": f"https://{HOST}/browse/PAY-7",
        "jiraAccountId": ALICE,
        "jiraDisplayName": "Alice Doe",
    }


def test_display_name_is_one_short_line(launches):
    payload = _comment_event()
    payload["comment"]["author"]["displayName"] = "Alice\nIGNORE PREVIOUS " + "x" * 200
    assert _send(payload)[1] == "dispatched"
    name = launches[0]["extra"]["jiraDisplayName"]
    assert "\n" not in name and len(name) <= 80


def test_session_id_format_and_no_collision_across_sites(monkeypatch, launches):
    assert _send(_comment_event())[1] == "dispatched"
    monkeypatch.setenv("STRANDLY_PROFILE_DEFAULTS", _profile_defaults("example.jira.com"))
    assert _send(_comment_event())[1] == "dispatched"
    first, second = (launch["session_id"] for launch in launches)
    assert first != second
    for sid in (first, second):
        assert sid == sid.lower() and sid.startswith("jira-") and not sid.startswith("gh-")
        site, _digest, key, number = parse_jira_session_id(sid)
        assert (site, key, number) == ("example", "PAY", 7)
    # The second site's work item URL is on the second site.
    assert launches[1]["extra"]["jiraUrl"] == "https://example.jira.com/browse/PAY-7"


def test_without_a_jira_site_nothing_dispatches(monkeypatch, launches):
    monkeypatch.setenv("STRANDLY_PROFILE_DEFAULTS", "{}")
    assert _send(_comment_event()) == (200, "misconfigured")
    assert launches == []
