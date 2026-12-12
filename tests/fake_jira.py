"""A fake Jira Cloud behind ``strandly.ops.jira._transport`` — the one Jira test seam.

Install it with the ``fake_jira`` fixture (``tests/conftest.py``), register canned answers per
method + path, and assert on what Jira received::

    def test_reply(fake_jira):
        fake_jira.on("GET", "/rest/api/3/issue/PAY-1", {"key": "PAY-1", "fields": {...}})
        fake_jira.on("POST", "/rest/api/3/issue/PAY-1/comment", {"id": "10001"}, status=201)
        ...
        [post] = fake_jira.calls("POST")
        assert post.json["body"]["type"] == "doc"

Paths are matched exactly against the path after ``/ex/jira/<cloudId>`` (no query string), or by a
compiled regex. Several answers registered for one route are served in order and the last one
repeats (so ``on(..., status=429)`` then ``on(..., {...})`` is a throttle then a success). A request
nobody registered answers 404, and a request to any host but the gateway fails the test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from strandly.ops.jira import JIRA_GATEWAY, JiraResponse

CLOUD_ID = "11111111-2222-3333-4444-555555555555"
HOST = "example.atlassian.net"
BOT_ACCOUNT_ID = "712020:00000000-0000-0000-0000-00000000b07"


@dataclass(frozen=True)
class Request:
    """One request Jira received."""

    method: str
    url: str
    path: str
    params: dict[str, list[str]]
    headers: Mapping[str, str]
    json: Any = None


@dataclass
class _Route:
    method: str
    path: str | re.Pattern[str]
    answers: list[Any] = field(default_factory=list)

    def matches(self, method: str, path: str) -> bool:
        if self.method != method:
            return False
        if isinstance(self.path, re.Pattern):
            return bool(self.path.fullmatch(path))
        return self.path == path


class FakeJira:
    """Records every request; answers from registered routes (404 otherwise)."""

    def __init__(self, cloud_id: str = CLOUD_ID) -> None:
        self.cloud_id = cloud_id
        self.requests: list[Request] = []
        self._routes: list[_Route] = []

    def on(
        self,
        method: str,
        path: str | re.Pattern[str],
        body: Any = None,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        handler: Callable[[Request], tuple[int, Any]] | None = None,
    ) -> FakeJira:
        """Register one answer: a JSON ``body`` with ``status``, or ``handler(request) -> (status, body)``."""
        route = next(
            (r for r in self._routes if r.method == method.upper() and r.path == path), None
        )
        if route is None:
            route = _Route(method.upper(), path)
            self._routes.append(route)
        route.answers.append(handler or (status, body, dict(headers or {})))
        return self

    def calls(self, method: str | None = None, path: str | None = None) -> list[Request]:
        """The recorded requests, optionally filtered by method and exact path."""
        return [
            r
            for r in self.requests
            if (method is None or r.method == method.upper()) and (path is None or r.path == path)
        ]

    @property
    def writes(self) -> list[Request]:
        return [r for r in self.requests if r.method != "GET"]

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> JiraResponse:
        prefix = f"{JIRA_GATEWAY}/{self.cloud_id}"
        assert url.startswith(prefix + "/"), f"request left the Jira gateway: {url}"
        parts = urlsplit(url)
        path = parts.path[len(urlsplit(prefix).path):]
        payload = json.loads(body) if body else None
        request = Request(method, url, path, parse_qs(parts.query), dict(headers), payload)
        self.requests.append(request)
        route = next((r for r in self._routes if r.matches(method, path)), None)
        if route is None or not route.answers:
            return _response(404, {"errorMessages": [f"fake Jira has no route for {method} {path}"]})
        answer = route.answers.pop(0) if len(route.answers) > 1 else route.answers[0]
        if callable(answer):
            status, out = answer(request)
            return _response(status, out)
        status, out, extra = answer
        return _response(status, out, extra)


def _response(status: int, body: Any, headers: Mapping[str, str] | None = None) -> JiraResponse:
    raw = b"" if body is None else json.dumps(body).encode()
    return JiraResponse(status, {k.lower(): v for k, v in (headers or {}).items()}, raw)


def adf(*paragraphs: str, mention: str | None = None) -> dict[str, Any]:
    """A small ADF document: one paragraph per string, the first one prefixed by a mention."""
    content: list[dict[str, Any]] = []
    for n, text in enumerate(paragraphs or ("",)):
        nodes: list[dict[str, Any]] = []
        if n == 0 and mention:
            nodes += [{"type": "mention", "attrs": {"id": mention, "text": "@Bot"}}, {"type": "text", "text": " "}]
        if text:
            nodes.append({"type": "text", "text": text})
        content.append({"type": "paragraph", "content": nodes})
    return {"type": "doc", "version": 1, "content": content}
