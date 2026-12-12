"""``strandly people add/edit --atlassian``: an email resolves to one account id; only the id is stored."""

from __future__ import annotations

import json
import sys
import types

import pytest

from fake_jira import CLOUD_ID, HOST
from strandly.serve.cli.main import main

SEARCH = "/rest/api/3/user/search"
ACCOUNT = "557058:f3b1a9c2-1111-2222-3333-444455556666"


class _Ddb:
    def __init__(self):
        self.rows: dict = {}

    def put_item(self, TableName, Item):
        self.rows[Item["person_id"]["S"]] = Item

    def get_item(self, TableName, Key, ConsistentRead=False):
        row = self.rows.get(Key["person_id"]["S"])
        return {"Item": row} if row else {}

    def scan(self, **kw):
        return {"Items": list(self.rows.values())}

    def query(self, **kw):
        attr = kw["ExpressionAttributeNames"]["#k"]
        value = kw["ExpressionAttributeValues"][":v"]["S"]
        return {"Items": [r for r in self.rows.values() if r.get(attr, {}).get("S") == value]}


@pytest.fixture
def ddb(monkeypatch, tmp_path):
    table = _Ddb()
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda svc, region_name=None: table))
    monkeypatch.chdir(tmp_path)  # no stray .env feeds Config.load()
    monkeypatch.delenv("STRANDLY_SECRETS_ARN", raising=False)
    monkeypatch.delenv("STRANDLY_PROFILE", raising=False)
    monkeypatch.setenv("STRANDLY_PEOPLE_TABLE", "strandly-dev-people")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    return table


@pytest.fixture
def jira_env(monkeypatch):
    monkeypatch.setenv("STRANDLY_JIRA_HOST", HOST)
    monkeypatch.setenv("STRANDLY_JIRA_CLOUD_ID", CLOUD_ID)
    monkeypatch.setenv("STRANDLY_JIRA_TOKEN", "tok")


def test_email_resolves_to_the_single_account_and_only_the_id_is_stored(ddb, jira_env, fake_jira, capsys):
    fake_jira.on("GET", SEARCH, [
        {"accountId": ACCOUNT, "emailAddress": "Ada@Example.com", "displayName": "Ada"},
        {"accountId": "557058:other", "emailAddress": "ada.l@example.com", "displayName": "Ada L"},
    ])
    assert main(["people", "add", "ada", "--name", "Ada", "--atlassian", "ada@example.com"]) == 0
    item = ddb.rows["ada"]
    assert item["atlassian_account_id"] == {"S": ACCOUNT}
    assert "example.com" not in json.dumps(item).lower()
    assert [r.params["query"] for r in fake_jira.calls("GET", SEARCH)] == [["ada@example.com"]]
    assert json.loads(capsys.readouterr().out)["atlassian_account_id"] == ACCOUNT


def test_hidden_email_single_result_resolves(ddb, jira_env, fake_jira):
    fake_jira.on("GET", SEARCH, [{"accountId": ACCOUNT, "displayName": "Ada"}])
    assert main(["people", "edit", "ada", "--atlassian", "ada@example.com"]) == 0
    assert ddb.rows["ada"]["atlassian_account_id"] == {"S": ACCOUNT}


@pytest.mark.parametrize("users, wording", [
    ([], "no Atlassian account"),
    ([{"accountId": ACCOUNT}, {"accountId": "557058:twin"}], "2 Atlassian accounts"),
])
def test_unknown_or_ambiguous_email_is_refused(ddb, jira_env, fake_jira, capsys, users, wording):
    fake_jira.on("GET", SEARCH, users)
    assert main(["people", "add", "ada", "--github", "ada", "--atlassian", "ada@example.com"]) == 1
    err = capsys.readouterr().err
    assert wording in err and "paste the account id" in err
    assert ddb.rows == {}


def test_email_without_jira_configured_is_refused(ddb, fake_jira, capsys):
    assert main(["people", "add", "ada", "--github", "ada", "--atlassian", "ada@example.com"]) == 1
    assert "Jira configured" in capsys.readouterr().err
    assert ddb.rows == {} and fake_jira.requests == []


def test_pasted_account_id_is_stored_as_given_without_a_lookup(ddb, fake_jira):
    assert main(["people", "add", "ada", "--atlassian", ACCOUNT]) == 0
    assert ddb.rows["ada"]["atlassian_account_id"] == {"S": ACCOUNT}
    assert fake_jira.requests == []


def test_edit_without_atlassian_clears_it_like_other_identities(ddb):
    assert main(["people", "add", "ada", "--github", "ada", "--atlassian", ACCOUNT]) == 0
    assert main(["people", "edit", "ada", "--github", "ada"]) == 0
    assert "atlassian_account_id" not in ddb.rows["ada"]
