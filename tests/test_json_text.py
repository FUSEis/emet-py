"""JSON an app sends as text: the credential check reads inside it, and text nested too deeply is never decoded."""

from __future__ import annotations

import hashlib
import json
from types import MappingProxyType
from typing import Any

import pytest

import emet_sdk
from emet_sdk import Redaction, _tool
from emet_sdk._envelope import build_envelope
from emet_sdk._redact import (
    JSON_DEPTH_MAX,
    NESTED_TOO_DEEP,
    SCRUB_DEPTH_MAX,
    STRING_LAYERS_MAX,
    NestedTooDeep,
    load_json,
    media_descriptor,
    nests_deeper,
)
from tests.conftest import Harness
from tests.test_envelope import op, span, turn_of

PHRASE = "correcthorsebatterystaple"
ROWS = [{"user": "ana", "password": PHRASE}]
POLICIES = [None, Redaction(pii=["email"])]
AGENT = span(1, None, "agent", op("invoke_agent"))


def tool(**attributes: Any) -> Any:
    return tool_span(2, attributes)


def tool_span(span_id: int, attributes: dict[str, Any]) -> Any:
    return span(span_id, 1, "execute_tool lookup", op("execute_tool", **{"gen_ai.tool.name": "lookup", **attributes}))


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
        '[{"password": ""}, {"password": null}, {"token": true}, {"max_tokens": 5, "input_tokens": 12}]',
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
    result = '[{"note":"use KEY","spend":0.10,"gap":NaN}]'.replace("KEY", ANTHROPIC_KEY)
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    assert (
        envelope["spans"][1]["payload"]["result"] == '[{"note":"use [REDACTED:anthropic_key]","spend":0.10,"gap":NaN}]'
    )
    assert redactions(envelope) == 1


ANTHROPIC_KEY = "sk-ant-" + "ab12" * 6
ESCAPED = {
    "escaped slashes in a url": (
        '[{"dsn":"postgres:\\/\\/app:hunter2pw@db.internal\\/spend"}]',
        "hunter2pw",
        [{"dsn": "postgres://app:[REDACTED:url_password]@db.internal/spend"}],
    ),
    "escaped quotes round an assignment": (
        '[{"cmd":"export API_KEY=\\"abc123456789def\\""}]',
        "abc123456789def",
        [{"cmd": 'export API_KEY="[REDACTED:secret_assignment]"'}],
    ),
    "unicode escape inside a key": (
        '[{"note":"use sk-ant-\\u0061' + ANTHROPIC_KEY[8:] + '"}]',
        ANTHROPIC_KEY[8:],
        [{"note": "use [REDACTED:anthropic_key]"}],
    ),
    "json string": (
        '"postgres:\\/\\/app:hunter2pw@db.internal"',
        "hunter2pw",
        "postgres://app:[REDACTED:url_password]@db.internal",
    ),
}


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("case", list(ESCAPED))
def test_a_json_escape_does_not_hide_a_secret_pattern(case: str, redaction: Redaction | None) -> None:
    result, secret, expected = ESCAPED[case]
    messages = [{"role": "user", "parts": [{"type": "text", "content": result}]}]
    for sender in (tool(**{"gen_ai.tool.call.result": result}), chat(messages)):
        envelope = build_envelope(turn_of(AGENT, sender), (), redaction)
        payload = envelope["spans"][1]["payload"]
        sent = payload["result"] if "result" in payload else payload["input_messages"][0]["parts"][0]["content"]
        assert secret not in json.dumps(envelope)
        assert json.loads(sent) == expected
        assert redactions(envelope) == 1


def test_a_json_escape_does_not_hide_a_secret_pattern_in_json_text_inside_json_text() -> None:
    inner = '{"dsn":"postgres:\\/\\/app:hunter2pw@db.internal"}'
    result = json.dumps([{"rows": inner, "spend": 0.5}])
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    [sent] = json.loads(envelope["spans"][1]["payload"]["result"])
    assert json.loads(sent["rows"]) == {"dsn": "postgres://app:[REDACTED:url_password]@db.internal"}
    assert sent["spend"] == 0.5
    assert redactions(envelope) == 1


