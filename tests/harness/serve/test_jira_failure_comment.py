"""The runtime's failure comment on a Jira-triggered run (Jira's stand-in for the 😕 reaction).

A failed run leaves exactly one short comment on its work item, mentioning the requester; a
completed or cancelled run, or a run that is not from Jira, leaves nothing.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from fake_jira import CLOUD_ID, HOST
from strandly.core.config import Config

REQUESTER = "712020:aaaaaaaa-0000-0000-0000-000000000001"
URL = f"https://{HOST}/browse/PAY-7"
JIRA = {
    "STRANDLY_JIRA_TOKEN": "jira-token",
    "STRANDLY_JIRA_HOST": HOST,
    "STRANDLY_JIRA_CLOUD_ID": CLOUD_ID,
    "STRANDLY_JIRA_MANAGED_PROJECTS": json.dumps({"PAY": ["acme/pay"]}),
}
COMMENTS = "/rest/api/3/issue/PAY-7/comment"


def _payload(session: str, **extra: str) -> dict[str, str]:
    return {
        "prompt": "fix it",
        "sessionId": session,
        "triggerSource": f"jira:{REQUESTER}",
        "jiraAccountId": REQUESTER,
        "jiraUrl": URL,
        **extra,
    }


def _app(monkeypatch, gen_factory, values=None):
    pytest.importorskip("bedrock_agentcore")
    import strandly.serve.agentcore_app as ac

    def fake_run_turn(config, user_input, ctx, *, cancel_signal=None, **_):
        return gen_factory(cancel_signal)

    monkeypatch.setattr(ac, "run_turn", fake_run_turn)
    return ac.build_app(Config(values=JIRA if values is None else values)).handlers["main"]


def _failing(cancel_signal):
    async def gen():
        raise ValueError("boom")
        yield  # pragma: no cover — makes this an async generator

    return gen()


def _completing(cancel_signal):
    async def gen():
        from strandly.core.events import HarnessEvent

        yield HarnessEvent(kind="text", text="answered")
        yield HarnessEvent(kind="done", data={})

    return gen()


async def _status(invoke, task_id: str, want: str) -> None:
    for _ in range(500):
        poll = await invoke({"action": "poll", "taskId": task_id})
        if poll["status"] == want:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"run never reached {want}: {poll}")


async def _settle(fake, count: int) -> None:
    """Wait for the comment's thread hop, then give a stray second post the chance to show up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while len(fake.calls("POST", COMMENTS)) < count and loop.time() < deadline:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)


def _managed(fake) -> None:
    fake.on("GET", "/rest/api/3/issue/PAY-7", {"key": "PAY-7", "fields": {"project": {"key": "PAY"}}})
    fake.on("POST", COMMENTS, {"id": "900"}, status=201)


@pytest.mark.asyncio
async def test_a_failed_jira_run_posts_exactly_one_failure_comment(monkeypatch, fake_jira):
    _managed(fake_jira)
    invoke = _app(monkeypatch, _failing)

    run = await invoke(_payload("jira-s-fail"))
    await _status(invoke, run["taskId"], "failed")
    await _settle(fake_jira, 1)

    [comment] = fake_jira.writes
    assert comment.path == COMMENTS
    first = comment.json["body"]["content"][0]["content"]
    assert first[0] == {"type": "mention", "attrs": {"id": REQUESTER}}
    assert "boom" not in json.dumps(comment.json)  # the error itself stays internal


@pytest.mark.asyncio
async def test_a_completed_jira_run_posts_nothing(monkeypatch, fake_jira):
    _managed(fake_jira)
    invoke = _app(monkeypatch, _completing)

    run = await invoke(_payload("jira-s-ok"))
    await _status(invoke, run["taskId"], "completed")
    await _settle(fake_jira, 0)

    assert fake_jira.requests == []


@pytest.mark.asyncio
async def test_a_cancelled_jira_run_posts_nothing(monkeypatch, fake_jira):
    _managed(fake_jira)
    started = asyncio.Event()

    def stopped_then_raising(cancel_signal):
        async def gen():
            from strandly.core.events import HarnessEvent

            yield HarnessEvent(kind="text", text="working")
            started.set()
            while not cancel_signal.is_set():
                await asyncio.sleep(0)
            raise RuntimeError("interrupted by the stop")

        return gen()

    invoke = _app(monkeypatch, stopped_then_raising)
    run = await invoke(_payload("jira-s-stop"))
    await asyncio.wait_for(started.wait(), 5)
    await invoke({"action": "cancel", "sessionId": "jira-s-stop"})
    await _status(invoke, run["taskId"], "cancelled")
    await _settle(fake_jira, 0)

    assert fake_jira.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "values"),
    [
        ({"prompt": "x", "sessionId": "s-cli"}, None),  # not a Jira run
        (_payload("jira-s-other", jiraUrl="https://evil.atlassian.net/browse/PAY-7"), None),  # another site
        (_payload("jira-s-off"), {}),  # no Jira credential
    ],
)
async def test_no_failure_comment_outside_a_jira_run_on_the_own_site(monkeypatch, fake_jira, payload, values):
    _managed(fake_jira)
    invoke = _app(monkeypatch, _failing, values)

    run = await invoke(payload)
    await _status(invoke, run["taskId"], "failed")
    await _settle(fake_jira, 0)

    assert fake_jira.requests == []


@pytest.mark.asyncio
async def test_a_failing_failure_comment_never_breaks_the_run(monkeypatch, fake_jira):
    fake_jira.on("GET", "/rest/api/3/issue/PAY-7", {"key": "PAY-7", "fields": {"project": {"key": "PAY"}}})
    fake_jira.on("POST", COMMENTS, {"errorMessages": ["nope"]}, status=500)
    invoke = _app(monkeypatch, _failing)

    run = await invoke(_payload("jira-s-500"))
    await _status(invoke, run["taskId"], "failed")
    await _settle(fake_jira, 1)

    poll = await invoke({"action": "poll", "taskId": run["taskId"]})
    assert poll["status"] == "failed" and "boom" in poll["error"]


@pytest.mark.asyncio
async def test_no_failure_comment_with_a_token_for_another_account(monkeypatch, fake_jira):
    from strandly.tools import jira as jira_tool

    monkeypatch.setattr(jira_tool, "_self_account_cache", {})
    _managed(fake_jira)
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": "712020:someone-else"})
    invoke = _app(monkeypatch, _failing, {**JIRA, "STRANDLY_JIRA_ACCOUNT_ID": "712020:the-bot"})

    run = await invoke(_payload("jira-s-wrong-token"))
    await _status(invoke, run["taskId"], "failed")
    await _settle(fake_jira, 1)

    assert fake_jira.writes == []
