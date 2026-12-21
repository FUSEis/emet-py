from __future__ import annotations

from typing import Any

import pytest

from emet_sdk._envelope import MAX_TOKENS, _input_excludes_cache, build_envelope
from tests.fixtures import read
from tests.test_envelope import op, span, turn_of

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")


def usage_of(**attributes: Any) -> dict[str, int]:
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent")), span(2, 1, "chat", op("chat", **attributes)))
    )
    assert envelope is not None
    model = envelope["spans"][1]
    return {key: model[key] for key in TOKEN_FIELDS if key in model}


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 1204,
                "gen_ai.usage.output_tokens": 24,
                "gen_ai.usage.cache_read.input_tokens": 0,
                "gen_ai.usage.cache_write.input_tokens": 1024,
                "anthropic.usage.cache_creation.ephemeral_5m_input_tokens": 768,
                "anthropic.usage.cache_creation.ephemeral_1h_input_tokens": 256,
            },
            {
                "input_tokens": 180,
                "output_tokens": 24,
                "cache_read_tokens": 0,
                "cache_write_tokens": 1024,
                "cache_write_1h_tokens": 256,
            },
            id="anthropic-sdk",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "gcp.vertex_ai",
                "gen_ai.usage.input_tokens": 1204,
                "gen_ai.usage.cache_read.input_tokens": 0,
                "gen_ai.usage.cache_write.input_tokens": 1024,
            },
            {"input_tokens": 1204, "cache_read_tokens": 0, "cache_write_tokens": 1024},
            id="anthropic-sdk-on-vertex",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "aws.bedrock",
                "gen_ai.usage.input_tokens": 2300,
                "gen_ai.usage.cache_read.input_tokens": 2000,
                "gen_ai.usage.cache_write.input_tokens": 0,
            },
            {"input_tokens": 300, "cache_read_tokens": 2000, "cache_write_tokens": 0},
            id="anthropic-sdk-on-bedrock",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.system": "anthropic",
                "gen_ai.usage.input_tokens": 3228,
                "gen_ai.usage.cache_creation.input_tokens": 1024,
                "gen_ai.usage.cache_read.input_tokens": 2024,
                "gen_ai.usage.details.cache_write_tokens": 1024,
                "gen_ai.usage.details.cache_read_tokens": 2024,
            },
            {"input_tokens": 180, "cache_read_tokens": 2024, "cache_write_tokens": 1024},
            id="pydantic-ai-anthropic",
        ),
        pytest.param(
            {
                "gen_ai.system": "anthropic",
                "gen_ai.usage.input_tokens": 2204,
                "gen_ai.usage.details.cache_write_tokens": 1024,
                "gen_ai.usage.details.cache_read_tokens": 1000,
            },
            {"input_tokens": 180, "cache_read_tokens": 1000, "cache_write_tokens": 1024},
            id="pydantic-ai-details-only",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "bedrock",
                "gen_ai.usage.input_tokens": 500,
                "gen_ai.usage.cache_read.input_tokens": 400,
            },
            {"input_tokens": 100, "cache_read_tokens": 400},
            id="pydantic-ai-bedrock",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 11048,
                "gen_ai.usage.cache_read.input_tokens": 11041,
                "gen_ai.usage.cache_creation.input_tokens": 0,
            },
            {"input_tokens": 7, "cache_read_tokens": 11041, "cache_write_tokens": 0},
            id="openllmetry-anthropic",
        ),
        pytest.param(
            {
                "gen_ai.system": "Anthropic",
                "gen_ai.usage.input_tokens": 11048,
                "gen_ai.usage.cache_read_input_tokens": 11041,
                "gen_ai.usage.cache_creation_input_tokens": 0,
            },
            {"input_tokens": 7, "cache_read_tokens": 11041, "cache_write_tokens": 0},
            id="openllmetry-anthropic-older-names",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 7,
                "gen_ai.usage.cache_read.input_tokens": 11041,
            },
            {"input_tokens": 7, "cache_read_tokens": 11041},
            id="anthropic-input-reported-without-cache",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 150,
                "gen_ai.usage.cache_read.input_tokens": 100,
            },
            {"input_tokens": 50, "cache_read_tokens": 100},
            id="anthropic-input-at-least-its-cache-is-read-as-holding-it",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.cache_read.input_tokens": 100,
            },
            {"input_tokens": 0, "cache_read_tokens": 100},
            id="anthropic-input-equal-to-its-cache-is-read-as-holding-it",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 250,
                "gen_ai.usage.cache_read.input_tokens": 100,
            },
            {"input_tokens": 150, "cache_read_tokens": 100},
            id="anthropic-hand-written-span-that-counts-cache-in-input",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "gcp.vertex_ai",
                "gen_ai.usage.input_tokens": 7,
                "gen_ai.usage.cache_read.input_tokens": 11041,
            },
            {"input_tokens": 11048, "cache_read_tokens": 11041},
            id="vertex-input-reported-without-cache",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "openai",
                "gen_ai.usage.input_tokens": 2006,
                "gen_ai.usage.output_tokens": 300,
                "gen_ai.usage.cache_read.input_tokens": 1920,
            },
            {"input_tokens": 2006, "output_tokens": 300, "cache_read_tokens": 1920},
            id="openai",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "azure.ai.openai",
                "gen_ai.usage.input_tokens": 2006,
                "gen_ai.usage.cache_read.input_tokens": 1920,
                "gen_ai.usage.cache_write.input_tokens": 86,
            },
            {"input_tokens": 2006, "cache_read_tokens": 1920, "cache_write_tokens": 86},
            id="azure-openai",
        ),
        pytest.param(
            {
                "gen_ai.provider.name": "gcp.gemini",
                "gen_ai.usage.input_tokens": 5000,
                "gen_ai.usage.cache_read.input_tokens": 4000,
            },
            {"input_tokens": 5000, "cache_read_tokens": 4000},
            id="google-genai",
        ),
        pytest.param(
            {"gen_ai.usage.input_tokens": 5000, "gen_ai.usage.cache_read.input_tokens": 4000},
            {"input_tokens": 5000, "cache_read_tokens": 4000},
            id="no-provider",
        ),
        pytest.param(
            {"gen_ai.provider.name": "anthropic", "gen_ai.usage.input_tokens": 180, "gen_ai.usage.output_tokens": 24},
            {"input_tokens": 180, "output_tokens": 24},
            id="no-cache-counts",
        ),
        pytest.param(
            {"gen_ai.provider.name": "anthropic", "gen_ai.usage.cache_read.input_tokens": 900},
            {"cache_read_tokens": 900},
            id="no-input-count",
        ),
    ],
)
def test_token_counts_mean_what_emet_prices(attributes: dict[str, Any], expected: dict[str, int]) -> None:
    assert usage_of(**attributes) == expected


