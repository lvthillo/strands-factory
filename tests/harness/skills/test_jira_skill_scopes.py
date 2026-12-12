"""Guard: Jira reaches exactly the skills that act on a work item.

The work-item skills must be allowed `use_jira` (a skill scope without it can't read or reply on the
work item), the `jira` etiquette skill must load, and the PR-focused skills stay GitHub-only.
"""

from __future__ import annotations

import pytest
from strands.vended_plugins.skills import Skill

from strandly.skills.loader import builtin_skills_dir

_WORK_ITEM_SKILLS = ["triage", "first-response", "implement", "bug-verify"]
_PR_SKILLS = ["code-review", "dependabot-review", "release-notes", "integration-review"]


def _skill(name: str) -> Skill:
    return Skill.from_file(builtin_skills_dir() / name, strict=True)


@pytest.mark.parametrize("name", _WORK_ITEM_SKILLS)
def test_work_item_skills_allow_use_jira(name):
    assert "use_jira" in _skill(name).allowed_tools


@pytest.mark.parametrize("name", _PR_SKILLS)
def test_pr_skills_do_not_allow_use_jira(name):
    assert "use_jira" not in _skill(name).allowed_tools


def test_jira_etiquette_skill_loads_and_can_write_to_jira():
    skill = _skill("jira")
    assert skill.name == "jira"
    assert "use_jira" in skill.allowed_tools
