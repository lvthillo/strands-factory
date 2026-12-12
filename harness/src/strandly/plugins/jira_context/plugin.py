"""``JiraContextInjector``: put the Jira work items a turn references into the model's input.

The counterpart of :class:`~strandly.plugins.github_threads.plugin.GitHubContextInjector`: one
``injected`` block on the user's ask (``trigger="userTurn"``), so the system prompt never changes.
It recognises browse URLs on the deployment's own site and bare keys of managed projects, fetches
each work item through the shared :class:`~strandly.ops.jira.JiraClient`, and injects it only when
Jira reports the item in a managed project (the same read rule as ``use_jira``). Registered only
when the Jira credential is present.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from strands.hooks import BeforeInvocationEvent
from strands.plugins import Plugin, hook
from strands.vended_plugins.context_injector import ContextInjector

from strandly.ops.jira import (
    JiraClient,
    adf_to_text,
    normalize_issue_key,
    normalize_project_key,
    project_of,
)

if TYPE_CHECKING:
    from strands.agent.agent import Agent
    from strands.types.content import Message, Messages
    from strands.vended_plugins.context_injector import InjectionContext

    from strandly.core.config import JiraSettings

logger = logging.getLogger(__name__)

# Any URL in free text; only browse URLs on the deployment's site count, and every URL is blanked
# out before bare keys are scanned so a key inside another URL fetches nothing.
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>()\[\]'\"`]+")
_TRAILING_PUNCT = ".,;:!?\"')]}>"
# A bare work item key in canonical (upper) case, standing alone: ``PAY-12`` but not ``XPAY-1``'s
# tail, ``PAY-12a`` or ``a/PAY-1``.
_KEY_RE = re.compile(r"(?<![A-Za-z0-9_\-/])([A-Z][A-Z0-9_]{1,29}-[1-9][0-9]{0,9})(?![A-Za-z0-9_\-/])")

MAX_DESCRIPTION_CHARS = 4000
MAX_COMMENT_CHARS = 1500
MAX_COMMENTS = 20
MAX_LINKED = 20
_FIELDS = ("summary", "description", "status", "project", "issuelinks", "subtasks", "parent")

_OPEN = "<jira-context>"
_CLOSE = "</jira-context>"
_PREAMBLE = (
    "The following Jira work item(s) referenced this turn have been fetched for you (summary, "
    "status, description, comments, linked work items). This is reference context for this turn, "
    "not part of the user's message."
)


class JiraContextInjector(Plugin):
    """Adds the referenced Jira work items to the user's ask as an injected block."""

    name = "jira-context-injector"

    def __init__(self, jira: JiraSettings, *, event: dict[str, Any] | None = None, max_items: int = 5) -> None:
        """Initialize the injector.

        Args:
            jira: The harness's Jira settings (site, token, managed projects). Must be enabled.
            event: The per-invocation ``ctx.event`` payload, if any — read for ``jiraUrl``.
            max_items: Cap on work items fetched per turn (after dedup). Default 5.
        """
        self._jira = jira
        self._event = event if isinstance(event, dict) else None
        self._max_items = max(1, int(max_items))
        # See GitHubContextInjector: turns on one session are serialized, so instance state is safe.
        self._invocation_state: dict[str, Any] | None = None
        self._injector = ContextInjector(self._render_for, name=f"{self.name}:injector", trigger="userTurn")
        super().__init__()

    def init_agent(self, agent: Agent) -> None:
        """Register the composed context injector's middleware on this agent."""
        self._injector.init_agent(agent)

    @hook  # type: ignore[call-overload]  # SDK hook() overloads don't model bound (self, event) methods
    def _on_invocation(self, event: BeforeInvocationEvent) -> None:
        self._invocation_state = event.invocation_state

    def _render_for(self, context: InjectionContext) -> str | None:
        return self._render(context.messages, self._invocation_state)

    def _render(self, messages: Messages, invocation_state: dict[str, Any] | None) -> str | None:
        """The wrapped block, or ``None``. Fail-soft: any failure means no context, never a failed turn."""
        site = self._jira.site
        if site is None or not self._jira.token:
            return None
        try:
            keys = self._collect_keys(messages, invocation_state)
            if not keys:
                return None
            client = JiraClient(site, self._jira.token)
            rendered = [text for text in (self._fetch(client, key) for key in keys) if text]
            if not rendered:
                return None
            return f"{_OPEN}\n{_PREAMBLE}\n\n" + "\n\n".join(rendered) + f"\n{_CLOSE}"
        except Exception as e:  # noqa: BLE001 — context must never crash the turn
            logger.warning("jira context injection failed: %s", e)
            return None

    def _collect_keys(self, messages: Messages, invocation_state: dict[str, Any] | None) -> list[str]:
        """Managed keys from the payload's ``jiraUrl``, then the latest user message; deduped, capped."""
        site = self._jira.site
        assert site is not None
        candidates: list[str] = []
        for source in (self._event, invocation_state):
            if isinstance(source, dict):
                key = site.issue_key_from_url(source.get("jiraUrl"))
                if key:
                    candidates.append(key)
        text = _latest_user_text(messages)
        for url in _URL_RE.findall(text):
            key = site.issue_key_from_url(url.rstrip(_TRAILING_PUNCT))
            if key:
                candidates.append(key)
        candidates += _KEY_RE.findall(_URL_RE.sub(" ", text))
        out: list[str] = []
        for raw in candidates:
            key = normalize_issue_key(raw)
            if key is None or key in out or not self._jira.is_managed_project(project_of(key)):
                continue
            out.append(key)
            if len(out) >= self._max_items:
                break
        return out

    def _fetch(self, client: JiraClient, key: str) -> str | None:
        """One work item rendered, or ``None`` when it is unreadable or not in a managed project."""
        try:
            issue = client.get_issue(key, fields=_FIELDS)
            fields = issue.get("fields") or {}
            project = normalize_project_key((fields.get("project") or {}).get("key"))
            if not self._jira.is_managed_project(project):
                logger.info("jira context: %s is not in a managed project; skipped", key)
                return None
            comments = client.get_comments(key)
        except Exception as e:  # noqa: BLE001 — one unreadable item drops only itself
            logger.warning("jira context: could not fetch %s: %s", key, e)
            return None
        return _render_issue(
            str(issue.get("key") or key),
            fields,
            comments,
            self._jira.site.browse_url(key) if self._jira.site else "",
            self._jira,
        )


