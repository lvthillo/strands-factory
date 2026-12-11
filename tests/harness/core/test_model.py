"""The model strings resolve to the models and efforts production runs.

``create_harness`` builds every model string; Strandly's own strings are Nova 2 Lite on Converse
(``BedrockModel``), and a ``bedrock/`` Claude string a chat may choose becomes ``AnthropicModel`` on
Anthropic's Bedrock client. These tests resolve strings the way it does (``resolve_model`` with the
default caching), so they pin what the deployed agent runs.
"""

from __future__ import annotations

import anthropic
import pytest
from strands.models import BedrockModel
from strands.models.anthropic import AnthropicModel
from strands_harness.models import resolve_model, resolve_web_fetch_model

from strandly.core.config import Config
from strandly.core.constants import (
    DEFAULT_MODEL,
    EFFORT_DEFAULT,
    MODEL_TIER_DEFAULT,
    MODEL_TIERS,
    WEB_FETCH_MODEL,
)

NOVA_ID = "global.amazon.nova-2-lite-v1:0"
OPUS = "bedrock/global.anthropic.claude-opus-5-5"

_ENDPOINT_VARS = (
    "ANTHROPIC_BEDROCK_BASE_URL",
    "AWS_ENDPOINT_URL_BEDROCK_RUNTIME",
    "AWS_ENDPOINT_URL",
)


@pytest.fixture(autouse=True)
def _region(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    for name in _ENDPOINT_VARS:
        monkeypatch.delenv(name, raising=False)


def _claude(model: str, effort: str) -> AnthropicModel:
    built = resolve_model(model, DEFAULT_MODEL, effort=effort, caching=True)  # type: ignore[arg-type]
    assert isinstance(built, AnthropicModel)
    assert isinstance(built.client, anthropic.AsyncAnthropicBedrock)
    return built


def _nova(model: str, effort: str) -> BedrockModel:
    built = resolve_model(model, DEFAULT_MODEL, effort=effort, caching=True)  # type: ignore[arg-type]
    assert isinstance(built, BedrockModel)
    return built


def test_default_model_is_nova_2_lite_at_medium_effort():
    config = Config(values={})
    assert config.model == DEFAULT_MODEL == f"bedrock/{NOVA_ID}"
    assert config.effort == EFFORT_DEFAULT == "medium"
    settings = _nova(config.model, config.effort).get_config()
    assert settings["model_id"] == NOVA_ID
    assert settings["additional_request_fields"] == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "medium"}
    }
    assert settings["cache_config"].strategy == "auto"
    assert settings["context_window_limit"] == 1_000_000


@pytest.mark.parametrize(
    "model_id,effort",
    [
        ("global.anthropic.claude-opus-5-5", "medium"),
        ("global.anthropic.claude-fable-5-2", "max"),
        ("global.anthropic.claude-fable-5-2", "off"),
        ("global.anthropic.claude-haiku-5-5", "off"),
    ],
)
def test_bedrock_claude_matches_the_anthropic_path(monkeypatch, model_id, effort):
    """Bedrock Claude gets the request the Anthropic API would, on the Bedrock client."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    direct = resolve_model(f"anthropic/{model_id}", DEFAULT_MODEL, effort=effort, caching=True)  # type: ignore[arg-type]
    assert _claude(f"bedrock/{model_id}", effort).get_config() == direct.get_config()


def test_auto_effort_is_the_vendor_default():
    assert _claude("bedrock/global.anthropic.claude-fable-5-2", "auto").get_config()["params"][
        "output_config"
    ] == {"effort": "high"}
    assert _claude(OPUS, "auto").get_config()["params"]["output_config"] == {"effort": "medium"}


def test_unsupported_effort_raises():
    with pytest.raises(ValueError, match="not supported"):
        _claude(OPUS, "minimal")
    with pytest.raises(ValueError, match="Unknown effort"):
        _claude(OPUS, "huge")
    # Nova 2 stops at high: a Claude-era STRANDLY_EFFORT is refused, not silently clamped.
    for effort in ("xhigh", "max"):
        with pytest.raises(ValueError, match="not supported"):
            _nova(DEFAULT_MODEL, effort)


def test_strandly_model_and_effort_override_the_default():
    assert Config(values={"STRANDLY_MODEL": "  "}).model == DEFAULT_MODEL
    assert Config(values={"STRANDLY_MODEL": " bedrock/x "}).model == "bedrock/x"
    assert Config(values={"STRANDLY_EFFORT": " "}).effort == EFFORT_DEFAULT
    assert Config(values={"STRANDLY_EFFORT": " high "}).effort == "high"


def test_a_bare_bedrock_claude_id_takes_the_anthropic_client():
    assert (
        _claude("anthropic.claude-fable-5-2", "auto").get_config()["model_id"]
        == "anthropic.claude-fable-5-2"
    )


def test_region_resolves_like_bedrock_model(monkeypatch):
    import boto3

    monkeypatch.setattr(boto3.Session, "region_name", property(lambda self: "eu-west-1"))
    assert _claude(OPUS, "auto").client.aws_region == "eu-west-1"
    monkeypatch.setattr(boto3.Session, "region_name", property(lambda self: None))
    assert _claude(OPUS, "auto").client.aws_region == "us-west-2"
    monkeypatch.delenv("AWS_REGION")
    assert _claude(OPUS, "auto").client.aws_region == "us-west-2"  # BedrockModel's default


def test_aws_endpoint_overrides_pass_through(monkeypatch):
    def base_url() -> str:
        return str(_claude(OPUS, "auto").client.base_url).rstrip("/")

    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://generic.example")
    assert base_url() == "https://generic.example"
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "https://runtime.example")
    assert base_url() == "https://runtime.example"
    monkeypatch.setenv("ANTHROPIC_BEDROCK_BASE_URL", "https://anthropic.example")
    assert base_url() == "https://anthropic.example"


def test_tiers():
    assert set(MODEL_TIERS) == {"default", "fast", "advanced"}
    assert MODEL_TIERS[MODEL_TIER_DEFAULT] == (None, None)

    fast = _nova(*MODEL_TIERS["fast"]).get_config()  # type: ignore[arg-type]
    assert fast["model_id"] == NOVA_ID
    assert "additional_request_fields" not in fast

    advanced = _nova(*MODEL_TIERS["advanced"]).get_config()  # type: ignore[arg-type]
    assert advanced["model_id"] == NOVA_ID
    assert advanced["additional_request_fields"] == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"}
    }


def test_web_fetch_summarizer_is_nova_2_lite_without_reasoning():
    summarizer = resolve_web_fetch_model(DEFAULT_MODEL, WEB_FETCH_MODEL)
    assert isinstance(summarizer, BedrockModel)
    config = summarizer.get_config()
    assert config["model_id"] == NOVA_ID
    assert "additional_request_fields" not in config
