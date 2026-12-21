"""JSON an app sends as text: the credential check reads inside it, and text nested too deeply is never decoded."""

from __future__ import annotations

import json
from typing import Any

import pytest

from emet_sdk import Redaction
from emet_sdk._envelope import build_envelope
from tests.test_envelope import op, span, turn_of

PHRASE = "correcthorsebatterystaple"
ROWS = [{"user": "ana", "password": PHRASE}]
POLICIES = [None, Redaction(pii=["email"])]
AGENT = span(1, None, "agent", op("invoke_agent"))


def tool(**attributes: Any) -> Any:
    return span(2, 1, "execute_tool lookup", op("execute_tool", **{"gen_ai.tool.name": "lookup", **attributes}))


def chat(messages: list[dict[str, Any]]) -> Any:
    return span(2, 1, "chat", op("chat", **{"gen_ai.input.messages": json.dumps(messages)}))


def redactions(envelope: dict[str, Any]) -> int:
    return envelope["spans"][0].get("attributes", {}).get("emet.redactions", 0)


CASES = {
    "tool result": tool(**{"gen_ai.tool.call.result": json.dumps(ROWS)}),
    "tool arguments": tool(**{"gen_ai.tool.call.arguments": json.dumps(ROWS)}),
    "text part": chat([{"role": "user", "parts": [{"type": "text", "content": json.dumps(ROWS)}]}]),
    "tool response part": chat(
        [{"role": "tool", "parts": [{"type": "tool_call_response", "id": "c1", "response": ROWS}]}]
    ),
    "legacy message content": chat([{"role": "tool", "content": json.dumps(ROWS)}]),
    "json string in a json string": tool(**{"gen_ai.tool.call.result": json.dumps(json.dumps(ROWS))}),
    "json string under a key": tool(**{"gen_ai.tool.call.result": json.dumps({"rows": json.dumps(ROWS)})}),
    "json string in a list": tool(**{"gen_ai.tool.call.result": json.dumps([json.dumps(ROWS)])}),
}


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("case", list(CASES))
def test_a_credential_inside_json_text_is_redacted(case: str, redaction: Redaction | None) -> None:
    envelope = build_envelope(turn_of(AGENT, CASES[case]), (), redaction)
    sent = json.dumps(envelope)
    assert PHRASE not in sent
    assert "[REDACTED:secret_field]" in sent
    assert "ana" in sent
    # Counted once, however many layers of JSON text it sat in
    assert redactions(envelope) == 1
    if redaction is not None:
        assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"] == {"secret_field": 1}


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_a_json_string_holding_json_text_keeps_its_layers(redaction: Redaction | None) -> None:
    result = json.dumps(json.dumps(ROWS))
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})), (), redaction)
    assert json.loads(json.loads(envelope["spans"][1]["payload"]["result"])) == [
        {"user": "ana", "password": "[REDACTED:secret_field]"}
    ]


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize(
    "result",
    [
        '[{"spend": 0.10, "cpm": 1E3}]',
        '[ {"caf\\u00e9":1.50,\n  "note":"a \\"quoted\\" word"} ]',
        '"a \\"quoted\\" word, caf\\u00e9"',
        json.dumps(json.dumps([{"user": "ana", "spend": 1.5}])),
        '[{"password": ""}, {"password": null}, {"token": 5}]',
    ],
)
def test_json_text_with_nothing_to_redact_is_sent_byte_for_byte(result: str, redaction: Redaction | None) -> None:
    arguments = '[{"q":"spend","limit":10.0}]'
    attributes = {"gen_ai.tool.call.result": result, "gen_ai.tool.call.arguments": arguments}
    messages = [{"role": "user", "parts": [{"type": "text", "content": result}]}]
    for sender in (tool(**attributes), chat(messages)):
        envelope = build_envelope(turn_of(AGENT, sender), (), redaction)
        payload = envelope["spans"][1]["payload"]
        if "result" in payload:
            assert (payload["result"], payload["arguments"]) == (result, arguments)
        else:
            assert payload["input_messages"][0]["parts"][0]["content"] == result
        assert redactions(envelope) == 0


def test_a_secret_pattern_inside_json_text_is_counted_once() -> None:
    key = "sk-ant-" + "ab12" * 6
    result = json.dumps([{"note": f"use {key}", "password": PHRASE}])
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    assert json.loads(envelope["spans"][1]["payload"]["result"]) == [
        {"note": "use [REDACTED:anthropic_key]", "password": "[REDACTED:secret_field]"}
    ]
    assert redactions(envelope) == 2


def test_without_a_policy_a_secret_pattern_alone_leaves_the_json_text_as_written() -> None:
    key = "sk-ant-" + "ab12" * 6
    result = '[{"note":"use KEY","spend":0.10,"gap":NaN}]'.replace("KEY", key)
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    assert (
        envelope["spans"][1]["payload"]["result"] == '[{"note":"use [REDACTED:anthropic_key]","spend":0.10,"gap":NaN}]'
    )
    assert redactions(envelope) == 1
