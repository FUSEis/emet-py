"""Tool spans of Anthropic's tool runner, which records a tool's result as content blocks under its own attribute."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any

import pytest
from opentelemetry.trace import StatusCode

from emet_sdk import Redaction
from emet_sdk._envelope import build_envelope, masking_counts
from emet_sdk._masking import HIDE_PLACEHOLDERS, from_environment
from emet_sdk._redact import media_descriptor
from tests.fixtures import load_turn, read
from tests.test_envelope import op, span, turn_of
from tests.test_masking_structure import assert_backend_accepts

KEY = "k" * 32
RECORDED = "anthropic.tool_result.content"
ROWS = json.dumps({"client": "Acme", "spend": 48210.55})


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def recorded(blocks: Any) -> str:
    # The Anthropic SDK sets each content attribute as one JSON string
    return json.dumps(blocks, separators=(",", ":"))


def runner_envelope(
    content: Any, redaction: Redaction | None = None, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    attributes = op(
        "execute_tool",
        **{"gen_ai.tool.name": "get_spend", "gen_ai.tool.call.id": "toolu_one", RECORDED: content, **(extra or {})},
    )
    spans = (
        span(1, None, "anthropic.messages.tool_runner", op("invoke_agent")),
        span(2, 1, "anthropic.custom_tool_use get_spend", attributes),
    )
    envelope = build_envelope(turn_of(*spans), (), redaction)
    assert_backend_accepts(envelope)
    return envelope


def tool_span(content: Any, redaction: Redaction | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return runner_envelope(content, redaction, extra)["spans"][1]


def result(content: Any, redaction: Redaction | None = None, extra: dict[str, Any] | None = None) -> Any:
    return tool_span(content, redaction, extra)["payload"]["result"]


def test_a_text_result_is_sent_as_the_tools_own_text() -> None:
    assert result(recorded([text('He said "15 degrees"')])) == 'He said "15 degrees"'
    assert result(recorded([text("a"), text("b")])) == "a\n\nb"
    assert result(recorded([text("")])) == ""
    cached = {**text("a"), "cache_control": {"type": "ephemeral"}, "citations": None}
    assert result(recorded([cached])) == "a"


def test_a_result_holding_json_is_sent_as_the_object() -> None:
    assert result(recorded([text(ROWS)])) == {"client": "Acme", "spend": 48210.55}
    assert "\\" not in json.dumps(result(recorded([text(ROWS)])))


def test_blocks_the_sdk_records_by_type_alone_are_named_not_sent() -> None:
    assert result(recorded([text("chart"), {"type": "image"}, {"type": "document"}, {"type": "unknown"}])) == (
        "chart\n\n[image not sent]\n\n[document not sent]\n\n[unknown not sent]"
    )
    data = "aGVsbG8="
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}
    assert result(recorded([image])) == media_descriptor("image/png", data)


def test_a_search_result_is_sent_as_its_title_source_and_text() -> None:
    block = {
        "type": "search_result",
        "source": "kb://article-12",
        "title": "Refund policy",
        "content": [text("Refunds take 5 days.")],
        "citations": {"enabled": True},
    }
    assert result(recorded([block])) == "Refund policy\nkb://article-12\nRefunds take 5 days."


def test_blocks_already_stored_as_a_value_are_read_too() -> None:
    assert result([text(ROWS)]) == {"client": "Acme", "spend": 48210.55}
    assert result((text("a"), MappingProxyType(text("b")))) == "a\n\nb"


def test_the_conventions_own_result_wins() -> None:
    assert (
        result(recorded([text("from the runner")]), extra={"gen_ai.tool.call.result": "from the app"}) == "from the app"
    )
    assert result(recorded([text("x")]), extra={"gen_ai.tool.call.result": '{"rows": 2}'}) == {"rows": 2}


@pytest.mark.parametrize("content", ["[]", [], (), "not json", '"text"', '{"type":"text","text":"a"}', 7])
def test_a_span_that_recorded_no_blocks_has_no_result(content: Any) -> None:
    arguments = {"gen_ai.tool.call.arguments": '{"channel":"search"}'}
    assert tool_span(content, extra=arguments)["payload"] == {"arguments": {"channel": "search"}}


def test_blocks_that_are_not_the_providers_stay_a_list() -> None:
    blocks = (MappingProxyType({**text("a"), "rows": 2}), {"type": "error"})
    assert json.loads(result(blocks)) == [{"type": "text", "text": "a", "rows": 2}, {"type": "error"}]
    kept = json.loads(result(recorded([text("a"), {"type": "error"}]), Redaction(fields=["text"])))
    assert kept == [{"type": "text", "text": "[MASKED:text]"}, {"type": "error"}]


def test_a_file_in_blocks_that_stay_a_list_is_described_not_sent() -> None:
    data = "aGVsbG8="
    source = {"type": "base64", "media_type": "image/png", "data": data}
    kept = json.loads(result(recorded([{"type": "image", "source": source}, {"type": "error"}])))
    assert kept == [
        {"type": "image", "source": {**source, "data": media_descriptor("image/png", data)}},
        {"type": "error"},
    ]


def test_hiding_tool_results_hides_the_runners_result() -> None:
    envelope = runner_envelope(recorded([text(ROWS)]), Redaction(hide=["tool_results"]))
    assert envelope["spans"][1]["payload"] == {"result": HIDE_PLACEHOLDERS["tool_results"]}
    assert masking_counts(envelope) == {"hidden:tool_results": 1}
    assert "Acme" not in json.dumps(envelope)


def test_the_environment_hides_the_runners_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMET_HIDE_TOOL_RESULTS", "true")
    envelope = runner_envelope(recorded([text(ROWS)]), from_environment(None))
    assert envelope["spans"][1]["payload"] == {"result": HIDE_PLACEHOLDERS["tool_results"]}
    assert "Acme" not in json.dumps(envelope)


def test_a_hidden_tool_hides_the_runners_result() -> None:
    envelope = runner_envelope(recorded([text(ROWS)]), Redaction(hide_tools=["get_spend"]))
    assert envelope["spans"][1]["payload"] == {"result": HIDE_PLACEHOLDERS["tool_results"]}
    assert "Acme" not in json.dumps(envelope)


def test_hiding_adds_no_result_to_a_span_without_one() -> None:
    assert "payload" not in tool_span("[]", Redaction(hide=["tool_results"]))


def test_a_term_in_the_runners_result_is_masked_once() -> None:
    redaction = Redaction(terms={"acme": ["Acme"]}, key=KEY)
    placeholder = redaction.placeholder("Acme")
    envelope = runner_envelope(recorded([text(ROWS)]), redaction)
    assert envelope["spans"][1]["payload"]["result"] == {"client": placeholder, "spend": 48210.55}
    assert masking_counts(envelope) == {"term": 1}
    assert result(recorded([text("Acme rows")]), redaction) == f"{placeholder} rows"


def test_a_pattern_masks_the_runners_result() -> None:
    redaction = Redaction(patterns={"order": r"ORD-\d+"}, key=KEY)
    envelope = runner_envelope(recorded([text("ORD-1234 shipped"), text(json.dumps({"id": "ORD-9"}))]), redaction)
    sent = envelope["spans"][1]["payload"]["result"]
    assert "ORD-" not in sent and " shipped\n\n" in sent
    assert masking_counts(envelope) == {"order": 2}


def test_a_field_rule_masks_the_runners_result() -> None:
    assert result(recorded([text(ROWS)]), Redaction(fields=["client"])) == {
        "client": "[MASKED:client]",
        "spend": 48210.55,
    }
    assert result(recorded([text(ROWS)]), Redaction(fields=["result"])) == "[MASKED:result]"


def test_a_field_named_text_masks_the_runners_result() -> None:
    redaction = Redaction(fields=["text"])
    envelope = runner_envelope(recorded([text("acme spend")]), redaction)
    assert envelope["spans"][1]["payload"]["result"] == "[MASKED:text]"
    assert masking_counts(envelope) == {"field": 1}
    assert result(recorded([text(ROWS)]), redaction) == "[MASKED:text]"
    blocks = [text("a"), {"type": "image"}, text("b")]
    assert result(recorded(blocks), redaction) == "[MASKED:text]\n\n[image not sent]\n\n[MASKED:text]"


def test_a_secret_in_the_runners_result_is_redacted() -> None:
    assert result(recorded([text("key sk-ant-" + "a1" * 12)])) == "key [REDACTED:anthropic_key]"


def test_content_the_runner_cut_marks_the_tool_span_truncated() -> None:
    envelope = runner_envelope(recorded([text("first page")]), extra={"anthropic.content.truncated": True})
    turn, tool = envelope["spans"]
    assert tool["is_truncated"] is True and tool["payload"] == {"result": "first page"}
    assert "is_truncated" not in turn
    # A result cut to nothing is still marked, and nothing is sent in its place
    emptied = tool_span("[]", extra={"anthropic.content.truncated": True})
    assert emptied["is_truncated"] is True and "payload" not in emptied
    assert "is_truncated" not in tool_span(recorded([text("whole")]))
    assert "is_truncated" not in tool_span(recorded([text("whole")]), extra={"anthropic.content.truncated": "true"})


def test_only_a_tool_span_is_marked_truncated() -> None:
    spans = (
        span(1, None, "agent", op("invoke_agent")),
        span(2, 1, "chat", op("chat", extra={"anthropic.content.truncated": True})),
    )
    assert all("is_truncated" not in entry for entry in build_envelope(turn_of(*spans))["spans"])


def test_a_tool_the_runner_reports_failed_is_a_failed_tool() -> None:
    attributes = op("execute_tool", **{"error.type": "tool_error", RECORDED: recorded([text("ValueError: no rows")])})
    spans = (
        span(1, None, "anthropic.messages.tool_runner", op("invoke_agent")),
        span(2, 1, "anthropic.custom_tool_use get_spend", attributes, status=StatusCode.ERROR),
    )
    tool = build_envelope(turn_of(*spans))["spans"][1]
    assert (tool["status"], tool["error_type"]) == ("error", "tool_error")
    assert tool["payload"] == {"result": "ValueError: no rows"}


def test_a_recorded_tool_runner_turn_has_its_result_and_its_answer() -> None:
    envelope = build_envelope(load_turn(read("anthropic_tool_runner", "spans")))
    assert_backend_accepts(envelope)
    turn, first, tool, last = envelope["spans"]
    assert (turn["kind"], turn["name"]) == ("turn", "anthropic.messages.tool_runner")
    assert tool["kind"] == "tool" and tool["tool_name"] == "get_spend"
    assert tool["tool_call_id"] == "toolu_01A09q90qw90lq917835lq9" and tool["status"] == "ok"
    assert tool["payload"] == {"arguments": {"channel": "search"}, "result": {"spend": 48210.55, "currency": "USD"}}
    assert "is_final_output" not in first and last["is_final_output"] is True
    assert last["payload"]["output_messages"][0]["parts"][0]["content"].startswith("We spent $48,210.55")