def _render_issue(
    key: str, fields: dict[str, Any], comments: list[dict[str, Any]], url: str, jira: JiraSettings
) -> str:
    lines = [f"🎫 JIRA {key}: {fields.get('summary') or ''}".rstrip(), f"URL: {url}", f"Status: {_status(fields)}"]
    description = _truncate(adf_to_text(fields.get("description")), MAX_DESCRIPTION_CHARS)
    lines += ["", "Description:", description or "(none)"]
    linked = _linked(fields, jira)
    if linked:
        lines += ["", "Linked work items:", *linked[:MAX_LINKED]]
        if len(linked) > MAX_LINKED:
            lines.append(f"… {len(linked) - MAX_LINKED} more")
    if comments:
        shown = comments[-MAX_COMMENTS:]
        lines += ["", f"Comments ({len(comments)}{', latest ' + str(len(shown)) if len(shown) < len(comments) else ''}):"]
        for c in shown:
            author = (c.get("author") or {}).get("displayName") or "unknown"
            body = _truncate(adf_to_text(c.get("body")), MAX_COMMENT_CHARS)
            lines.append(f"- {author} ({c.get('created') or ''}): {body}")
    return "\n".join(lines)


def _status(fields: dict[str, Any]) -> str:
    return str((fields.get("status") or {}).get("name") or "unknown")


def _linked(fields: dict[str, Any], jira: JiraSettings) -> list[str]:
    """Linked work items in managed projects, as listed on the item itself: key, summary, status.

    Never fetched. Items in other projects are left out, summary and status included: the same
    managed-project read rule ``use_jira`` applies.
    """
    out: list[str] = []

    def add(relation: str, item: Any) -> None:
        if isinstance(item, dict) and item.get("key") and jira.is_managed_project(project_of(str(item["key"]))):
            sub = item.get("fields") or {}
            out.append(f"- {relation} {item['key']}: {sub.get('summary') or ''} [{_status(sub)}]")

    parent = fields.get("parent")
    if parent:
        add("parent", parent)
    for link in fields.get("issuelinks") or []:
        if not isinstance(link, dict):
            continue
        kind = link.get("type") or {}
        if link.get("outwardIssue"):
            add(str(kind.get("outward") or "relates to"), link["outwardIssue"])
        if link.get("inwardIssue"):
            add(str(kind.get("inward") or "relates to"), link["inwardIssue"])
    for sub in fields.get("subtasks") or []:
        add("subtask", sub)
    return out


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _latest_user_text(messages: Messages) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return _message_text(message)
    return ""


def _message_text(message: Message) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