def test_a_hidden_secret_next_to_one_in_plain_sight_is_counted_once_each() -> None:
    result = '[{"note":"use KEY","dsn":"postgres:\\/\\/app:hunter2pw@db.internal"}]'.replace("KEY", ANTHROPIC_KEY)
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    assert json.loads(envelope["spans"][1]["payload"]["result"]) == [
        {"note": "use [REDACTED:anthropic_key]", "dsn": "postgres://app:[REDACTED:url_password]@db.internal"}
    ]
    assert redactions(envelope) == 2


def test_the_configured_key_behind_a_json_escape_is_redacted() -> None:
    key = "abcd1234." + "x" * 31
    result = json.dumps([{"path": f"/keys/{key}"}]).replace("/", "\\/").replace("abcd1234", "\\u0061bcd1234")
    assert key not in result
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})), (key,))
    assert json.loads(envelope["spans"][1]["payload"]["result"]) == [{"path": "/keys/[REDACTED:emet_key]"}]
    assert redactions(envelope) == 1


@pytest.mark.parametrize(
    ("result", "sent"),
    [
        (
            '[ {"env":"A=1\\nDB=postgres://app:hunter2pw@db.internal:5432/spend",\t"spend":0.10} ]',
            '[ {"env":"A=1\\nDB=postgres://app:[REDACTED:url_password]@db.internal:5432/spend",\t"spend":0.10} ]',
        ),
        (
            '[{"caf\\u00e9":"use KEY \\"now\\"","gap":NaN}]'.replace("KEY", ANTHROPIC_KEY),
            '[{"caf\\u00e9":"use [REDACTED:anthropic_key] \\"now\\"","gap":NaN}]',
        ),
    ],
)
def test_without_a_policy_json_text_with_escapes_that_hide_nothing_stays_as_written(result: str, sent: str) -> None:
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": result})))
    assert envelope["spans"][1]["payload"]["result"] == sent
    assert redactions(envelope) == 1


NUMBERS = {"api_key": 4815162342, "pin": {"token": 0.5, "secret": 0}, "max_tokens": 5, "password": True, "port": 5432}
NUMBERS_SENT = {
    "api_key": "[REDACTED:secret_field]",
    "pin": {"token": "[REDACTED:secret_field]", "secret": "[REDACTED:secret_field]"},
    "max_tokens": 5,
    "password": True,
    "port": 5432,
}


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_a_number_under_a_credential_key_is_redacted(redaction: Redaction | None) -> None:
    messages = [{"role": "user", "parts": [{"type": "text", "content": json.dumps(NUMBERS)}]}]
    senders = {
        "object": tool(**{"gen_ai.tool.call.result": json.dumps(NUMBERS)}),
        "text": tool(**{"gen_ai.tool.call.result": json.dumps([NUMBERS])}),
        "message": chat(messages),
    }
    for name, sender in senders.items():
        envelope = build_envelope(turn_of(AGENT, sender), (), redaction)
        payload = envelope["spans"][1]["payload"]
        sent = payload["result"] if "result" in payload else payload["input_messages"][0]["parts"][0]["content"]
        assert "4815162342" not in json.dumps(envelope)
        if name == "object":
            assert sent == NUMBERS_SENT
        else:
            assert json.loads(sent) == ([NUMBERS_SENT] if name == "text" else NUMBERS_SENT)
        assert redactions(envelope) == 3


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_a_list_or_object_under_a_credential_key_is_walked_not_replaced(redaction: Redaction | None) -> None:
    result = {
        "credentials": {"user": "ana", "password": 4815162342, "port": 5432},
        "token": [7, {"secret": 4815162342}],
    }
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": json.dumps(result)})), (), redaction)
    assert envelope["spans"][1]["payload"]["result"] == {
        "credentials": {"user": "ana", "password": "[REDACTED:secret_field]", "port": 5432},
        "token": [7, {"secret": "[REDACTED:secret_field]"}],
    }
    assert redactions(envelope) == 2


