"""``use_jira``: every guardrail, driven through the tool against the fake Jira (Seam 1).

What a consumer sees: the requests Jira received (or that none were sent), the ADF it was sent,
and the tool's refusals.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from fake_jira import BOT_ACCOUNT_ID, CLOUD_ID, HOST, adf
from strandly.core.config import JiraSettings
from strandly.ops.jira import JIRA_GATEWAY, JiraSite
from strandly.tools import jira_cap
from strandly.tools.jira import make_use_jira

REQUESTER = "712020:aaaaaaaa-0000-0000-0000-000000000001"
OTHER = "712020:bbbbbbbb-0000-0000-0000-000000000002"


@pytest.fixture(autouse=True)
def _fresh_local_cap():
    jira_cap.reset_local_writes()
    yield
    jira_cap.reset_local_writes()


def _settings(**overrides: Any) -> JiraSettings:
    values: dict[str, Any] = {
        "site": JiraSite(HOST, CLOUD_ID),
        "token": "jira-token",
        "account_id": BOT_ACCOUNT_ID,
        "managed_projects": {"PAY": ("acme/pay",), "OPS": ("acme/ops", "acme/infra")},
    }
    values.update(overrides)
    return JiraSettings(**values)


def _tool(**overrides: Any):
    dynamodb = overrides.pop("dynamodb", None)
    return make_use_jira(_settings(**overrides), dynamodb=dynamodb)


def _in_project(fake, key: str, project: str) -> None:
    fake.on("GET", f"/rest/api/3/issue/{key}", {"key": key, "fields": {"project": {"key": project}}})


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def _json(result: dict[str, Any]) -> Any:
    assert result["status"] == "success", _text(result)
    return json.loads(_text(result))


# ---- host pinning and reads ----------------------------------------------------------------------


def test_get_issue_reads_the_item_comments_links_and_transitions_on_the_own_site(fake_jira):
    fake_jira.on(
        "GET",
        "/rest/api/3/issue/PAY-1",
        {
            "key": "PAY-1",
            "fields": {
                "project": {"key": "PAY"},
                "summary": "Rounding is off",
                "status": {"name": "To Do"},
                "description": adf("Totals round down."),
                "labels": ["bug"],
                "issuelinks": [
                    {"type": {"name": "Blocks", "outward": "blocks"},
                     "outwardIssue": {"key": "OPS-7", "fields": {"summary": "Deploy", "status": {"name": "Done"}}}},
                    {"type": {"name": "Relates", "inward": "relates to"},
                     "inwardIssue": {"key": "SEC-3", "fields": {"summary": "secret plan"}}},
                ],
            },
        },
    )
    fake_jira.on(
        "GET",
        "/rest/api/3/issue/PAY-1/comment",
        {"total": 2, "comments": [
            {"id": "10", "author": {"accountId": REQUESTER, "displayName": "Ann"}, "body": adf("first")},
            {"id": "11", "author": {"accountId": OTHER, "displayName": "Bob"}, "body": adf("actually, do X")},
        ]},
    )
    fake_jira.on(
        "GET", "/rest/api/3/issue/PAY-1/transitions", {"transitions": [{"id": "21", "name": "Start", "to": {"name": "In Progress"}}]}
    )

    out = _json(_tool()(action="get_issue", issue_key="pay-1"))

    assert out["summary"] == "Rounding is off" and out["description"] == "Totals round down."
    assert [c["body"] for c in out["comments"]] == ["first", "actually, do X"]
    # A linked work item in an unmanaged project is not read into the answer.
    assert [link["key"] for link in out["links"]] == ["OPS-7"]
    assert out["transitions"] == [{"id": "21", "name": "Start", "to": "In Progress"}]
    assert out["url"] == f"https://{HOST}/browse/PAY-1"
    assert all(r.url.startswith(f"{JIRA_GATEWAY}/{CLOUD_ID}/rest/") for r in fake_jira.requests)
    assert all(r.headers["Authorization"] == "Bearer jira-token" for r in fake_jira.requests)


def test_get_issue_refuses_an_item_jira_places_outside_the_managed_projects(fake_jira):
    # The key says PAY, but the item was moved: Jira's answer decides.
    _in_project(fake_jira, "PAY-9", "SEC")

    result = _tool()(action="get_issue", issue_key="PAY-9")

    assert result["status"] == "error" and "not in a managed project" in _text(result)
    assert [r.path for r in fake_jira.requests] == ["/rest/api/3/issue/PAY-9"]


def test_search_runs_scoped_jql_and_drops_items_outside_the_managed_projects(fake_jira):
    fake_jira.on(
        "POST",
        "/rest/api/3/search/jql",
        {"issues": [
            {"key": "PAY-1", "fields": {"project": {"key": "PAY"}, "summary": "a"}},
            {"key": "SEC-1", "fields": {"project": {"key": "SEC"}, "summary": "leak"}},
        ]},
    )

    out = _json(_tool()(action="search", jql="text ~ \"rounding\" ORDER BY created DESC"))

    [search] = fake_jira.calls("POST", "/rest/api/3/search/jql")
    assert search.json["jql"] == 'project in ("OPS", "PAY") AND (text ~ "rounding") ORDER BY created DESC'
    assert [i["key"] for i in out["issues"]] == ["PAY-1"]


def test_search_refuses_jql_that_could_escape_the_project_filter(fake_jira):
    result = _tool()(action="search", jql="summary ~ x) OR (project = SEC")

    assert result["status"] == "error"
    assert fake_jira.requests == []


def test_list_labels_counts_the_labels_a_managed_project_uses(fake_jira):
    fake_jira.on(
        "POST",
        "/rest/api/3/search/jql",
        {"issues": [
            {"key": "PAY-1", "fields": {"project": {"key": "PAY"}, "labels": ["bug", "ui"]}},
            {"key": "PAY-2", "fields": {"project": {"key": "PAY"}, "labels": ["bug"]}},
        ]},
    )

    out = _json(_tool()(action="list_labels", project="pay"))

    assert out["labels"] == [{"label": "bug", "count": 2}, {"label": "ui", "count": 1}]
    assert fake_jira.requests[0].json["jql"].startswith('project in ("PAY") AND (labels is not EMPTY)')
    assert _tool()(action="list_labels", project="SEC")["status"] == "error"


# ---- writes ------------------------------------------------------------------------------------------


def test_add_comment_sends_markdown_as_adf_with_mention_nodes(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("POST", "/rest/api/3/issue/PAY-1/comment", {"id": "100"}, status=201)

    out = _json(_tool()(action="add_comment", issue_key="PAY-1", body=f"[~accountid:{REQUESTER}] Done:\n\n- **fixed** rounding"))

    [post] = fake_jira.writes
    doc = post.json["body"]
    assert doc["type"] == "doc"
    first, bullets = doc["content"]
    assert first["content"][0] == {"type": "mention", "attrs": {"id": REQUESTER}}
    assert bullets["type"] == "bulletList"
    assert out["commentId"] == "100"


@pytest.mark.parametrize(
    ("action", "args"),
    [
        ("add_comment", {"body": "hi"}),
        ("edit_labels", {"add_labels": ["bug"]}),
        ("transition", {"transition": "Done"}),
        ("assign", {"account_id": REQUESTER}),
        ("edit_comment", {"comment_id": "5", "body": "x"}),
    ],
)
def test_every_write_to_an_unmanaged_work_item_is_refused_before_it_is_sent(fake_jira, action, args):
    _in_project(fake_jira, "OPS-1", "SEC")  # the item now lives in an unmanaged project

    result = _tool()(action=action, issue_key="OPS-1", **args)

    assert result["status"] == "error" and "not in a managed project" in _text(result)
    assert fake_jira.writes == []


def test_a_write_whose_target_cannot_be_resolved_is_refused(fake_jira):
    # No route: the fake answers 404 for the project lookup.
    result = _tool()(action="add_comment", issue_key="PAY-404", body="hi")

    assert result["status"] == "error" and "could not resolve the project" in _text(result)
    assert fake_jira.writes == []


@pytest.mark.parametrize(
    "action", ["delete_issue", "delete_comment", "edit_issue", "update_project", "request", "", "GET"]
)
def test_operations_not_on_the_list_are_refused_and_nothing_is_sent(fake_jira, action):
    result = _tool()(action=action, issue_key="PAY-1", body="x")

    assert result["status"] == "error" and "Unsupported Jira action" in _text(result)
    assert fake_jira.requests == []


def test_no_managed_projects_means_every_call_is_refused(fake_jira):
    tool = _tool(managed_projects={})

    for action in ("get_issue", "search", "add_comment", "create_issue"):
        assert tool(action=action, issue_key="PAY-1", jql="x", body="b", summary="s", project="PAY")["status"] == "error"
    assert fake_jira.requests == []


def test_edit_comment_refuses_a_comment_someone_else_wrote(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/comment/7", {"id": "7", "author": {"accountId": OTHER}})

    result = _tool()(action="edit_comment", issue_key="PAY-1", comment_id="7", body="rewritten")

    assert result["status"] == "error" and "your own comments" in _text(result)
    assert fake_jira.writes == []


def test_edit_comment_updates_the_bots_own_comment_resolving_the_bot_from_the_token(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/comment/8", {"id": "8", "author": {"accountId": BOT_ACCOUNT_ID}})
    fake_jira.on("PUT", "/rest/api/3/issue/PAY-1/comment/8", {"id": "8"})

    result = _tool(account_id="")(action="edit_comment", issue_key="PAY-1", comment_id="8", body="corrected")

    assert result["status"] == "success", _text(result)
    [put] = fake_jira.writes
    assert put.method == "PUT" and put.json["body"]["type"] == "doc"


def test_edit_labels_adds_and_removes_and_refuses_a_malformed_label(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("PUT", "/rest/api/3/issue/PAY-1", None, status=204)

    assert _tool()(action="edit_labels", issue_key="PAY-1", add_labels=["two words"])["status"] == "error"
    _json(_tool()(action="edit_labels", issue_key="PAY-1", add_labels=["bug"], remove_labels=["triage"]))

    [put] = fake_jira.writes
    assert put.json == {"update": {"labels": [{"add": "bug"}, {"remove": "triage"}]}}


def test_transition_resolves_a_target_status_name_to_its_transition_id(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/transitions", {"transitions": [
        {"id": "11", "name": "Start work", "to": {"name": "In Progress"}},
        {"id": "31", "name": "Close", "to": {"name": "Done"}},
    ]})
    fake_jira.on("POST", "/rest/api/3/issue/PAY-1/transitions", None, status=204)

    _json(_tool()(action="transition", issue_key="PAY-1", transition="in progress"))
    unknown = _tool()(action="transition", issue_key="PAY-1", transition="Shipped")

    [post] = fake_jira.writes
    assert post.json == {"transition": {"id": "11"}}
    assert unknown["status"] == "error" and "Close" in _text(unknown)


def test_assign_and_unassign(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    fake_jira.on("PUT", "/rest/api/3/issue/PAY-1/assignee", None, status=204)

    _json(_tool()(action="assign", issue_key="PAY-1", account_id=REQUESTER))
    _json(_tool()(action="assign", issue_key="PAY-1", account_id="none"))
    assert _tool()(action="assign", issue_key="PAY-1", account_id="ann@example.com")["status"] == "error"

    assert [w.json for w in fake_jira.writes] == [{"accountId": REQUESTER}, {"accountId": None}]


def test_create_issue_only_in_a_managed_project(fake_jira):
    fake_jira.on("POST", "/rest/api/3/issue", {"key": "PAY-50"}, status=201)

    refused = _tool()(action="create_issue", project="SEC", summary="Follow-up")
    out = _json(_tool()(action="create_issue", project="PAY", summary="Follow-up", body="Details **here**", add_labels=["bug"]))

    assert refused["status"] == "error"
    [create] = fake_jira.writes
    fields = create.json["fields"]
    assert fields["project"] == {"key": "PAY"} and fields["issuetype"] == {"name": "Task"}
    assert fields["description"]["type"] == "doc" and fields["labels"] == ["bug"]
    assert out["key"] == "PAY-50"


def test_create_sub_task_needs_a_managed_parent(fake_jira):
    _in_project(fake_jira, "PAY-1", "PAY")
    _in_project(fake_jira, "OPS-2", "SEC")
    fake_jira.on("POST", "/rest/api/3/issue", {"key": "PAY-51"}, status=201)

    refused = _tool()(action="create_issue", parent="OPS-2", summary="Split")
    _json(_tool()(action="create_issue", parent="PAY-1", summary="Split"))

    assert refused["status"] == "error"
    [create] = fake_jira.writes
    assert create.json["fields"]["parent"] == {"key": "PAY-1"}
    assert create.json["fields"]["project"] == {"key": "PAY"}
    assert create.json["fields"]["issuetype"] == {"name": "Sub-task"}


# ---- the write cap -------------------------------------------------------------------------------


def _commentable(fake) -> None:
    _in_project(fake, "PAY-1", "PAY")
    fake.on("POST", "/rest/api/3/issue/PAY-1/comment", {"id": "1"}, status=201)


def test_the_in_process_cap_refuses_writes_past_the_limit_without_sending_them(fake_jira):
    _commentable(fake_jira)
    tool = _tool(throttle_limit=2)

    results = [tool(action="add_comment", issue_key="PAY-1", body=f"n{i}") for i in range(3)]

    assert [r["status"] for r in results] == ["success", "success", "error"]
    assert "write cap reached" in _text(results[2])
    assert len(fake_jira.writes) == 2
    # Reads are never capped.
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/transitions", {"transitions": []})
    assert tool(action="get_transitions", issue_key="PAY-1")["status"] == "success"


def test_a_disabled_cap_never_refuses(fake_jira):
    _commentable(fake_jira)
    tool = _tool(throttle_limit=1, throttle_enabled=False)

    assert all(tool(action="add_comment", issue_key="PAY-1", body="x")["status"] == "success" for _ in range(3))


class FakeDynamo:
    """A DynamoDB client holding the write-cap rows; ``query`` honours the key condition."""

    def __init__(self, rows: list[str] | None = None, fail: bool = False) -> None:
        self.items: list[dict[str, Any]] = [
            {"pk": {"S": "writes"}, "sk": {"S": sk}, "expires_at": {"N": "0"}} for sk in rows or []
        ]
        self.fail = fail
        self.racer: bool | None = None
        self.queries: list[dict[str, Any]] = []

    def query(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("AccessDenied")
        self.queries.append(kwargs)
        assert kwargs["Select"] == "COUNT" and kwargs["TableName"] == "jira-writes"
        values = kwargs["ExpressionAttributeValues"]
        since, own = values[":since"]["S"], values[":own"]["S"]
        return {"Count": sum(1 for i in self.items if i["pk"]["S"] == "writes" and since <= i["sk"]["S"] <= own)}

    def put_item(self, *, TableName: str, Item: dict[str, Any]) -> dict[str, Any]:  # noqa: N803
        assert TableName == "jira-writes"
        if self.racer is not None:
            # Another run records its write between this run's put and its count, ranked first.
            self.items.append({**Item, "sk": {"S": Item["sk"]["S"].replace("#", "#0", 1)[:-1]}})
            self.racer = None
        self.items.append(Item)
        return {}


def test_the_dynamodb_cap_counts_the_last_24_hours_and_records_each_write(fake_jira):
    _commentable(fake_jira)
    dynamo = FakeDynamo(rows=["2000-01-01T00:00:00.000000Z#old"])  # outside the window
    tool = _tool(throttle_limit=2, write_table="jira-writes", dynamodb=lambda: dynamo)

    results = [tool(action="add_comment", issue_key="PAY-1", body="x") for _ in range(3)]

    assert [r["status"] for r in results] == ["success", "success", "error"]
    assert len(fake_jira.writes) == 2
    new_rows = dynamo.items[1:]
    assert len(new_rows) == 3  # the refused write is recorded too: the cap errs on fewer writes
    for row in new_rows:
        assert row["pk"] == {"S": "writes"}
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z#[0-9a-f]{32}", row["sk"]["S"])
        assert int(row["expires_at"]["N"]) > 0


def test_concurrent_writes_cannot_share_the_last_free_slot(fake_jira):
    _commentable(fake_jira)
    dynamo = FakeDynamo()
    dynamo.racer = True  # a concurrent run takes the only slot while this write is being counted
    tool = _tool(throttle_limit=1, write_table="jira-writes", dynamodb=lambda: dynamo)

    result = tool(action="add_comment", issue_key="PAY-1", body="x")

    assert result["status"] == "error" and "cap reached" in _text(result)
    assert fake_jira.writes == []


def test_the_dynamodb_cap_fails_closed_when_the_table_errors(fake_jira):
    _commentable(fake_jira)
    tool = _tool(write_table="jira-writes", dynamodb=lambda: FakeDynamo(fail=True))

    result = tool(action="add_comment", issue_key="PAY-1", body="x")

    assert result["status"] == "error" and "unavailable" in _text(result)
    assert fake_jira.writes == []
