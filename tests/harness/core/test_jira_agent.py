"""The agent with and without Jira (Seam 3): ``use_jira`` and its prompt, the startup identity
check, the Jira requester's introduction, and a scripted run that replies on the work item."""

from __future__ import annotations

import json

import pytest

from fake_jira import BOT_ACCOUNT_ID, CLOUD_ID, HOST
from scripted_model import ScriptedModel, text_events, tool_use_events
from strandly.core.agent import build_agent
from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.serve.cache import agent_cache_key

REQUESTER = "712020:aaaaaaaa-0000-0000-0000-000000000001"
OTHER = "712020:bbbbbbbb-0000-0000-0000-000000000002"
JIRA = {
    "STRANDLY_JIRA_TOKEN": "jira-token",
    "STRANDLY_JIRA_HOST": HOST,
    "STRANDLY_JIRA_CLOUD_ID": CLOUD_ID,
    "STRANDLY_JIRA_ACCOUNT_ID": BOT_ACCOUNT_ID,
    "STRANDLY_JIRA_MANAGED_PROJECTS": json.dumps({"PAY": ["acme/pay"], "OPS": ["acme/ops", "acme/infra"]}),
}
URL = f"https://{HOST}/browse/PAY-7"


@pytest.fixture(autouse=True)
def _fresh_identity_cache(monkeypatch):
    from strandly.tools import jira as jira_tool

    monkeypatch.setattr(jira_tool, "_self_account_cache", {})


def _jira_event(account: str = REQUESTER, name: str = "Ann Example", **person: str) -> dict[str, str]:
    return {
        "triggerSource": f"jira:{account}",
        "jiraAccountId": account,
        "jiraDisplayName": name,
        "jiraUrl": URL,
        **person,
    }


@pytest.mark.asyncio
async def test_use_jira_and_its_prompt_exist_only_with_the_jira_credential(fake_model, fake_jira, tmp_path):
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})

    with_jira = await build_agent(Config(values=JIRA), RuntimeContext(cwd=str(tmp_path)), model=fake_model)
    without = await build_agent(Config(values={}), RuntimeContext(cwd=str(tmp_path)), model=fake_model)

    assert "use_jira" in with_jira.tool_names
    prompt = str(with_jira.system_prompt)
    assert "`use_jira`" in prompt and "`PAY` → `acme/pay`" in prompt
    assert "use_jira" not in without.tool_names and "use_jira" not in str(without.system_prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status", "error"),
    [
        ({"accountId": OTHER}, 200, "does not match"),
        ({"errorMessages": ["Unauthorized"]}, 401, "Cannot verify"),
        ({}, 200, "Cannot verify"),
    ],
)
async def test_startup_refuses_a_token_that_is_not_the_configured_account(
    fake_model, fake_jira, tmp_path, answer, status, error
):
    fake_jira.on("GET", "/rest/api/3/myself", answer, status=status)

    with pytest.raises(ValueError, match=error):
        await build_agent(Config(values=JIRA), RuntimeContext(cwd=str(tmp_path)), model=fake_model)


@pytest.mark.asyncio
async def test_without_a_configured_account_id_no_identity_call_is_made(fake_model, fake_jira, tmp_path):
    values = {k: v for k, v in JIRA.items() if k != "STRANDLY_JIRA_ACCOUNT_ID"}

    agent = await build_agent(Config(values=values), RuntimeContext(cwd=str(tmp_path)), model=fake_model)

    assert "use_jira" in agent.tool_names
    assert fake_jira.calls("GET", "/rest/api/3/myself") == []


@pytest.mark.asyncio
async def test_a_jira_run_introduces_its_requester_credits_their_github_login_and_routes(
    fake_model, fake_jira, tmp_path
):
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})
    event = _jira_event(personId="ann", personName="Ann", personGithub="ann-gh")

    agent = await build_agent(Config(values=JIRA), RuntimeContext(cwd=str(tmp_path), event=event), model=fake_model)

    prompt = str(agent.system_prompt)
    assert "Ann Example" in prompt and f"[~accountid:{REQUESTER}]" in prompt
    assert "**Requested by:** @ann-gh" in prompt
    assert "Project `PAY`'s managed repositories: `acme/pay`." in prompt


@pytest.mark.asyncio
async def test_a_requester_without_a_github_login_is_credited_by_name_and_work_item(fake_model, fake_jira, tmp_path):
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})

    agent = await build_agent(Config(values=JIRA), RuntimeContext(cwd=str(tmp_path), event=_jira_event()), model=fake_model)

    assert f"**Requested by:** Ann Example via PAY-7 ({URL})" in str(agent.system_prompt)


@pytest.mark.asyncio
async def test_two_requesters_on_one_work_item_never_share_a_cached_prompt(fake_model, fake_jira, tmp_path):
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})
    session = "jira-example-12345678-pay-7"
    ann = RuntimeContext(cwd=str(tmp_path), session_id=session, event=_jira_event())
    bob = RuntimeContext(cwd=str(tmp_path), session_id=session, event=_jira_event(OTHER, "Bob Other"))

    assert agent_cache_key(ann) != agent_cache_key(bob)
    assert agent_cache_key(ann) == agent_cache_key(RuntimeContext(session_id=session, event=_jira_event()))
    bob_prompt = str((await build_agent(Config(values=JIRA), bob, model=fake_model)).system_prompt)
    assert "Bob Other" in bob_prompt and "Ann Example" not in bob_prompt


@pytest.mark.asyncio
async def test_a_jira_payload_without_the_credential_changes_nothing(fake_model, tmp_path):
    agent = await build_agent(Config(values={}), RuntimeContext(cwd=str(tmp_path), event=_jira_event()), model=fake_model)

    prompt = str(agent.system_prompt)
    assert "Ann Example" not in prompt and "use_jira" not in prompt


@pytest.mark.asyncio
async def test_a_scripted_jira_run_replies_with_one_comment_on_the_work_item(fake_jira, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake_jira.on("GET", "/rest/api/3/myself", {"accountId": BOT_ACCOUNT_ID})
    fake_jira.on("GET", "/rest/api/3/issue/PAY-7", {"key": "PAY-7", "fields": {"project": {"key": "PAY"}}})
    fake_jira.on("POST", "/rest/api/3/issue/PAY-7/comment", {"id": "500"}, status=201)
    reply = {"action": "add_comment", "issue_key": "PAY-7", "body": f"[~accountid:{REQUESTER}] Fixed in acme/pay#3."}
    model = ScriptedModel(tool_use_events("use_jira", "t1", json.dumps(reply)), text_events("Replied on PAY-7."))

    agent = await build_agent(Config(values=JIRA), RuntimeContext(cwd=str(tmp_path), event=_jira_event()), model=model)
    await agent.invoke_async("Ann Example asked on PAY-7: please fix the rounding")

    [comment] = fake_jira.writes
    assert comment.path == "/rest/api/3/issue/PAY-7/comment"
    assert comment.json["body"]["content"][0]["content"][0] == {"type": "mention", "attrs": {"id": REQUESTER}}
