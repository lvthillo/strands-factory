import pytest
from _home_isolation import _isolated_home  # noqa: F401  (autouse: tmp HOME)

from strandly_mcp import sessions

DEFAULT = "mcp-default"


def test_canonical_scheme():
    assert sessions.canonical_session_id("strands-agents/sdk-python", "pr", 1951) == (
        "gh-strands-agents-sdk-python-b00b0499-pr-1951"
    )
    assert sessions.canonical_session_id("/o/r/", "issue", "7") == "gh-o-r-96458419-issue-7"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_blank_resolves_to_the_default_thread(value):
    assert sessions.resolve_session(value, DEFAULT) == DEFAULT


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/strands-agents/sdk-python/pull/1951", "gh-strands-agents-sdk-python-b00b0499-pr-1951"),
        ("https://github.com/o/r/issues/7", "gh-o-r-96458419-issue-7"),
        ("https://github.com/o/r/discussions/12", "gh-o-r-96458419-disc-12"),
        ("https://github.com/o/r/pull/1951/", "gh-o-r-96458419-pr-1951"),
        ("https://github.com/o/r/pull/1951/files", "gh-o-r-96458419-pr-1951"),
        ("https://github.com/o/r/issues/7#issuecomment-123", "gh-o-r-96458419-issue-7"),
        ("https://github.com/o/r/pull/1951?diff=split#r1", "gh-o-r-96458419-pr-1951"),
        ("https://www.github.com/o/r/pull/1951", "gh-o-r-96458419-pr-1951"),
        ("http://GitHub.com/o/r/pull/1951", "gh-o-r-96458419-pr-1951"),
        ("github.com/o/r/pull/1951", "gh-o-r-96458419-pr-1951"),
        ("  https://github.com/o/r/pull/1951  ", "gh-o-r-96458419-pr-1951"),
        ("https://github.com/Strands-Agents/SDK-Python/pull/1951", "gh-strands-agents-sdk-python-b00b0499-pr-1951"),
        ("https://github.com/acme/labs-tool/issues/12", "gh-acme-labs-tool-7d6b2707-issue-12"),
        ("https://github.com/acme-labs/tool/issues/12", "gh-acme-labs-tool-65ef6050-issue-12"),
    ],
)
def test_github_item_urls_resolve_to_the_canonical_thread(url, expected):
    assert sessions.resolve_session(url, DEFAULT) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r",
        "https://github.com/o/r/commits/abc",
        "https://github.com/o/r/pull/",
        "https://github.com/o/r/pull/abc",
        "https://github.com/o/r/pull/0",
        "https://github.com/o/r/pulls/12",
        "https://github.com/o",
        "https://github.com",
    ],
)
def test_other_github_urls_are_rejected_with_the_accepted_shape(url):
    with pytest.raises(ValueError, match=r"github\.com/<owner>/<repo>/\(issues\|pull\|discussions\)/<number>"):
        sessions.resolve_session(url, DEFAULT)


@pytest.mark.parametrize(
    "value",
    ["gh-o-r-96458419-pr-1", "my-thread", "mcp-abc123", "team/design notes", "https://gitlab.com/o/r/-/issues/1"],
)
def test_anything_else_is_a_verbatim_thread_id(value):
    assert sessions.resolve_session(value, DEFAULT) == value


SITE = "acme.atlassian.net"
PAY_123 = "jira-acme-f73a0fea-pay-123"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://acme.atlassian.net/browse/PAY-123", PAY_123),
        ("https://acme.atlassian.net/browse/PAY-123/", PAY_123),
        ("https://ACME.atlassian.net/browse/pay-123", PAY_123),
        ("https://acme.atlassian.net/browse/PAY-123?focusedCommentId=10001#comment-10001", PAY_123),
        ("acme.atlassian.net/browse/PAY-123", PAY_123),
        ("  https://acme.atlassian.net/browse/PAY-7  ", "jira-acme-f73a0fea-pay-7"),
    ],
)
def test_work_item_urls_on_the_site_resolve_to_its_thread(url, expected):
    assert sessions.resolve_session(url, DEFAULT, jira_host=SITE) == expected


def test_the_site_digest_tells_same_named_sites_apart():
    url = "https://acme.jira.com/browse/PAY-123"
    sid = sessions.resolve_session(url, DEFAULT, jira_host="acme.jira.com")
    assert sid == "jira-acme-a52155f3-pay-123" and sid != PAY_123


@pytest.mark.parametrize("site", [SITE, "acme.jira.com", "Acme.Atlassian.Net"])
def test_work_item_threads_match_the_ingress(site):
    shared = pytest.importorskip("strandly.core.session_ids")  # absent in the isolated-wheel job
    url = f"https://{site}/browse/PAY-123"
    assert sessions.resolve_session(url, DEFAULT, jira_host=site) == shared.jira_session_id(site, "PAY-123")


@pytest.mark.parametrize(
    "url",
    ["https://other.atlassian.net/browse/PAY-123", "https://acme.jira.com/browse/PAY-123", "evil.atlassian.net/browse/X-1"],
)
def test_work_items_on_another_site_are_rejected(url):
    with pytest.raises(ValueError, match="not on this deployment's Jira site acme.atlassian.net"):
        sessions.resolve_session(url, DEFAULT, jira_host=SITE)


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.atlassian.net",
        "https://acme.atlassian.net/browse/",
        "https://acme.atlassian.net/browse/PAY",
        "https://acme.atlassian.net/browse/PAY-0",
        "https://acme.atlassian.net/browse/PAY-abc",
        "https://acme.atlassian.net/browse/PAY-123/comments",
        "https://acme.atlassian.net/jira/software/projects/PAY/boards/1?selectedIssue=PAY-123",
    ],
)
def test_malformed_work_item_urls_are_rejected_with_the_accepted_shape(url):
    with pytest.raises(ValueError, match=r"expected https://acme\.atlassian\.net/browse/<KEY>-<number>"):
        sessions.resolve_session(url, DEFAULT, jira_host=SITE)


@pytest.mark.parametrize("site", [None, "", "  "])
def test_a_jira_url_without_a_configured_site_is_rejected(site):
    with pytest.raises(ValueError, match="no Jira site is configured.*STRANDLY_JIRA_HOST"):
        sessions.resolve_session("https://acme.atlassian.net/browse/PAY-123", DEFAULT, jira_host=site)


@pytest.mark.parametrize(
    "value",
    ["https://github.com/o/r/pull/1951", "gh-o-r-96458419-pr-1", PAY_123, "my-thread", "https://gitlab.com/o/r/-/issues/1"],
)
def test_a_configured_site_changes_nothing_else(value):
    assert sessions.resolve_session(value, DEFAULT, jira_host=SITE) == sessions.resolve_session(value, DEFAULT)


def test_default_session_id_is_private_and_fresh():
    a, b = sessions.default_session_id(), sessions.default_session_id()
    assert a.startswith("mcp-") and b.startswith("mcp-") and a != b