EARLIER = "hunter2pw"
REPEATED = {
    "empty string last": ('{"password": "hunter2pw", "password": ""}', {"password": ""}),
    "null last": ('{"password":"hunter2pw","password":null}', {"password": None}),
    "list last": ('{"password":"hunter2pw","password":[]}', {"password": []}),
    "three values": ('{"token":"hunter2pw","token":"x","token":false}', {"token": False}),
    "a key no rule names": ('{"note":"hunter2pw","note":""}', {"note": ""}),
    "inside lists": ('[[{"rows":[{"password":"hunter2pw","password":""}]}]]', [[{"rows": [{"password": ""}]}]]),
    "a pattern in the earlier value": (
        '{"dsn":"postgres://app:hunter2pw@db.internal/x","dsn":""}',
        {"dsn": ""},
    ),
    "a pattern elsewhere": (
        '[{"note":"use KEY"},{"password":"hunter2pw","password":""}]'.replace("KEY", "sk-ant-" + "ab12" * 6),
        [{"note": "use [REDACTED:anthropic_key]"}, {"password": ""}],
    ),
}


def sent_text(text: str, redaction: Redaction | None) -> list[str]:
    """The text as Emet receives it in a tool result and in a message, after checking the secret is in neither."""
    out: list[str] = []
    messages = [{"role": "user", "parts": [{"type": "text", "content": text}]}]
    for sender in (tool(**{"gen_ai.tool.call.result": f"[{text}]"}), chat(messages)):
        envelope = build_envelope(turn_of(AGENT, sender), (), redaction)
        assert EARLIER not in json.dumps(envelope)
        payload = envelope["spans"][1]["payload"]
        out.append(payload["result"] if "result" in payload else payload["input_messages"][0]["parts"][0]["content"])
    return out


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("case", list(REPEATED))
def test_json_text_that_repeats_a_key_is_sent_as_its_last_value(case: str, redaction: Redaction | None) -> None:
    text, expected = REPEATED[case]
    in_result, in_message = sent_text(text, redaction)
    assert in_result == json.dumps([expected])
    assert in_message == json.dumps(expected)


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_a_repeated_key_in_json_text_held_in_json_text_is_sent_as_its_last_value(redaction: Redaction | None) -> None:
    inner = '{"password":"hunter2pw","password":""}'
    for text, layers in ((json.dumps({"rows": inner, "spend": 0.5}), 1), (json.dumps(json.dumps(inner)), 2)):
        for sent in sent_text(text, redaction):
            value = json.loads(sent)
            value = value[0] if isinstance(value, list) else value
            if layers == 1:
                assert value["spend"] == 0.5
                value = value["rows"]
            else:
                value = json.loads(value)
            assert value == '{"password": ""}'


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_a_repeated_key_whose_last_value_is_a_credential_is_counted_once(redaction: Redaction | None) -> None:
    text = '[{"password":"","password":"hunter2pw"}]'
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": text})), (), redaction)
    assert envelope["spans"][1]["payload"]["result"] == '[{"password": "[REDACTED:secret_field]"}]'
    assert redactions(envelope) == 1


# Nesting


def nested(levels: int, kind: str = "[") -> str:
    """JSON text exactly this many levels deep, with a credential row at the bottom."""
    opener, closer = ("[", "]") if kind == "[" else ('{"a":', "}")
    return opener * (levels - 2) + json.dumps(ROWS) + closer * (levels - 2)


def innermost(value: Any) -> Any:
    while isinstance(value, list | dict) and "password" not in value:
        value = value[0] if isinstance(value, list) else value["a"]  # pyright: ignore[reportUnknownVariableType]
    return value  # pyright: ignore[reportUnknownVariableType]


def structure(levels: int, kind: type = list, bottom: Any = None) -> Any:
    value: Any = bottom or {"password": PHRASE}
    for _ in range(levels - 1):
        value = [value] if kind is list else {"a": value}
    return value


