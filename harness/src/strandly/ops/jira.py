"""Standard-library Jira Cloud REST client shared by the ingress Lambdas, the runtime and the CLI.

The one place that knows how Strandly talks to Jira Cloud (ADR 0001, 0002):

- every call goes to the Atlassian gateway for the deployment's own site,
  ``https://api.atlassian.com/ex/jira/<cloudId>/rest/...``, with ``Authorization: Bearer <token>``.
  The host is fixed by :class:`JiraSite`; a caller supplies only a ``/rest/`` path, so nothing a
  model or a webhook says can point the token at another host. Redirects are never followed.
- ``429 Too Many Requests`` is retried after the server's ``Retry-After`` (capped), and any other
  status at or above 400 raises :class:`JiraError`.
- Markdown converts to the Atlassian Document Format (:func:`markdown_to_adf`), ADF renders back to
  plain text for prompts (:func:`adf_to_text`), and mentions are found in either ADF or wiki text
  (:func:`mentioned_account_ids`), whichever a webhook delivers.

:func:`_transport` is the single network call and the test seam: tests replace it with a fake Jira
that records requests and serves canned responses. It is looked up at call time, so
``monkeypatch.setattr(jira, "_transport", fake)`` covers every caller.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

JIRA_GATEWAY = "https://api.atlassian.com/ex/jira"
_USER_AGENT = "strandly-jira/1.0"
DEFAULT_TIMEOUT_SECONDS = 30.0
# Attempts per request, counting the first; only a 429 is retried.
MAX_ATTEMPTS = 4
# A Retry-After longer than this is honoured only up to this many seconds per wait.
MAX_RETRY_AFTER_SECONDS = 60.0
# Comments are read in pages of this size, and at most this many pages per work item.
COMMENT_PAGE_SIZE = 100
COMMENT_MAX_PAGES = 20

# A Jira Cloud site host. Only Cloud is supported: ``<site>.atlassian.net`` (and legacy ``.jira.com``).
_SITE_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:atlassian\.net|jira\.com)$")
_CLOUD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A project key as Jira's default key rule has it: an uppercase letter, then uppercase letters,
# digits or underscores. Keys are case-insensitive on input; this is the canonical (upper) form.
PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,29}$")
ISSUE_KEY_RE = re.compile(r"^(?P<project>[A-Z][A-Z0-9_]{1,29})-(?P<number>[1-9][0-9]{0,9})$")
# An Atlassian account id: opaque, no whitespace and no ``@`` (which tells it apart from an email).
# Real ids look like ``5b10ac8d82e05b22cc7d4ef5`` or ``712020:2c5f8e2a-…``.
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,127}$")
# A wiki-markup mention: ``[~accountid:<id>]``. Also what Markdown uses to write a mention.
_WIKI_MENTION_RE = re.compile(r"\[~accountid:([A-Za-z0-9][A-Za-z0-9:_-]{0,127})\]")


def normalize_project_key(raw: object) -> str | None:
    """The canonical upper-case project key, or ``None`` when ``raw`` is not one."""
    if not isinstance(raw, str):
        return None
    key = raw.strip().upper()
    return key if PROJECT_KEY_RE.match(key) else None


def normalize_issue_key(raw: object) -> str | None:
    """The canonical ``PROJ-123`` work item key, or ``None`` when ``raw`` is not one."""
    if not isinstance(raw, str):
        return None
    key = raw.strip().upper()
    return key if ISSUE_KEY_RE.match(key) else None


def project_of(issue_key: str) -> str | None:
    """The project key of a work item key (``PAY-12`` → ``PAY``), or ``None`` when malformed."""
    key = normalize_issue_key(issue_key)
    return key.rsplit("-", 1)[0] if key else None


def is_account_id(raw: object) -> bool:
    """Whether ``raw`` has the shape of an Atlassian account id (never an email address)."""
    return isinstance(raw, str) and bool(ACCOUNT_ID_RE.match(raw.strip()))


# ---------------------------------------------------------------------------
# The site
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class JiraSite:
    """One Jira Cloud site: its browser host and the cloud id its gateway URL is built from."""

    host: str
    cloud_id: str

    def __post_init__(self) -> None:
        host = (self.host or "").strip().lower()
        cloud_id = (self.cloud_id or "").strip().lower()
        if not _SITE_HOST_RE.match(host):
            raise ValueError(f"Jira site host {self.host!r} must be a Jira Cloud host like acme.atlassian.net")
        if not _CLOUD_ID_RE.match(cloud_id):
            raise ValueError(f"Jira cloud id {self.cloud_id!r} must be a UUID")
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "cloud_id", cloud_id)

    @property
    def api_base(self) -> str:
        """The gateway root every request goes to."""
        return f"{JIRA_GATEWAY}/{self.cloud_id}"

    def browse_url(self, issue_key: str) -> str:
        """``https://<host>/browse/<KEY-N>``: the work item's link for people and PR bodies."""
        key = normalize_issue_key(issue_key)
        if key is None:
            raise ValueError(f"not a work item key: {issue_key!r}")
        return f"https://{self.host}/browse/{key}"

    def issue_key_from_url(self, url: object) -> str | None:
        """The work item key a browse URL on THIS site names, or ``None``.

        Accepts ``https://<host>/browse/KEY-N`` with an optional trailing slash, query or fragment;
        another host, another scheme, or any other path is ``None``.
        """
        if not isinstance(url, str):
            return None
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return None
        if parts.scheme.lower() != "https" or (parts.hostname or "").lower() != self.host:
            return None
        if parts.port not in (None, 443) or parts.username or parts.password:
            return None
        match = re.fullmatch(r"/browse/([A-Za-z][A-Za-z0-9_]*-[0-9]+)/?", parts.path)
        return normalize_issue_key(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# Transport (the test seam)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class JiraResponse:
    """One HTTP answer: status, lowercased headers and the raw body."""

    status: int
    headers: Mapping[str, str]
    body: bytes = b""


class JiraError(Exception):
    """A Jira call that answered with an error status (or could not be read)."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(f"Jira HTTP {status}: {message}")
        self.status = status
        self.body = body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the token is meant for the gateway and nowhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> JiraResponse:
    """Send one request and return the answer, error statuses included. Raises only on I/O errors."""
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 — host fixed by JiraClient
            return JiraResponse(
                resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
            )
    except urllib.error.HTTPError as e:
        return JiraResponse(
            e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b""
        )


def _retry_after_seconds(headers: Mapping[str, str], attempt: int) -> float:
    """Seconds to wait before retrying a 429: ``Retry-After`` (seconds or HTTP date), capped."""
    raw = (headers.get("retry-after") or "").strip()
    delay: float | None = None
    if raw:
        try:
            delay = float(raw)
        except ValueError:
            try:
                delay = parsedate_to_datetime(raw).timestamp() - time.time()
            except (TypeError, ValueError, IndexError):
                delay = None
    if delay is None or delay != delay:  # missing, unparseable or NaN
        delay = float(2**attempt)
    return min(max(delay, 0.0), MAX_RETRY_AFTER_SECONDS)


def _error_message(body: bytes) -> str:
    """Jira's own error text (``errorMessages`` / ``errors``), else the start of the body."""
    text = body.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(parsed, dict):
        parts = [str(m) for m in parsed.get("errorMessages") or []]
        errors = parsed.get("errors")
        if isinstance(errors, dict):
            parts += [f"{k}: {v}" for k, v in errors.items()]
        if parts:
            return "; ".join(parts)[:300]
    return text[:300]


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------
class JiraClient:
    """Jira Cloud REST v3 for one site and one token. Every request is pinned to the site's gateway.

    The convenience methods cover what Strandly does; :meth:`request` is the general form. They
    apply no policy (managed projects, allowed operations, the write cap): that is the caller's.
    """

    def __init__(
        self,
        site: JiraSite,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token:
            raise ValueError("a Jira API token is required")
        self.site = site
        self._token = token
        self._timeout = timeout
        self._max_attempts = max(1, max_attempts)
        self._sleep = sleep

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
        json_body: Any = None,
    ) -> Any:
        """One call to ``<gateway>/<cloudId><path>``; the parsed JSON answer (``None`` when empty).

        ``path`` must be a ``/rest/...`` path with no scheme, host, query or ``..`` segment.
        Raises :class:`JiraError` on a status of 400 or more (after retrying 429s) and on a body
        that is not JSON; ``OSError`` on a network failure.
        """
        verb = method.upper()
        if verb not in ("GET", "POST", "PUT", "DELETE"):
            raise ValueError(f"unsupported method {method!r}")
        if (
            not path.startswith("/rest/")
            or "?" in path
            or "#" in path
            or "://" in path
            or "\\" in path
            or any(seg in ("..", ".") for seg in path.split("/"))
        ):
            raise ValueError(f"refusing Jira path {path!r}: expected a bare /rest/... path")
        url = self.site.api_base + path
        if params:
            url += "?" + urlencode(params, doseq=True)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        for attempt in range(self._max_attempts):
            resp = _transport(verb, url, headers, body, self._timeout)
            if resp.status == 429 and attempt + 1 < self._max_attempts:
                self._sleep(_retry_after_seconds(resp.headers, attempt))
                continue
            break
        if resp.status >= 400:
            raise JiraError(resp.status, _error_message(resp.body), resp.body.decode("utf-8", "replace"))
        if not resp.body.strip():
            return None
        try:
            return json.loads(resp.body)
        except ValueError as e:
            raise JiraError(resp.status, f"response is not JSON: {e}") from e

    # ---- reads -------------------------------------------------------------------
    def myself(self) -> dict[str, Any]:
        """The token's own account (``accountId``, ``accountType``, ``displayName``)."""
        return self.request("GET", "/rest/api/3/myself") or {}

    def get_issue(self, issue_key: str, *, fields: Iterable[str] | None = None) -> dict[str, Any]:
        """One work item. ``fields`` narrows the answer (``["project"]`` to resolve its project)."""
        params = {"fields": ",".join(fields)} if fields is not None else None
        return self.request("GET", f"/rest/api/3/issue/{_issue_segment(issue_key)}", params=params) or {}

    def issue_project_key(self, issue_key: str) -> str | None:
        """The project key the work item ACTUALLY lives in, as Jira reports it (after any move)."""
        issue = self.get_issue(issue_key, fields=["project"])
        project = ((issue.get("fields") or {}).get("project") or {}).get("key")
        return normalize_project_key(project)

    def get_comments(self, issue_key: str) -> list[dict[str, Any]]:
        """Every comment on a work item, oldest first (bounded by :data:`COMMENT_MAX_PAGES`)."""
        comments: list[dict[str, Any]] = []
        start = 0
        for _ in range(COMMENT_MAX_PAGES):
            page = self.request(
                "GET",
                f"/rest/api/3/issue/{_issue_segment(issue_key)}/comment",
                params={"startAt": start, "maxResults": COMMENT_PAGE_SIZE, "orderBy": "created"},
            ) or {}
            batch = [c for c in page.get("comments") or [] if isinstance(c, dict)]
            comments.extend(batch)
            start += len(batch)
            total = page.get("total")
            if not batch or (isinstance(total, int) and start >= total):
                break
        return comments

    def get_comment(self, issue_key: str, comment_id: str) -> dict[str, Any]:
        return self.request(
            "GET", f"/rest/api/3/issue/{_issue_segment(issue_key)}/comment/{_id_segment(comment_id)}"
        ) or {}

    def search(
        self, jql: str, *, fields: Iterable[str] = ("summary", "status", "project"), max_results: int = 50
    ) -> list[dict[str, Any]]:
        """Work items matching ``jql`` (one page of at most ``max_results``). Applies no scoping."""
        answer = self.request(
            "POST",
            "/rest/api/3/search/jql",
            json_body={"jql": jql, "fields": list(fields), "maxResults": max(1, min(max_results, 100))},
        ) or {}
        return [i for i in answer.get("issues") or [] if isinstance(i, dict)]

    def get_transitions(self, issue_key: str) -> list[dict[str, Any]]:
        answer = self.request("GET", f"/rest/api/3/issue/{_issue_segment(issue_key)}/transitions") or {}
        return [t for t in answer.get("transitions") or [] if isinstance(t, dict)]

    def get_user(self, account_id: str) -> dict[str, Any]:
        """One account (``accountType`` is ``atlassian``, ``app`` or ``customer``)."""
        return self.request("GET", "/rest/api/3/user", params={"accountId": _account(account_id)}) or {}

    def user_groups(self, account_id: str) -> list[dict[str, Any]]:
        """The groups an account belongs to (``name`` and ``groupId``); needs ``read:jira-user``."""
        answer = self.request(
            "GET", "/rest/api/3/user/groups", params={"accountId": _account(account_id)}
        )
        return [g for g in answer or [] if isinstance(g, dict)]

    def user_search(self, query: str, *, max_results: int = 10) -> list[dict[str, Any]]:
        """Accounts matching ``query`` (an email address matches its owner, when visible)."""
        answer = self.request(
            "GET", "/rest/api/3/user/search", params={"query": query, "maxResults": max_results}
        )
        return [u for u in answer or [] if isinstance(u, dict)]

    def permitted_projects(self, permissions: Iterable[str]) -> list[str]:
        """Keys of the projects where the token's account holds ALL of ``permissions``."""
        answer = self.request(
            "POST", "/rest/api/3/permissions/project", json_body={"permissions": list(permissions)}
        ) or {}
        keys = (normalize_project_key(p.get("key")) for p in answer.get("projects") or [] if isinstance(p, dict))
        return sorted({k for k in keys if k})

    # ---- writes ------------------------------------------------------------------
    def add_comment(self, issue_key: str, adf: Mapping[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST", f"/rest/api/3/issue/{_issue_segment(issue_key)}/comment", json_body={"body": adf}
        ) or {}

    def update_comment(self, issue_key: str, comment_id: str, adf: Mapping[str, Any]) -> dict[str, Any]:
        return self.request(
            "PUT",
            f"/rest/api/3/issue/{_issue_segment(issue_key)}/comment/{_id_segment(comment_id)}",
            json_body={"body": adf},
        ) or {}

    def edit_labels(self, issue_key: str, *, add: Iterable[str] = (), remove: Iterable[str] = ()) -> None:
        ops = [{"add": label} for label in add] + [{"remove": label} for label in remove]
        if ops:
            self.request(
                "PUT", f"/rest/api/3/issue/{_issue_segment(issue_key)}", json_body={"update": {"labels": ops}}
            )

    def transition(self, issue_key: str, transition_id: str) -> None:
        self.request(
            "POST",
            f"/rest/api/3/issue/{_issue_segment(issue_key)}/transitions",
            json_body={"transition": {"id": _id_segment(transition_id)}},
        )

    def assign(self, issue_key: str, account_id: str | None) -> None:
        """Assign to ``account_id``; ``None`` unassigns."""
        self.request(
            "PUT",
            f"/rest/api/3/issue/{_issue_segment(issue_key)}/assignee",
            json_body={"accountId": _account(account_id) if account_id is not None else None},
        )

    def create_issue(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Create a work item; the answer holds its ``key``."""
        return self.request("POST", "/rest/api/3/issue", json_body={"fields": dict(fields)}) or {}


def _issue_segment(issue_key: str) -> str:
    key = normalize_issue_key(issue_key)
    if key is None:
        raise ValueError(f"not a work item key: {issue_key!r}")
    return key


def _id_segment(raw: object) -> str:
    text = str(raw).strip()
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise ValueError(f"not a Jira numeric id: {raw!r}")
    return text


def _account(account_id: object) -> str:
    if not is_account_id(account_id):
        raise ValueError(f"not an Atlassian account id: {account_id!r}")
    return str(account_id).strip()


def quote_path(segment: str) -> str:
    """Percent-encode one path segment (exported for callers building their own ``/rest/`` paths)."""
    return quote(segment, safe="")


# ---------------------------------------------------------------------------
# JQL scoping
# ---------------------------------------------------------------------------
_ORDER_BY_RE = re.compile(r"\border\s+by\b", re.IGNORECASE)


def scope_jql(jql: str, projects: Iterable[str]) -> str:
    """``project in ("A", "B") AND (<jql>) [ORDER BY …]`` — a query confined to ``projects``.

    The caller's query becomes one parenthesized group, so it must be balanced outside quoted
    strings: an unbalanced ``)`` could otherwise close the group early and OR its way out of the
    project clause. A trailing top-level ``ORDER BY`` stays outside the group. Raises
    ``ValueError`` for an empty project list or a query that cannot be confined safely.
    """
    keys = sorted({k for k in (normalize_project_key(p) for p in projects) if k})
    if not keys:
        raise ValueError("no managed projects to search in")
    clause = "project in (" + ", ".join(f'"{k}"' for k in keys) + ")"
    text = (jql or "").strip()
    where, order = _split_order_by(text)
    where = where.strip()
    scoped = f"{clause} AND ({where})" if where else clause
    return f"{scoped} {order}" if order else scoped


def _split_order_by(jql: str) -> tuple[str, str]:
    """``(condition, "ORDER BY …")`` split at a top-level ORDER BY; validates balance and quotes."""
    depth = 0
    quote_char = ""
    escaped = False
    order_at = -1
    i = 0
    while i < len(jql):
        ch = jql[i]
        if quote_char:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                quote_char = ""
        elif ch in ("'", '"'):
            quote_char = ch
        elif ch == "\\":
            # An escape outside a string would desynchronize this scan from Jira's parser.
            raise ValueError("JQL has a backslash outside a quoted string")
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("JQL has an unbalanced ')'")
        elif depth == 0 and order_at < 0 and ch in "oO":
            match = _ORDER_BY_RE.match(jql, i)
            if match and (i == 0 or not (jql[i - 1].isalnum() or jql[i - 1] == "_")):
                order_at = i
        i += 1
    if quote_char:
        raise ValueError("JQL has an unterminated string")
    if depth != 0:
        raise ValueError("JQL has an unbalanced '('")
    if order_at < 0:
        return jql, ""
    return jql[:order_at], jql[order_at:].strip()


# ---------------------------------------------------------------------------
# Mentions
# ---------------------------------------------------------------------------
def mentioned_account_ids(body: Any) -> tuple[str, ...]:
    """Account ids a comment or description mentions, in order, without repeats.

    ``body`` is ADF (a ``mention`` node's ``attrs.id``) or wiki text (``[~accountid:<id>]``),
    whichever the webhook delivered; anything else mentions no one.
    """
    found: list[str] = []
    if isinstance(body, str):
        found = _WIKI_MENTION_RE.findall(body)
    elif isinstance(body, Mapping):
        stack: list[Any] = [body]
        while stack:
            node = stack.pop()
            if isinstance(node, Mapping):
                if node.get("type") == "mention":
                    ident = (node.get("attrs") or {}).get("id") if isinstance(node.get("attrs"), Mapping) else None
                    if is_account_id(ident):
                        found.append(str(ident).strip())
                content = node.get("content")
                if isinstance(content, list):
                    stack.extend(reversed(content))
    return tuple(dict.fromkeys(found))


def mentions_account(body: Any, account_id: str) -> bool:
    """Whether ``body`` (ADF or wiki text) mentions ``account_id``."""
    return bool(account_id) and account_id in mentioned_account_ids(body)


# ---------------------------------------------------------------------------
# ADF -> text
# ---------------------------------------------------------------------------
def adf_to_text(body: Any) -> str:
    """Plain, Markdown-flavoured text of an ADF document (wiki text passes through unchanged).

    For prompts and context, not for round-tripping. Mentions render as
    ``@Name [~accountid:<id>]`` so the reader can mention the person back.
    """
    if isinstance(body, str):
        return body
    if not isinstance(body, Mapping):
        return ""
    return _blocks_text(body.get("content"), "").strip()


def _blocks_text(nodes: Any, indent: str) -> str:
    if not isinstance(nodes, list):
        return ""
    return "\n\n".join(t for t in (_block_text(n, indent) for n in nodes) if t.strip())


def _block_text(node: Any, indent: str) -> str:
    if not isinstance(node, Mapping):
        return ""
    kind = node.get("type")
    attrs = _attrs(node)
    content = node.get("content")
    if kind == "paragraph":
        return indent + _inline_text(content).replace("\n", "\n" + indent)
    if kind == "heading":
        raw_level = attrs.get("level")
        level = raw_level if isinstance(raw_level, int) else 1
        return f"{indent}{'#' * max(1, min(level, 6))} {_inline_text(content)}"
    if kind in ("bulletList", "orderedList"):
        lines = []
        raw_order = attrs.get("order")
        start = raw_order if isinstance(raw_order, int) else 1
        for n, item in enumerate(content if isinstance(content, list) else []):
            marker = "-" if kind == "bulletList" else f"{start + n}."
            inner = _blocks_text(item.get("content") if isinstance(item, Mapping) else None, indent + "  ")
            inner = inner.strip()
            first, _, rest = inner.partition("\n")
            lines.append(f"{indent}{marker} {first}" + (f"\n{rest}" if rest else ""))
        return "\n".join(lines)
    if kind == "codeBlock":
        language = attrs.get("language") if isinstance(attrs.get("language"), str) else ""
        code = "".join(
            str(t.get("text") or "") for t in (content or []) if isinstance(t, Mapping)
        )
        return f"{indent}```{language}\n{code}\n{indent}```"
    if kind == "blockquote":
        inner = _blocks_text(content, "")
        return "\n".join(f"{indent}> {line}" if line else f"{indent}>" for line in inner.split("\n"))
    if kind == "rule":
        return f"{indent}---"
    if kind == "table":
        rows = []
        for row in content if isinstance(content, list) else []:
            cells = row.get("content") if isinstance(row, Mapping) else None
            rows.append(
                indent + "| " + " | ".join(
                    _blocks_text(c.get("content"), "").replace("\n", " ")
                    for c in (cells or []) if isinstance(c, Mapping)
                ) + " |"
            )
        return "\n".join(rows)
    if kind in ("mediaSingle", "mediaGroup", "media"):
        return f"{indent}[attachment]"
    if kind in ("blockCard", "embedCard"):
        url = attrs.get("url")
        return f"{indent}{url}" if isinstance(url, str) else ""
    if isinstance(content, list):
        # panel, expand, nestedExpand, layoutSection, … : their content is what matters.
        if any(isinstance(c, Mapping) and c.get("type") in _INLINE_TYPES for c in content):
            return indent + _inline_text(content)
        return _blocks_text(content, indent)
    return ""


def _attrs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    attrs = node.get("attrs")
    return attrs if isinstance(attrs, Mapping) else {}


_INLINE_TYPES = frozenset({"text", "hardBreak", "mention", "emoji", "inlineCard", "status", "date"})


def _inline_text(nodes: Any) -> str:
    if not isinstance(nodes, list):
        return ""
    out: list[str] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        kind = node.get("type")
        attrs = _attrs(node)
        if kind == "text":
            out.append(_marked(str(node.get("text") or ""), node.get("marks")))
        elif kind == "hardBreak":
            out.append("\n")
        elif kind == "mention":
            ident = attrs.get("id")
            label = str(attrs.get("text") or "").strip()
            if label and not label.startswith("@"):
                label = "@" + label
            ref = f"[~accountid:{ident}]" if is_account_id(ident) else ""
            out.append(" ".join(p for p in (label, ref) if p) or "@someone")
        elif kind == "emoji":
            out.append(str(attrs.get("text") or attrs.get("shortName") or ""))
        elif kind == "inlineCard":
            out.append(str(attrs.get("url") or ""))
        elif kind == "status":
            out.append(f"[{attrs.get('text') or ''}]")
        elif kind == "date":
            out.append(str(attrs.get("timestamp") or ""))
        elif isinstance(node.get("content"), list):
            out.append(_inline_text(node.get("content")))
    return "".join(out)


def _marked(text: str, marks: Any) -> str:
    if not isinstance(marks, list) or not text:
        return text
    kinds = {m.get("type"): m for m in marks if isinstance(m, Mapping)}
    if "code" in kinds:
        text = f"`{text}`"
    if "strong" in kinds:
        text = f"**{text}**"
    if "em" in kinds:
        text = f"*{text}*"
    if "strike" in kinds:
        text = f"~~{text}~~"
    link = kinds.get("link")
    if link is not None:
        href = (link.get("attrs") or {}).get("href") if isinstance(link.get("attrs"), Mapping) else None
        if isinstance(href, str) and href:
            text = f"[{text}]({href})"
    return text


# ---------------------------------------------------------------------------
# Markdown -> ADF
# ---------------------------------------------------------------------------
_FENCE_RE = re.compile(r"^(\s*)(```|~~~)\s*([\w+#.-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_RULE_RE = re.compile(r"^\s{0,3}(?:-\s*){3,}$|^\s{0,3}(?:\*\s*){3,}$|^\s{0,3}(?:_\s*){3,}$")
_LIST_RE = re.compile(r"^(\s*)(?:([-*+])|(\d{1,9})[.)])\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")

_INLINE_RE = re.compile(
    r"(?P<code>`(?P<ctext>[^`\n]+)`)"
    r"|(?P<mention>\[~accountid:(?P<mid>[A-Za-z0-9][A-Za-z0-9:_-]{0,127})\])"
    r"|(?P<link>\[(?P<ltext>[^\]\n]+)\]\((?P<lurl>https?://[^\s)]+)\))"
    r"|(?P<bold>\*\*(?P<btext>(?:(?!\*\*).)+?)\*\*|__(?P<btext2>(?:(?!__).)+?)__)"
    r"|(?P<strike>~~(?P<stext>(?:(?!~~).)+?)~~)"
    r"|(?P<italic>(?<![\w*])\*(?P<itext>[^*\s](?:[^*\n]*[^*\s])?)\*(?![\w*])"
    r"|(?<![\w_])_(?P<itext2>[^_\s](?:[^_\n]*[^_\s])?)_(?![\w_]))"
    r"|(?P<url>https?://[^\s<>()\[\]`]*[^\s<>()\[\]`.,;:!?'\"*_~])"
)


def markdown_to_adf(markdown: str) -> dict[str, Any]:
    """An ADF document from Markdown: headings, paragraphs, lists (nested by indent), fenced code,
    blockquotes, rules, and inline code, bold, italic, strikethrough, links and bare URLs.

    ``[~accountid:<id>]`` becomes a ``mention`` node, which is how a reply mentions a person.
    Anything else stays literal text, so no input is lost. Never raises on any string.
    """
    lines = (markdown or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    content = _parse_blocks(lines)
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}


def _parse_blocks(lines: list[str]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            blocks.append({"type": "paragraph", "content": _inline_lines(paragraph)})
            paragraph.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE_RE.match(line)
        if fence:
            flush()
            marker, language = fence.group(2), fence.group(3)
            code: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip() != marker:
                code.append(lines[i])
                i += 1
            i += 1  # the closing fence (or the end of the text)
            node: dict[str, Any] = {"type": "codeBlock"}
            if language:
                node["attrs"] = {"language": language}
            text = "\n".join(code)
            node["content"] = [{"type": "text", "text": text}] if text else []
            blocks.append(node)
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush()
            blocks.append({
                "type": "heading",
                "attrs": {"level": len(heading.group(1))},
                "content": _inline(heading.group(2)),
            })
            i += 1
            continue
        if _RULE_RE.match(line) and not paragraph:
            blocks.append({"type": "rule"})
            i += 1
            continue
        if _QUOTE_RE.match(line):
            flush()
            quoted: list[str] = []
            while i < len(lines):
                q = _QUOTE_RE.match(lines[i])
                if not q:
                    break
                quoted.append(q.group(1))
                i += 1
            inner = _quote_children(_parse_blocks(quoted))
            blocks.append({"type": "blockquote", "content": inner or [{"type": "paragraph", "content": []}]})
            continue
        if _LIST_RE.match(line):
            flush()
            node, i = _parse_list(lines, i)
            blocks.append(node)
            continue
        paragraph.append(line.strip())
        i += 1
    flush()
    return blocks


# What ADF allows inside a blockquote. Anything else is converted, never dropped.
_QUOTE_CHILDREN = frozenset({"paragraph", "bulletList", "orderedList", "codeBlock"})


def _quote_children(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``blocks`` made valid inside a blockquote: a heading becomes a bold paragraph, a nested
    quote is flattened into its children, a rule becomes a ``---`` paragraph."""
    out: list[dict[str, Any]] = []
    for block in blocks:
        kind = block.get("type")
        if kind in _QUOTE_CHILDREN:
            out.append(block)
        elif kind == "heading":
            content = [
                {**n, "marks": [*n.get("marks", []), {"type": "strong"}]}
                if n.get("type") == "text" and not any(m.get("type") in ("code", "strong") for m in n.get("marks", []))
                else n
                for n in block.get("content") or []
            ]
            out.append({"type": "paragraph", "content": content})
        elif kind == "blockquote":
            out.extend(_quote_children(block.get("content") or []))
        else:
            out.append({"type": "paragraph", "content": [{"type": "text", "text": "---"}]})
    return out


def _indent_width(text: str) -> int:
    return len(text) - len(text.lstrip(" \t"))


def _parse_list(lines: list[str], start: int) -> tuple[dict[str, Any], int]:
    """One (possibly nested) list starting at ``lines[start]``; returns the node and the next index."""
    first = _LIST_RE.match(lines[start])
    assert first is not None
    base = _indent_width(lines[start])
    ordered = first.group(3) is not None
    node: dict[str, Any] = {"type": "orderedList" if ordered else "bulletList", "content": []}
    if ordered and first.group(3) != "1":
        node["attrs"] = {"order": int(first.group(3))}
    i = start
    while i < len(lines):
        match = _LIST_RE.match(lines[i])
        if not match or _indent_width(lines[i]) != base or (match.group(3) is not None) != ordered:
            break
        text = [match.group(4).strip()]
        children: list[dict[str, Any]] = []
        i += 1
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                break
            sub = _LIST_RE.match(line)
            if sub and _indent_width(line) > base:
                child, i = _parse_list(lines, i)
                children.append(child)
                continue
            if sub or _indent_width(line) <= base and (
                _HEADING_RE.match(line) or _FENCE_RE.match(line) or _QUOTE_RE.match(line)
            ):
                break
            if children:
                break
            text.append(line.strip())
            i += 1
        item = [{"type": "paragraph", "content": _inline_lines(text)}, *children]
        node["content"].append({"type": "listItem", "content": item})
        # A blank line between items of the same list does not end it.
        if i < len(lines) and not lines[i].strip():
            j = i
            while j < len(lines) and not lines[j].strip():
                j += 1
            nxt = _LIST_RE.match(lines[j]) if j < len(lines) else None
            if nxt and _indent_width(lines[j]) == base and (nxt.group(3) is not None) == ordered:
                i = j
    return node, i


def _inline_lines(lines: list[str]) -> list[dict[str, Any]]:
    """Inline nodes of several source lines, joined by hard breaks (each line stays a line)."""
    out: list[dict[str, Any]] = []
    for n, line in enumerate(lines):
        if n:
            out.append({"type": "hardBreak"})
        out.extend(_inline(line))
    return out


def _inline(text: str, marks: tuple[dict[str, Any], ...] = ()) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    pos = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > pos:
            nodes.append(_text(text[pos : match.start()], marks))
        if match.group("code"):
            nodes.append(_text(match.group("ctext"), (*_link_only(marks), {"type": "code"})))
        elif match.group("mention"):
            nodes.append({"type": "mention", "attrs": {"id": match.group("mid")}})
        elif match.group("link"):
            href = {"type": "link", "attrs": {"href": match.group("lurl")}}
            nodes.extend(_inline(match.group("ltext"), (*_no_link(marks), href)))
        elif match.group("bold"):
            inner = match.group("btext") or match.group("btext2") or ""
            nodes.extend(_inline(inner, (*marks, {"type": "strong"})))
        elif match.group("strike"):
            nodes.extend(_inline(match.group("stext"), (*marks, {"type": "strike"})))
        elif match.group("italic"):
            inner = match.group("itext") or match.group("itext2") or ""
            nodes.extend(_inline(inner, (*marks, {"type": "em"})))
        elif match.group("url"):
            url = match.group("url")
            nodes.append(_text(url, (*_no_link(marks), {"type": "link", "attrs": {"href": url}})))
        pos = match.end()
    if pos < len(text):
        nodes.append(_text(text[pos:], marks))
    return [n for n in nodes if n.get("type") != "text" or n.get("text")]


def _link_only(marks: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
    # ADF allows only ``link`` beside ``code``.
    return tuple(m for m in marks if m.get("type") == "link")


def _no_link(marks: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
    return tuple(m for m in marks if m.get("type") != "link")


def _text(text: str, marks: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    if marks:
        seen: dict[str, dict[str, Any]] = {}
        for mark in marks:
            seen.setdefault(str(mark.get("type")), mark)
        node["marks"] = list(seen.values())
    return node


__all__ = [
    "ACCOUNT_ID_RE",
    "ISSUE_KEY_RE",
    "JIRA_GATEWAY",
    "PROJECT_KEY_RE",
    "JiraClient",
    "JiraError",
    "JiraResponse",
    "JiraSite",
    "adf_to_text",
    "is_account_id",
    "markdown_to_adf",
    "mentioned_account_ids",
    "mentions_account",
    "normalize_issue_key",
    "normalize_project_key",
    "project_of",
    "quote_path",
    "scope_jql",
]
