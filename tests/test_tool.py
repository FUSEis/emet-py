from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

import emet_sdk
from emet_sdk import Redaction, _tool
from emet_sdk._envelope import build_envelope
from tests.conftest import Harness


@pytest.fixture(autouse=True)
def harness_tracer(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(_tool, "tracer", lambda: harness.tracer)
    yield


def one_tool(harness: Harness, redaction: Redaction | None = None) -> dict[str, Any]:
    [captured] = harness.turns
    envelope = build_envelope(captured, (), redaction)
    [tool] = [span for span in envelope["spans"] if span["kind"] == "tool"]
    return tool


def test_a_tool_call_is_sent_as_a_tool_span_with_its_arguments_and_result(harness: Harness) -> None:
    rows = [{"ad": "TVs > IG Copy", "link_clicks": 1417}]
    with (
        emet_sdk.turn("t", "c"),
        harness.tracer.start_as_current_span("invoke_agent"),
        emet_sdk.tool_call("query_ads", {"since": "2026-11-15"}, call_id="toolu_1") as call,
    ):
        call.result(rows)
    tool = one_tool(harness)
    assert tool["name"] == "execute_tool query_ads"
    assert tool["status"] == "ok"
    assert tool["payload"] == {
        "arguments": {"since": "2026-11-15"},
        "result": '[{"ad": "TVs > IG Copy", "link_clicks": 1417}]',
    }


def test_a_string_result_is_sent_as_written(harness: Harness) -> None:
    with (
        emet_sdk.turn("t", "c"),
        harness.tracer.start_as_current_span("invoke_agent"),
        emet_sdk.tool_call("lookup") as call,
    ):
        call.result("Spend was $26,386.91")
    assert one_tool(harness)["payload"] == {"result": "Spend was $26,386.91"}


def test_a_failed_tool_call_is_marked_failed_and_the_error_is_raised(harness: Harness) -> None:
    with (
        pytest.raises(TimeoutError),
        emet_sdk.turn("t", "c"),
        harness.tracer.start_as_current_span("invoke_agent"),
        emet_sdk.tool_call("query_ads", {"since": "2026-11-15"}),
    ):
        raise TimeoutError("warehouse timed out")
    assert one_tool(harness)["status"] == "error"


def test_masking_applies_to_a_recorded_tool_call(harness: Harness) -> None:
    with (
        emet_sdk.turn("t", "c"),
        harness.tracer.start_as_current_span("invoke_agent"),
        emet_sdk.tool_call("crm_lookup", {"client": "Acme"}) as call,
    ):
        call.result({"owner": "ada@acme.example"})
    tool = one_tool(harness, Redaction(hide_tools=["crm_lookup"]))
    assert tool["payload"] == {"arguments": "[HIDDEN:tool_arguments]", "result": "[HIDDEN:tool_result]"}


def test_a_tool_call_outside_a_turn_sends_nothing(harness: Harness) -> None:
    with emet_sdk.tool_call("query_ads") as call:
        call.result([])
    assert harness.turns == []


def test_a_tool_call_between_model_calls_needs_no_agent_span(harness: Harness) -> None:
    with emet_sdk.turn("t", "c"):
        with harness.tracer.start_as_current_span("chat", attributes={"gen_ai.operation.name": "chat"}):
            pass
        with emet_sdk.tool_call("query_ads", call_id="toolu_1") as call:
            call.result([{"ad": "A", "clicks": 3}])
        with harness.tracer.start_as_current_span("chat", attributes={"gen_ai.operation.name": "chat"}):
            pass
    assert one_tool(harness)["payload"] == {"result": '[{"ad": "A", "clicks": 3}]'}