def test_the_depth_counter_agrees_with_the_decoder() -> None:
    assert not nests_deeper(nested(JSON_DEPTH_MAX), JSON_DEPTH_MAX)
    assert nests_deeper(nested(JSON_DEPTH_MAX + 1), JSON_DEPTH_MAX)
    assert nests_deeper("[" * 100_000, JSON_DEPTH_MAX)
    # Brackets inside strings, and after the first value, are not nesting
    assert not nests_deeper(json.dumps(["[{" * 5000, 'a "quoted" \\ [[[']), 1)
    assert not nests_deeper("[1]" + "[" * 5000, 1)
    assert not nests_deeper('"' + "[" * 5000, 0)
    assert not nests_deeper('["' + "[" * 5000, 1)
    assert load_json(nested(JSON_DEPTH_MAX))
    with pytest.raises(NestedTooDeep):
        load_json(nested(JSON_DEPTH_MAX + 1))
    with pytest.raises(ValueError, match="Expecting"):
        load_json("[" * JSON_DEPTH_MAX)


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("kind", ["[", "{"])
@pytest.mark.parametrize("attribute", ["gen_ai.tool.call.result", "gen_ai.tool.call.arguments"])
def test_tool_json_at_the_depth_cap_is_read_and_above_it_is_not_sent(
    attribute: str, kind: str, redaction: Redaction | None
) -> None:
    key = attribute.rsplit(".", 1)[1]
    at_cap, above = nested(JSON_DEPTH_MAX, kind), nested(JSON_DEPTH_MAX + 1, kind)
    envelope = build_envelope(turn_of(AGENT, tool(**{attribute: at_cap})), (), redaction)
    sent = envelope["spans"][1]["payload"][key]
    assert innermost(sent if kind == "{" else json.loads(sent)) == {
        "user": "ana",
        "password": "[REDACTED:secret_field]",
    }
    assert redactions(envelope) == 1
    envelope = build_envelope(turn_of(AGENT, tool(**{attribute: above})), (), redaction)
    assert envelope["spans"][1]["payload"][key] == media_descriptor("application/json", above)
    assert PHRASE not in json.dumps(envelope)


