"""Hermetic tests for ``JiraContextInjector`` (Jira work items a turn references, into the model's input).

A real ``Agent`` over a scripted model, with ``fake_jira`` standing in for Jira Cloud: the work item
lands in the model's input as an injected block; anything not on this site or not in a managed
project never reaches Jira at all.
"""

from __future__ import annotations

from typing import Any

import pytest
from strands import Agent

from fake_jira import CLOUD_ID, HOST, adf
from scripted_model import ScriptedModel
from strandly.core.agent import build_agent
from strandly.core.config import Config, JiraSettings
from strandly.core.context import RuntimeContext
from strandly.ops.jira import JiraSite
from strandly.plugins.jira_context.plugin import JiraContextInjector


class _Recording(ScriptedModel):
    """Records each call's messages."""

    def __init__(self, *responses: list[dict[str, Any]]) -> None:
        super().__init__(*responses)
        self.calls: list[Any] = []

    async def stream(self, messages, tool_specs=None, system_prompt=None, *args, **kwargs):  # type: ignore[override]
        self.calls.append(messages)
        async for ev in super().stream(messages, tool_specs, system_prompt, *args, **kwargs):
            yield ev


def _settings() -> JiraSettings:
    return JiraSettings(site=JiraSite(HOST, CLOUD_ID), token="tok", managed_projects={"PAY": ("o/r",)})


def _issue(key: str = "PAY-1", project: str = "PAY") -> dict[str, Any]:
    return {
        "key": key,
        "fields": {
            "summary": "Refunds double-charge",
            "description": adf("Customers are charged twice on refund."),
            "status": {"name": "In Progress"},
            "project": {"key": project},
            "parent": {"key": "PAY-10", "fields": {"summary": "Refunds epic", "status": {"name": "To Do"}}},
            "issuelinks": [
                {
                    "type": {"outward": "blocks", "inward": "is blocked by"},
                    "outwardIssue": {"key": "OPS-9", "fields": {"summary": "Ledger fix", "status": {"name": "Done"}}},
                }
            ],
            "subtasks": [{"key": "PAY-2", "fields": {"summary": "Add test", "status": {"name": "To Do"}}}],
        },
    }


def _serve(fake_jira, key: str = "PAY-1", project: str = "PAY") -> None:
    fake_jira.on("GET", f"/rest/api/3/issue/{key}", _issue(key, project))
    fake_jira.on(
        "GET",
        f"/rest/api/3/issue/{key}/comment",
        {"comments": [{"author": {"displayName": "Ana"}, "body": adf("Repro on staging.")}], "total": 1},
    )


async def _run(prompt: str, **state: Any) -> str:
    model = _Recording()
    agent = Agent(model=model, plugins=[JiraContextInjector(_settings())], callback_handler=None)
    await agent.invoke_async(prompt, invocation_state=state or None)
    return str(model.calls[0][-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [f"look at https://{HOST}/browse/PAY-1.", "fix PAY-1 please", "(pay-1 is old) PAY-1"])
async def test_referenced_work_item_reaches_the_model(fake_jira, prompt):
    _serve(fake_jira)

    seen = await _run(prompt)

    assert "<jira-context>" in seen
    for text in (
        "Refunds double-charge",
        "Customers are charged twice on refund.",
        "In Progress",
        "Ana",
        "Repro on staging.",
        "PAY-2: Add test",
        "PAY-10: Refunds epic",
    ):
        assert text in seen
    # A linked item outside the managed projects is not shown at all.
    assert "OPS-9" not in seen and "Ledger fix" not in seen
    # Linked items are listed, never fetched; each referenced item is fetched once.
    assert {r.path for r in fake_jira.requests} == {"/rest/api/3/issue/PAY-1", "/rest/api/3/issue/PAY-1/comment"}
    assert not fake_jira.writes


@pytest.mark.asyncio
async def test_jira_url_from_the_payload_reaches_the_model(fake_jira):
    _serve(fake_jira)

    seen = await _run("handle this", jiraUrl=f"https://{HOST}/browse/PAY-1")

    assert "Refunds double-charge" in seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt",
    [
        "see OPS-9",  # unmanaged project
        "see XPAY-1 and PAY-12a and PAY-0",  # lookalikes (PAY-0 is not a key)
        "see https://other.atlassian.net/browse/PAY-1",  # another site
        "see https://github.com/o/r/blob/PAY-1/x and https://example.com/PAY-1",  # keys inside other URLs
        f"see https://{HOST}/browse/OPS-9",  # this site, unmanaged project
    ],
)
async def test_unrecognised_references_fetch_nothing(fake_jira, prompt):
    seen = await _run(prompt)

    assert fake_jira.requests == []
    assert "<jira-context>" not in seen


@pytest.mark.asyncio
async def test_item_moved_out_of_a_managed_project_injects_nothing(fake_jira):
    _serve(fake_jira, project="OPS")

    seen = await _run("fix PAY-1")

    assert "<jira-context>" not in seen and "Refunds" not in seen
    assert [r.path for r in fake_jira.requests] == ["/rest/api/3/issue/PAY-1"]


@pytest.mark.asyncio
async def test_fetch_failure_degrades_to_no_context(fake_jira):
    fake_jira.on("GET", "/rest/api/3/issue/PAY-1", {"errorMessages": ["boom"]}, status=500)
    _serve(fake_jira, key="PAY-3")

    seen = await _run("PAY-1 and PAY-3")

    assert "PAY-3" in seen and "<jira-context>" in seen
    assert "/rest/api/3/issue/PAY-1/comment" not in {r.path for r in fake_jira.requests}


@pytest.mark.asyncio
async def test_items_per_turn_are_capped(fake_jira):
    for n in range(1, 9):
        _serve(fake_jira, key=f"PAY-{n}")

    await _run(" ".join(f"PAY-{n}" for n in range(1, 9)) + " PAY-1")

    fetched = {r.path for r in fake_jira.requests if not r.path.endswith("/comment")}
    assert len(fetched) == 5


_JIRA = {
    "STRANDLY_JIRA_HOST": HOST,
    "STRANDLY_JIRA_CLOUD_ID": CLOUD_ID,
    "STRANDLY_JIRA_MANAGED_PROJECTS": '{"PAY": ["o/r"]}',
}


@pytest.mark.asyncio
@pytest.mark.parametrize("token, fetched", [("tok", True), (None, False)])
async def test_built_agent_has_the_plugin_only_with_the_credential(fake_jira, tmp_path, token, fetched):
    _serve(fake_jira)
    values = dict(_JIRA, **({"STRANDLY_JIRA_TOKEN": token} if token else {}))
    model = _Recording()
    agent = await build_agent(Config(values=values), RuntimeContext(cwd=str(tmp_path)), model=model)

    await agent.invoke_async("fix PAY-1")

    assert bool(fake_jira.requests) is fetched
    assert ("Refunds double-charge" in str(model.calls[0][-1])) is fetched
