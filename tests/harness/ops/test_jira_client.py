"""The shared Jira Cloud client: site pinning, retries, ADF, mentions and JQL scoping."""

from __future__ import annotations

import pytest

from fake_jira import CLOUD_ID, HOST
from strandly.ops.jira import (
    JiraClient,
    JiraError,
    JiraSite,
    adf_to_text,
    markdown_to_adf,
    mentioned_account_ids,
    scope_jql,
)

SITE = JiraSite(HOST, CLOUD_ID)
BOT = "712020:00000000-0000-0000-0000-00000000b07"


def client(sleeps: list[float] | None = None) -> JiraClient:
    return JiraClient(SITE, "tok", sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_requests_go_to_the_site_gateway_with_bearer_auth(fake_jira):
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1", {"key": "PAY-1", "fields": {"project": {"key": "PAY"}}})
    assert client().issue_project_key("pay-1") == "PAY"
    [req] = fake_jira.requests
    assert req.url.startswith(f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3/issue/PAY-1")
    assert req.headers["Authorization"] == "Bearer tok"
    assert req.params == {"fields": ["project"]}


@pytest.mark.parametrize(
    "path", ["https://evil.example/rest/api/3/myself", "/rest/../x", "/rest/api/3/myself?x=1", "/wiki/x"]
)
def test_only_bare_rest_paths_are_sent(fake_jira, path):
    with pytest.raises(ValueError):
        client().request("GET", path)
    assert fake_jira.requests == []


def test_429_waits_for_retry_after_then_succeeds(fake_jira):
    fake_jira.on("GET", "/rest/api/3/myself", None, status=429, headers={"Retry-After": "7"})
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT})
    sleeps: list[float] = []
    assert client(sleeps).myself() == {"accountId": BOT}
    assert sleeps == [7.0]
    assert len(fake_jira.requests) == 2


def test_retry_after_is_capped_and_attempts_bounded(fake_jira):
    fake_jira.on("GET", "/rest/api/3/myself", None, status=429, headers={"Retry-After": "9999"})
    sleeps: list[float] = []
    with pytest.raises(JiraError) as err:
        client(sleeps).myself()
    assert err.value.status == 429
    assert sleeps == [60.0, 60.0, 60.0]


def test_error_status_raises_with_jira_message(fake_jira):
    fake_jira.on("GET", "/rest/api/3/issue/PAY-9", {"errorMessages": ["Issue does not exist"]}, status=404)
    with pytest.raises(JiraError, match="Issue does not exist"):
        client().get_issue("PAY-9")


def test_comments_are_read_across_pages(fake_jira):
    first = [{"id": str(n)} for n in range(100)]
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/comment", {"comments": first, "total": 101})
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1/comment", {"comments": [{"id": "100"}], "total": 101})
    assert len(client().get_comments("PAY-1")) == 101
    assert [r.params["startAt"] for r in fake_jira.requests] == [["0"], ["100"]]


def test_browse_urls_only_on_this_site():
    assert SITE.browse_url("pay-12") == f"https://{HOST}/browse/PAY-12"
    assert SITE.issue_key_from_url(f"https://{HOST}/browse/pay-12?focusedCommentId=3") == "PAY-12"
    for url in (
        "https://other.atlassian.net/browse/PAY-12",
        f"http://{HOST}/browse/PAY-12",
        f"https://{HOST}.evil.example/browse/PAY-12",
        f"https://{HOST}/browse/PAY-12/extra",
        f"https://user@{HOST}/browse/PAY-12",
    ):
        assert SITE.issue_key_from_url(url) is None


def test_site_rejects_non_cloud_hosts():
    with pytest.raises(ValueError):
        JiraSite("jira.example.com", CLOUD_ID)
    with pytest.raises(ValueError):
        JiraSite(HOST, "not-a-uuid")


def test_mentions_in_adf_and_wiki_text():
    doc = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "mention", "attrs": {"id": BOT, "text": "@Bot"}},
        {"type": "text", "text": " please look"},
    ]}]}
    assert mentioned_account_ids(doc) == (BOT,)
    assert mentioned_account_ids(f"hey [~accountid:{BOT}] and [~accountid:{BOT}]") == (BOT,)
    assert mentioned_account_ids("no mention @Bot") == ()


def test_markdown_becomes_adf():
    doc = markdown_to_adf(
        f"# Done\n\nHi [~accountid:{BOT}], see **PR** [#4](https://github.com/o/r/pull/4).\n\n"
        "- one\n- two\n  - nested\n\n1. first\n\n```python\nprint(1)\n```\n\n> quoted\n\n---"
    )
    kinds = [b["type"] for b in doc["content"]]
    assert kinds == ["heading", "paragraph", "bulletList", "orderedList", "codeBlock", "blockquote", "rule"]
    para = doc["content"][1]["content"]
    assert {"type": "mention", "attrs": {"id": BOT}} in para
    assert {"type": "text", "text": "PR", "marks": [{"type": "strong"}]} in para
    assert {"type": "text", "text": "#4", "marks": [{"type": "link", "attrs": {"href": "https://github.com/o/r/pull/4"}}]} in para
    nested = doc["content"][2]["content"][1]["content"]
    assert nested[1]["type"] == "bulletList"
    assert doc["content"][4] == {"type": "codeBlock", "attrs": {"language": "python"}, "content": [{"type": "text", "text": "print(1)"}]}


def test_adf_reads_back_as_text():
    doc = markdown_to_adf(f"## Title\n\nCall [~accountid:{BOT}] about `x`.\n\n- a\n- b")
    text = adf_to_text(doc)
    assert "## Title" in text
    assert f"[~accountid:{BOT}]" in text
    assert "`x`" in text
    assert "- a\n- b" in text
    assert adf_to_text("wiki *text*") == "wiki *text*"


def test_scope_jql_confines_queries():
    assert scope_jql("status = Open ORDER BY created DESC", ["pay", "OPS"]) == (
        'project in ("OPS", "PAY") AND (status = Open) ORDER BY created DESC'
    )
    assert scope_jql("", ["PAY"]) == 'project in ("PAY")'
    assert scope_jql('summary ~ "a ) OR (b"', ["PAY"]).endswith('AND (summary ~ "a ) OR (b")')
    for escape in ("x) OR (project = OTHER", "(x", 'summary ~ "open'):
        with pytest.raises(ValueError):
            scope_jql(escape, ["PAY"])
    with pytest.raises(ValueError):
        scope_jql("x", [])


def test_quotes_and_headings_stay_valid_adf_and_lose_no_text():
    doc = markdown_to_adf("> # Repro\n> steps\n> > nested reply\n> ---\n\n## Fix for C#")
    quote, heading = doc["content"]
    assert quote["type"] == "blockquote"
    assert {b["type"] for b in quote["content"]} <= {"paragraph", "bulletList", "orderedList", "codeBlock"}
    text = adf_to_text(quote)
    for piece in ("Repro", "steps", "nested reply", "---"):
        assert piece in text
    assert heading["content"] == [{"type": "text", "text": "Fix for C#"}]


def test_scope_jql_refuses_escapes_outside_strings():
    with pytest.raises(ValueError):
        scope_jql('summary ~ a\\" ) OR project = SECRET OR ( summary ~ "b', ["PAY"])