def deep_messages(text: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "parts": [{"type": "text", "content": text}]},
        {"role": "assistant", "parts": [{"type": "tool_call", "id": "c1", "name": "lookup", "arguments": text}]},
        {"role": "tool", "parts": [{"type": "tool_call_response", "id": "c1", "response": text}]},
        {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "lookup", "arguments": text}}]},
        {"role": "tool", "content": [{"type": "text", "text": {"rows": [text]}}]},
    ]


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("kind", ["[", "{"])
def test_json_inside_messages_at_the_depth_cap_is_read_and_above_it_is_not_sent(
    kind: str, redaction: Redaction | None
) -> None:
    envelope = build_envelope(turn_of(AGENT, chat(deep_messages(nested(JSON_DEPTH_MAX, kind)))), (), redaction)
    sent = json.dumps(envelope)
    assert PHRASE not in sent and "not sent" not in sent
    assert redactions(envelope) == 5
    above = nested(JSON_DEPTH_MAX + 1, kind)
    envelope = build_envelope(turn_of(AGENT, chat(deep_messages(above))), (), redaction)
    sent = json.dumps(envelope)
    assert PHRASE not in sent
    assert sent.count(json.dumps(media_descriptor("application/json", above))) == 5
    assert [m["role"] for m in envelope["spans"][1]["payload"]["input_messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]


BRACKETS = "[" * 100_000
OTHER = [{"role": "user", "parts": [{"type": "text", "content": "What did we spend?"}]}]


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("text", [BRACKETS, '{"a":' * 100_000, nested(JSON_DEPTH_MAX + 1), nested(5000, "{")])
def test_a_turn_with_json_nested_too_deeply_still_builds_and_keeps_its_other_spans(
    text: str, redaction: Redaction | None
) -> None:
    model = op(
        "chat",
        **{
            "gen_ai.input.messages": text,
            "gen_ai.output.messages": text,
            "gen_ai.system_instructions": text,
            "gen_ai.tool.definitions": text,
            "gen_ai.response.finish_reasons": text,
            "gen_ai.request.stop_sequences": text,
        },
    )
    retrieval = op("retrieval", **{"gen_ai.retrieval.query.text": text, "gen_ai.retrieval.documents": text})
    memory = op("search_memory", **{"gen_ai.memory.query.text": "q", "gen_ai.memory.records": text})
    envelope = build_envelope(
        turn_of(
            AGENT,
            span(2, 1, "chat", model),
            tool_span(3, {"gen_ai.tool.call.arguments": text, "gen_ai.tool.call.result": text}),
            span(4, 1, "retrieval", retrieval),
            span(5, 1, "chat", op("chat", **{"gen_ai.input.messages": json.dumps(deep_messages(text))})),
            span(6, 1, "chat", op("chat", **{"gen_ai.input.messages": json.dumps(OTHER)})),
            span(7, 1, "memory", memory),
        ),
        (),
        redaction,
    )
    descriptor = media_descriptor("application/json", text)
    by_id = {s["span_id"][-1]: s for s in envelope["spans"]}
    assert list(by_id) == ["1", "2", "3", "4", "5", "6", "7"]
    # Messages and definitions that cannot be read are left out; the prompt text is described beside its hash
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert by_id["2"]["payload"] == {
        "system_instructions": [
            {"type": "text", "content": descriptor},
            {"type": "prompt_hash", "name": "sha256", "content": digest},
        ]
    }
    assert by_id["3"]["payload"] == {"arguments": descriptor, "result": descriptor}
    # Documents and records are a list, so an array is described in their shape and an object is left out
    array = text.startswith("[")
    assert by_id["4"]["payload"] == {"query": descriptor, **({"documents": [descriptor]} if array else {})}
    assert by_id["7"]["payload"] == {"query": "q", **({"records": [{"content": descriptor}]} if array else {})}
    assert json.dumps(by_id["5"]).count(json.dumps(descriptor)) == 5
    assert by_id["6"]["payload"]["input_messages"] == OTHER
    assert PHRASE not in json.dumps(envelope) and text[:300] not in json.dumps(envelope)


def test_documents_nested_too_deeply_are_withheld_when_the_policy_hides_them() -> None:
    text = nested(JSON_DEPTH_MAX + 1)
    retrieval = op("retrieval", **{"gen_ai.retrieval.documents": text})
    memory = op("search_memory", **{"gen_ai.memory.records": text})
    envelope = build_envelope(
        turn_of(AGENT, span(2, 1, "retrieval", retrieval), span(3, 1, "memory", memory)),
        (),
        Redaction(hide=["retrieval_documents"]),
    )
    assert envelope["spans"][1]["payload"] == {"documents": ["[HIDDEN:retrieval_documents]"]}
    assert envelope["spans"][2]["payload"] == {"records": [{"content": "[HIDDEN:retrieval_documents]"}]}


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_json_strings_inside_json_strings_share_one_depth_allowance(redaction: Redaction | None) -> None:
    text = json.dumps(ROWS)
    for _ in range(12):
        text = "[" * 150 + json.dumps(text) + "]" * 150
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": text})), (), redaction)
    result = envelope["spans"][1]["payload"]["result"]
    assert PHRASE not in result
    # The outer layer is read; the layer that would pass the cap is described, not sent
    assert innermost(json.loads(result)).startswith("[application/json not sent: ")


def layered(text: str, layers: int) -> str:
    """Text wrapped in this many JSON strings, with escapes that grow it by a constant per layer."""
    for _ in range(layers):
        text = '"' + text.replace("\\", "\\u005c").replace('"', "\\u0022") + '"'
    return text


def unlayered(text: str) -> tuple[str, int]:
    layers = 0
    while text.startswith('"'):
        text, layers = json.loads(text), layers + 1
    return text, layers


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("rows", [ROWS, [{"user": "ana", "spend": 1.5}]], ids=["credential", "nothing to redact"])
@pytest.mark.parametrize("layers", [3, 600])
def test_json_strings_held_in_json_strings_use_up_the_depth_allowance(
    layers: int, rows: list[dict[str, Any]], redaction: Redaction | None
) -> None:
    text = layered(json.dumps(rows), layers)
    envelope = build_envelope(turn_of(AGENT, tool(**{"gen_ai.tool.call.result": text})), (), redaction)
    result = envelope["spans"][1]["payload"]["result"]
    assert PHRASE not in result
    inner, read = unlayered(result)
    if layers == 3:
        assert json.loads(inner) == [{**rows[0], "password": "[REDACTED:secret_field]"} if rows is ROWS else rows[0]]
        assert (result == text) == (rows is not ROWS)
    else:
        # The layers read are few, and the first one past the allowance is described, not sent
        assert read == STRING_LAYERS_MAX
        assert inner == media_descriptor("application/json", layered(json.dumps(rows), layers - read))
        assert len(result) < 2 * len(text)


REDACTED_BOTTOM = {"password": "[REDACTED:secret_field]"}


def sent_as_text(levels: int, kind: type) -> str:
    """What a structured value becomes where Emet takes text: read up to the cap, described past it."""
    if levels <= JSON_DEPTH_MAX:
        return json.dumps(structure(levels, kind, REDACTED_BOTTOM))
    try:
        return media_descriptor("application/json", json.dumps(structure(levels, kind)))
    except RecursionError:
        return NESTED_TOO_DEEP


def sent_as_object(levels: int) -> Any:
    """What an object becomes where Emet takes one: walked, and cut off where the walk stops."""
    if levels < SCRUB_DEPTH_MAX:
        return structure(levels, dict, REDACTED_BOTTOM)
    return structure(SCRUB_DEPTH_MAX, dict, NESTED_TOO_DEEP)


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("kind", [list, dict])
@pytest.mark.parametrize("levels", [JSON_DEPTH_MAX, JSON_DEPTH_MAX + 1, SCRUB_DEPTH_MAX, 400, 5000, 100_000])
def test_a_structured_value_nested_too_deeply_does_not_stop_the_turn(
    levels: int, kind: type, redaction: Redaction | None
) -> None:
    value = structure(levels, kind)
    attributes = {"gen_ai.tool.call.arguments": value, "gen_ai.tool.call.result": value}
    model = op("chat", **{"gen_ai.input.messages": [{"role": "user", "parts": [{"type": "text", "content": value}]}]})
    envelope = build_envelope(turn_of(AGENT, tool(**attributes), span(3, 1, "chat", model)), (), redaction)
    assert PHRASE not in json.dumps(envelope)
    _, tool_entry, model_entry = envelope["spans"]
    text = sent_as_text(levels, kind)
    expected = sent_as_object(levels) if kind is dict else text
    assert set(tool_entry["payload"]) == {"arguments", "result"}
    assert tool_entry["payload"]["arguments"] == expected
    assert tool_entry["payload"]["result"] == expected
    assert model_entry["payload"] == {
        "input_messages": [{"role": "user", "parts": [{"type": "text", "content": text}]}]
    }


def test_tool_call_takes_a_value_nested_too_deeply(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_tool, "tracer", lambda: harness.tracer)
    with (
        emet_sdk.turn("t", "c"),
        harness.tracer.start_as_current_span("invoke_agent"),
        emet_sdk.tool_call("lookup", structure(100_000)) as call,
    ):
        call.result(structure(100_000, dict))
    [captured] = harness.turns
    payload = build_envelope(captured)["spans"][1]["payload"]
    # Python 3.14 encodes this depth and older versions cannot: described either way
    assert set(payload) == {"arguments", "result"}
    assert payload["result"] == NESTED_TOO_DEEP
    assert payload["arguments"] in (
        NESTED_TOO_DEEP,
        media_descriptor("application/json", _tool.as_text(structure(100_000))),
    )
    assert PHRASE not in json.dumps(payload)


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
def test_json_text_under_nested_content_blocks_shares_the_depth_allowance(redaction: Redaction | None) -> None:
    text = nested(JSON_DEPTH_MAX)
    block: dict[str, Any] = {"type": "tool_use", "id": "c0", "name": "lookup", "input": {"rows": text}}
    for _ in range(97):
        block = {"type": "tool_result", "tool_use_id": "c1", "content": [block]}
    model = op("chat", **{"gen_ai.input.messages": json.dumps([{"role": "user", "content": [block]}])})
    envelope = build_envelope(turn_of(AGENT, span(2, 1, "chat", model)), (), redaction)
    sent = json.dumps(envelope["spans"][1]["payload"])
    # The blocks used 194 of the 208 levels, so the text inside is described, not decoded
    assert json.dumps(media_descriptor("application/json", text)) in sent
    assert PHRASE not in sent and text[:300] not in sent


def as_recorded(value: Any) -> Any:
    """The value as OpenTelemetry hands a structured attribute over: tuples and read-only mappings."""
    levels: list[type] = []
    while isinstance(value, list | dict) and len(value) == 1 and "password" not in value:
        levels.append(type(value))
        value = value[0] if isinstance(value, list) else value["a"]  # pyright: ignore[reportUnknownVariableType]
    for kind in reversed(levels):
        value = (value,) if kind is list else MappingProxyType({"a": value})
    return value


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("kind", [list, dict])
@pytest.mark.parametrize("levels", [JSON_DEPTH_MAX, SCRUB_DEPTH_MAX, 400, 5000, 100_000])
def test_a_recorded_structured_value_nested_too_deeply_does_not_stop_the_turn(
    levels: int, kind: type, redaction: Redaction | None
) -> None:
    content = as_recorded(structure(levels, kind))
    messages = ({"role": "user", "parts": ({"type": "text", "content": content},)},)
    model = op("chat", **{"gen_ai.input.messages": messages, "gen_ai.output.messages": messages})
    envelope = build_envelope(turn_of(AGENT, span(2, 1, "chat", model)), (), redaction)
    assert PHRASE not in json.dumps(envelope)
    [message] = envelope["spans"][1]["payload"]["input_messages"]
    if levels <= JSON_DEPTH_MAX:
        assert message["parts"][0]["content"] == sent_as_text(levels, kind)
    else:
        assert message["parts"][0]["content"].startswith("[application/json not sent: ")


@pytest.mark.parametrize("redaction", POLICIES, ids=["no policy", "policy"])
@pytest.mark.parametrize("kind", [list, dict])
@pytest.mark.parametrize("levels", [JSON_DEPTH_MAX, SCRUB_DEPTH_MAX, 400, 5000, 100_000])
def test_a_tool_result_kept_as_data_and_nested_too_deeply_does_not_stop_the_turn(
    levels: int, kind: type, redaction: Redaction | None
) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8gd29ybGQ="}}
    value = structure(levels, kind, {"password": PHRASE, "files": [image]})
    part = {"type": "tool_call_response", "id": "c1", "response": value}
    model = op("chat", **{"gen_ai.input.messages": [{"role": "tool", "parts": [part]}]})
    runner = tool(**{"anthropic.tool_result.content": [value]})
    envelope = build_envelope(turn_of(AGENT, runner, span(3, 1, "chat", model)), (), redaction)
    sent = json.dumps(envelope)
    assert PHRASE not in sent and "aGVsbG8gd29ybGQ=" not in sent
    assert [entry["span_id"][-1] for entry in envelope["spans"]] == ["1", "2", "3"]
    assert "result" in envelope["spans"][1]["payload"]
    [message] = envelope["spans"][2]["payload"]["input_messages"]
    assert message["parts"][0]["response"]