def test_the_newest_cache_attribute_wins_over_older_names() -> None:
    usage = usage_of(
        **{
            "gen_ai.provider.name": "openai",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.cache_write.input_tokens": 10,
            "gen_ai.usage.cache_creation.input_tokens": 20,
            "gen_ai.usage.cache_creation_input_tokens": 30,
            "gen_ai.usage.details.cache_write_tokens": 40,
        }
    )
    assert usage == {"input_tokens": 100, "cache_write_tokens": 10}


def test_an_unreadable_newer_count_falls_back_to_an_older_name() -> None:
    usage = usage_of(
        **{
            "gen_ai.provider.name": "openai",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.cache_read.input_tokens": -1,
            "gen_ai.usage.details.cache_read_tokens": 60,
        }
    )
    assert usage == {"input_tokens": 100, "cache_read_tokens": 60}


@pytest.mark.parametrize("write", [None, 100])
def test_one_hour_writes_above_all_writes_are_left_out(write: int | None) -> None:
    attributes: dict[str, Any] = {
        "gen_ai.provider.name": "anthropic",
        "anthropic.usage.cache_creation.ephemeral_1h_input_tokens": 101,
    }
    if write is not None:
        attributes["gen_ai.usage.cache_write.input_tokens"] = write
    assert "cache_write_1h_tokens" not in usage_of(**attributes)


def test_a_total_past_the_limit_is_capped() -> None:
    usage = usage_of(
        **{
            "gen_ai.provider.name": "openai",
            "gen_ai.usage.input_tokens": 5,
            "gen_ai.usage.cache_read.input_tokens": MAX_TOKENS,
        }
    )
    assert usage == {"input_tokens": MAX_TOKENS, "cache_read_tokens": MAX_TOKENS}


@pytest.mark.parametrize(
    ("name", "input_tokens"),
    [("anthropic_tool_turn", 180), ("anthropic_vertex_end_turn", 1204)],
)
def test_recorded_anthropic_calls_send_cache_writes_once(name: str, input_tokens: int) -> None:
    models = [entry for entry in read(name, "envelope")["spans"] if entry["kind"] == "model"]
    assert models
    for model in models:
        assert [model[key] for key in TOKEN_FIELDS] == [input_tokens, 24, 0, 1024, 256]


NET_INPUT = {"anthropic", "aws", "cursor"}


@pytest.mark.parametrize(
    "provider",
    [
        "anthropic",
        "Anthropic",
        "aws.bedrock",
        "bedrock",
        "amazon-bedrock",
        "aws",
        "cursor",
        "google-vertex-anthropic",
        "gcp.vertex_ai",
        "gcp.gemini",
        "gcp.gen_ai",
        "google",
        "openai",
        "azure.ai.openai",
        "azure.ai.inference",
        "az.ai.openai",
        "mistral_ai",
        "groq",
        "deepseek",
        "x_ai",
        "cohere",
        "openrouter",
        "test",
        "",
    ],
)
def test_providers_agree_with_the_price_table(provider: str) -> None:
    snapshot = pytest.importorskip("genai_prices.data_snapshot")
    found = snapshot.find_provider_by_id(snapshot.get_snapshot().providers, provider) if provider else None
    assert _input_excludes_cache(provider) == (found is not None and found.id in NET_INPUT)
