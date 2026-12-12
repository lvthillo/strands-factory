"""Session ids — how a conversation with the deployed agent is named and shared.

The deployed Strandly keys every conversation on the GitHub item it happens on::

    gh-<owner>-<repo>-<h8>-<kind>-<number>      kind in {issue, pr, disc}

lowercased, where ``h8`` is the first 8 hex characters of the SHA-256 of the lowercased
``owner/repo``, so two repositories whose hyphenated names read the same still get different ids.

The mention poller, GitHub Actions (``strandly invoke``), the dashboard chat and this MCP proxy
all derive the same id for the same item, so a local agent can *join* that thread by passing the
item's URL as ``session``. Jira Cloud work items work the same way: a browse URL on the
deployment's own site (``$STRANDLY_JIRA_HOST``) resolves to the ``jira-<site>-<h8>-<key>-<n>`` id
the Jira ingress uses. The scheme itself lives in the vendored ``_session_primitives``.
"""

from __future__ import annotations

import re
import uuid
from urllib.parse import urlparse

from strandly_mcp._session_primitives import (
    KIND_DISCUSSION,
    KIND_ISSUE,
    KIND_PR,
    canonical_session_id,
    jira_session_id,
)

# The deployment's Jira Cloud site host (``acme.atlassian.net``); the same variable the deployment
# itself reads. A generated CLI sets it from its profile's ``jira_host``.
JIRA_HOST_ENV = "STRANDLY_JIRA_HOST"

# GitHub URL path segment → canonical kind.
_URL_KINDS = {"issues": KIND_ISSUE, "pull": KIND_PR, "discussions": KIND_DISCUSSION}

# /<owner>/<repo>/(issues|pull|discussions)/<number>[/anything]  — a trailing sub-page such as
# `/pull/1951/files` still names the same item.
_GITHUB_PATH = re.compile(r"^/([^/]+)/([^/]+)/(issues|pull|discussions)/(\d+)(?:/.*)?$")

GITHUB_URL_SHAPE = "https://github.com/<owner>/<repo>/(issues|pull|discussions)/<number>"

# /browse/<KEY>-<number>[/]  — Jira's own "copy link" shape; ?focusedCommentId=… is query.
_JIRA_BROWSE_PATH = re.compile(r"^/browse/([A-Za-z][A-Za-z0-9_]{1,29}-[1-9][0-9]{0,9})$")
_JIRA_CLOUD_SUFFIXES = (".atlassian.net", ".jira.com")
_HOSTNAME = re.compile(r"[a-z0-9.-]+")


def _github_url_session_id(value: str) -> str | None:
    """The thread id for a GitHub item URL; ``None`` when ``value`` is not a github.com URL.

    Tolerates ``www.``, a missing scheme, a trailing slash, ``?query`` and ``#fragment``. A
    github.com URL that does not name an issue / PR / discussion raises ``ValueError``.
    """
    candidate = value if "://" in value else f"https://{value}"
    url = urlparse(candidate)
    host = url.netloc.lower().removeprefix("www.")
    if host != "github.com":
        return None
    match = _GITHUB_PATH.match(url.path.rstrip("/") or "/")
    if match is None or int(match[4]) <= 0:
        raise ValueError(f"not a GitHub issue / PR / discussion URL: {value!r} — expected {GITHUB_URL_SHAPE}")
    owner, repo, segment, number = match.groups()
    return canonical_session_id(f"{owner}/{repo}", _URL_KINDS[segment], int(number))


def _jira_url_session_id(value: str, jira_host: str | None) -> str | None:
    """The thread id for a work item browse URL; ``None`` when ``value`` is not a Jira URL.

    A Jira URL is one on ``jira_host`` or on any Jira Cloud host. Only a browse URL on the
    deployment's own site resolves; another site's URL, a malformed one, or any Jira URL when no
    site is configured raises ``ValueError`` — it must never fall through as a named thread.
    """
    candidate = value if "://" in value else f"https://{value}"
    url = urlparse(candidate)
    host = (url.hostname or "").lower()
    site = (jira_host or "").strip().lower()
    if not _HOSTNAME.fullmatch(host) or (host != site and not host.endswith(_JIRA_CLOUD_SUFFIXES)):
        return None
    if not site:
        raise ValueError(
            f"{value!r} is a Jira URL, but no Jira site is configured for this deployment "
            f"(set {JIRA_HOST_ENV}, e.g. acme.atlassian.net)"
        )
    if host != site:
        raise ValueError(f"{value!r} is not on this deployment's Jira site {site}")
    match = _JIRA_BROWSE_PATH.match(url.path.rstrip("/"))
    if match is None:
        raise ValueError(f"not a Jira work item URL: {value!r} — expected https://{site}/browse/<KEY>-<number>")
    return jira_session_id(site, match[1])


def resolve_session(value: str | None, default: str, *, jira_host: str | None = None) -> str:
    """The thread a tool call joins, from the caller's ``session`` argument.

    - ``None`` / blank → ``default`` (this process's private thread);
    - a GitHub issue / PR / discussion URL → that item's canonical ``gh-…`` id;
    - a work item browse URL on ``jira_host`` → that work item's ``jira-…`` id;
    - anything else → verbatim (a named thread, or an id copied from ``session()`` output).
    """
    text = (value or "").strip()
    if not text:
        return default
    return _github_url_session_id(text) or _jira_url_session_id(text, jira_host) or text


def default_session_id() -> str:
    """A fresh private ``mcp-…`` id — what tools use when the caller passes no ``session``."""
    return f"mcp-{uuid.uuid4().hex[:12]}"
