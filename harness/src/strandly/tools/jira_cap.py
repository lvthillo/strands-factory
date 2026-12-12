"""The rolling 24-hour cap on ``use_jira`` writes, per deployment.

GitHub's write throttle counts the bot's own public events; Jira has no such feed, so every write
``use_jira`` is about to send is first recorded as one row in a DynamoDB table and the cap is the
number of rows in the last 24 hours. Row shape (shared with infra, which creates the table with a
TTL on ``expires_at``): ``pk="writes"``, ``sk="<ISO-8601 UTC timestamp>#<uuid4 hex>"``,
``expires_at=<now + 25 h>``; the count is a ``Select="COUNT"`` Query on ``sk >= <now - 24 h>``. The
runtime's role holds only ``PutItem`` and ``Query`` on it.

A write is recorded BEFORE it is counted and sent: its row goes in first, then the rows up to and
including it are counted, so of several runs racing for the last free slot only those whose rows
rank within the limit go. A refused or failed write still counts (the cap errs on fewer writes).

Fail behaviour: with a table configured, any DynamoDB error refuses the write (fail closed: an
uncounted write would make the cap meaningless exactly when something is misbehaving). With no
table configured (local development) writes are counted in process. ``STRANDLY_JIRA_THROTTLE_ENABLED
=false`` turns the cap off; ``STRANDLY_JIRA_THROTTLE_LIMIT`` sets it (default 50).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from strandly.core.config import Config, JiraSettings

logger = logging.getLogger(__name__)

WINDOW = timedelta(hours=24)
# Rows outlive the window by an hour so a row is never reaped while it still counts.
ROW_TTL = timedelta(hours=25)
PARTITION = "writes"

# The in-process fallback: timestamps of this process's writes (no table configured).
_local_writes: deque[float] = deque()
_local_lock = threading.Lock()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class WriteCap:
    """Reserves one write against the cap; :meth:`reserve` answers ``None`` or the refusal."""

    def __init__(
        self,
        settings: JiraSettings,
        dynamodb: Callable[[], Any] | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._dynamodb = dynamodb
        self._clock = clock

    def reserve(self) -> str | None:
        """Count the last 24 hours and record this write; the refusal text when it may not go."""
        settings = self._settings
        if not settings.throttle_enabled:
            return None
        limit = settings.throttle_limit
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        if settings.write_table and self._dynamodb is not None:
            try:
                client = self._dynamodb()
                own = _record(client, settings.write_table, now)
                # Rows ranked before this one, so ``used < limit`` is exactly "this row is in".
                used = _count(client, settings.write_table, now, upto=own) - 1
            except Exception as e:  # noqa: BLE001 — fail closed: an uncounted write is refused
                logger.warning("jira write cap: %s unavailable, refusing the write: %s", settings.write_table, e)
                return (
                    "The Jira write counter is unavailable, so the write was not sent (the cap "
                    "fails closed). Try again later."
                )
        else:
            used = self._local(now.timestamp(), limit)
        if used >= limit:
            return (
                f"Jira write cap reached ({used}/{limit} in the last 24 hours). This is a safety "
                "guardrail, not an error: it frees up as older writes age out. An operator can raise "
                "STRANDLY_JIRA_THROTTLE_LIMIT."
            )
        return None

    @staticmethod
    def _local(now: float, limit: int) -> int:
        with _local_lock:
            cutoff = now - WINDOW.total_seconds()
            while _local_writes and _local_writes[0] < cutoff:
                _local_writes.popleft()
            used = len(_local_writes)
            if used < limit:
                _local_writes.append(now)
            return used


def _count(client: Any, table: str, now: datetime, *, upto: str) -> int:
    """Rows in the window whose sort key ranks at or before ``upto`` (this write's own row)."""
    total = 0
    kwargs: dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "pk = :pk AND sk BETWEEN :since AND :own",
        "ExpressionAttributeValues": {
            ":pk": {"S": PARTITION},
            ":since": {"S": _iso(now - WINDOW)},
            ":own": {"S": upto},
        },
        "Select": "COUNT",
    }
    while True:
        page = client.query(**kwargs)
        total += int(page.get("Count") or 0)
        last = page.get("LastEvaluatedKey")
        if not last:
            return total
        kwargs["ExclusiveStartKey"] = last


def _record(client: Any, table: str, now: datetime) -> str:
    """Write this write's row; returns its sort key."""
    sk = f"{_iso(now)}#{uuid.uuid4().hex}"
    client.put_item(
        TableName=table,
        Item={
            "pk": {"S": PARTITION},
            "sk": {"S": sk},
            "expires_at": {"N": str(int((now + ROW_TTL).timestamp()))},
        },
    )
    return sk


def reset_local_writes() -> None:
    """Forget the in-process count (tests)."""
    with _local_lock:
        _local_writes.clear()


def dynamodb_factory(config: Config) -> Callable[[], Any]:
    """A lazy, cached DynamoDB client from the config's AWS session (no AWS work until first use)."""
    cache: dict[str, Any] = {}

    def client() -> Any:
        if "client" not in cache:
            session = config.boto_session()
            if session is not None:
                cache["client"] = session.client("dynamodb")
            else:
                import boto3

                cache["client"] = boto3.client("dynamodb", region_name=config.aws_region)
        return cache["client"]

    return client


__all__ = ["WriteCap", "dynamodb_factory", "reset_local_writes"]
