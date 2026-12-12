"""Who may invoke the agent from Jira: the ingress's fail-closed authorizer.

The order is fixed (spec, Ingress handling step 6): an account that is not a plain ``atlassian``
user account — a Jira Service Management ``customer``, an ``app``, or a type nobody can tell — is
refused whichever list it is on. Then any one grant suffices: the static allow-list (the profile's
``allowed_jira_accounts`` plus the ingress secret's ``allowed_accounts``), an enabled Person whose
Atlassian account it is, or membership of an ``allowed_jira_groups`` group (by name or group id).

Every lookup fails closed: an account type that cannot be read or fetched denies, a people
directory error leaves the directory grant ungranted (``PeopleDirectory`` never caches errors),
and a group lookup error leaves the group grant ungranted. The Jira lookups use the ingress
secret's read-only ``api_token`` through the shared client with a single short attempt, because
the webhook is waiting.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from strandly.ops import people
from strandly.ops.jira import JiraClient, JiraSite

logger = logging.getLogger(__name__)

# The only account type that may invoke the agent (Jira also has ``app``, ``customer``, ``unknown``).
USER_ACCOUNT_TYPE = "atlassian"
# The read-only lookups run while Jira waits for the webhook answer: one attempt, short timeout.
LOOKUP_TIMEOUT_SECONDS = 5.0
LOOKUP_ATTEMPTS = 1

# Short-TTL per-container cache of an account's groups (names and ids), like the poller's org
# membership cache: a burst of mentions by one person costs one lookup. Errors are never cached,
# so one failed lookup cannot lock a member out for a whole TTL window.
_GROUP_CACHE: dict[str, tuple[float, frozenset[str]]] = {}
_GROUP_CACHE_TTL_SECONDS = 300.0
_GROUP_CACHE_MAX_ENTRIES = 512


@dataclass(frozen=True)
class Decision:
    """The authorization answer, and the author's Person when the prompt may introduce them."""

    granted: bool
    reason: str
    person: people.Person | None = None


def reset_cache() -> None:
    """Drop every cached group lookup (tests)."""
    _GROUP_CACHE.clear()


def allowed_accounts(profile_accounts: Iterable[str], secrets: Mapping[str, str]) -> frozenset[str]:
    """The static allow-list: the profile's accounts plus the secret's comma-separated fallback."""
    raw = secrets.get("allowed_accounts") or ""
    from_secret = (a.strip() for a in raw.split(","))
    return frozenset(a for a in (*profile_accounts, *from_secret) if a)


def lookup_client(site: JiraSite, secrets: Mapping[str, str]) -> JiraClient | None:
    """A client for the read-only lookups, or ``None`` without an ``api_token`` in the secret."""
    token = (secrets.get("api_token") or "").strip()
    if not token:
        return None
    return JiraClient(site, token, timeout=LOOKUP_TIMEOUT_SECONDS, max_attempts=LOOKUP_ATTEMPTS)


def account_type(account: Mapping[str, Any], client: JiraClient | None) -> str | None:
    """The account's ``accountType``: from the (signed) payload, else Jira. ``None`` when unknown."""
    value = account.get("accountType")
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    if client is None:
        logger.warning("jira ingress: no accountType in the payload and no api_token to look it up")
        return None
    try:
        fetched = client.get_user(str(account.get("accountId") or "")).get("accountType")
    except Exception as e:  # noqa: BLE001 — fail closed: an unverifiable account type denies
        logger.warning("jira ingress: account type lookup failed: %s", e)
        return None
    return fetched.strip().lower() if isinstance(fetched, str) and fetched.strip() else None


def in_allowed_group(account_id: str, groups: Iterable[str], client: JiraClient | None) -> bool:
    """Whether ``account_id`` belongs to any of ``groups`` (matched by name or group id). Fail-closed."""
    wanted = frozenset(g for g in groups if g)
    if not wanted or client is None:
        return False
    now = time.monotonic()
    cached = _GROUP_CACHE.get(account_id)
    if cached is not None and cached[0] > now:
        member_of = cached[1]
    else:
        try:
            found = client.user_groups(account_id)
        except Exception as e:  # noqa: BLE001 — fail closed: ANY uncertainty denies the group path
            logger.warning("jira ingress: group lookup for %s failed: %s", account_id, e)
            return False
        member_of = frozenset(
            str(g[field]) for g in found for field in ("name", "groupId") if g.get(field)
        )
        if len(_GROUP_CACHE) >= _GROUP_CACHE_MAX_ENTRIES:
            _GROUP_CACHE.clear()
        _GROUP_CACHE[account_id] = (now + _GROUP_CACHE_TTL_SECONDS, member_of)
    return bool(member_of & wanted)


def authorize(
    account: Mapping[str, Any],
    *,
    allowed: frozenset[str],
    groups: Iterable[str],
    directory: people.PeopleDirectory,
    client: JiraClient | None,
) -> Decision:
    """Decide whether the author ``account`` (a webhook user object) may invoke the agent.

    ``client`` (``None`` without an ``api_token``) is used only when the payload omits the account
    type or a group grant is needed. The Person row is looked up even for an allow-listed author:
    it is what tells the prompt who they are.
    """
    account_id = str(account.get("accountId") or "").strip()
    if not account_id:
        return Decision(False, "no account id")
    resolved = account_type(account, client)
    if resolved != USER_ACCOUNT_TYPE:
        return Decision(False, f"account type {resolved or 'unknown'}")
    person = directory.introduces(directory.find_by_atlassian(account_id))
    if account_id in allowed:
        return Decision(True, "allow-list", person)
    if person is not None:
        return Decision(True, "people directory", person)
    if in_allowed_group(account_id, groups, client):
        return Decision(True, "group", None)
    return Decision(False, "no grant")
