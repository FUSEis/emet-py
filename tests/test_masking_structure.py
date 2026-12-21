"""Masking rules run on the app's values only, never on the envelope's own field names and fixed values."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from emet_sdk import Redaction
from emet_sdk._envelope import _file_descriptor, _files_described, build_envelope, masking_counts
from emet_sdk._redact import media_descriptor
from tests.test_envelope import op, span, turn_of

KEY = "k" * 32
CALL_IDS = ("toolu_alpha_one", "toolu_alpha_two")
RESPONSE_IDS = ("msg_first_call", "msg_second_call")
ANSWER = "Content Text spent 48,210 USD on paid_search."
SYSTEM = [{"type": "text", "content": "You answer spend questions for Content Text."}]
TOOLS = [
    {
        "type": "function",
        "name": "get_spend",
        "description": "Spend for Content Text",
        "parameters": {"properties": {"channel_name": {"description": "A channel"}}},
    }
]
# Every key and fixed value the envelope writes around the app's data
STRUCTURAL = {
    *("input_messages", "output_messages", "system_instructions", "tool_definitions"),
    *("arguments", "result", "query", "documents", "records"),
    *("role", "parts", "finish_reason", "type", "content", "id", "name", "response", "score"),
    *("user", "assistant", "text", "tool_call", "tool_call_response", "prompt_hash", "sha256"),
    *("chat", "execute_tool", "retrieval", "search_memory", "invoke_agent", "end_turn", "tool_use", "gcp.vertex_ai"),
    *("gen_ai.request.model", "gen_ai.request.max_tokens", "gen_ai.agent.name"),
    *CALL_IDS,
    *RESPONSE_IDS,
}


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "parts": [{"type": "text", "content": text}]}


def call(call_id: str, channel: str) -> dict[str, Any]:
    return {"type": "tool_call", "id": call_id, "name": "get_spend", "arguments": {"channel_name": channel}}


def result_part(call_id: str, text: str) -> dict[str, Any]:
    # The Anthropic SDK records a tool result as a list of content blocks
    return {"type": "tool_call_response", "id": call_id, "response": [{"type": "text", "text": text}]}


def result(call_id: str, spend: float) -> dict[str, Any]:
    return result_part(call_id, json.dumps({"client": "Content Text", "spend": spend}))


def model(span_id: int, response_id: str, stop: str, inputs: list[Any], outputs: list[Any], at: int) -> Any:
    attributes = op(
        "chat",
        **{
            "gen_ai.provider.name": "gcp.vertex_ai",
            "gen_ai.request.model": "claude-sonnet-4-5@20250929",
            "gen_ai.request.max_tokens": 1024,
            "gen_ai.response.id": response_id,
            "anthropic.message.stop_reason": stop,
            "gen_ai.system_instructions": json.dumps(SYSTEM),
            "gen_ai.tool.definitions": json.dumps(TOOLS),
            "gen_ai.input.messages": json.dumps(inputs),
            "gen_ai.output.messages": json.dumps([{"role": "assistant", "parts": outputs}]),
        },
    )
    return span(span_id, 1, "anthropic.messages.create", attributes, start=at, end=at + 1)


def tool(span_id: int, call_id: str, channel: str, spend: float, at: int) -> Any:
    attributes = op(
        "execute_tool",
        **{
            "gen_ai.tool.name": "get_spend",
            "gen_ai.tool.call.id": call_id,
            "gen_ai.tool.call.arguments": json.dumps({"channel_name": channel}),
            "gen_ai.tool.call.result": json.dumps({"client": "Content Text", "spend": spend}),
        },
    )
    return span(span_id, 1, "execute_tool get_spend", attributes, start=at, end=at + 1)


def spend_turn(redaction: Redaction | None) -> dict[str, Any]:
    """A Claude on Vertex turn: two tool calls, a retrieval, a memory read and a final answer."""
    question = user("What did Content Text spend on paid_search?")
    calls = [call(CALL_IDS[0], "paid_search"), call(CALL_IDS[1], "paid_social")]
    results = {"role": "user", "parts": [result(CALL_IDS[0], 48210.0), result(CALL_IDS[1], 9100.0)]}
    documents = [{"id": "doc_one", "content": "Content Text renewed its paid_search plan.", "score": 0.9}]
    records = [{"id": "mem_one", "content": "Content Text prefers weekly totals.", "score": 0.5}]
    spans = (
        span(1, None, "agent run", op("invoke_agent", **{"gen_ai.agent.name": "Content Text desk"}), end=20),
        model(2, RESPONSE_IDS[0], "tool_use", [question], calls, at=1),
        tool(3, CALL_IDS[0], "paid_search", 48210.0, at=3),
        tool(4, CALL_IDS[1], "paid_social", 9100.0, at=5),
        span(
            5,
            1,
            "docs",
            op("retrieval", **{"gen_ai.retrieval.query.text": "paid_search", "gen_ai.retrieval.documents": documents}),
            start=7,
            end=8,
        ),
        span(
            6,
            1,
            "memory",
            op("search_memory", **{"gen_ai.memory.query.text": "Content", "gen_ai.memory.records": records}),
            start=9,
            end=10,
        ),
        model(
            7,
            RESPONSE_IDS[1],
            "end_turn",
            [question, {"role": "assistant", "parts": calls}, results],
            [{"type": "text", "content": ANSWER}],
            at=11,
        ),
    )
    return build_envelope(turn_of(*spans), (), redaction)


def part_frame(part: Any) -> Any:
    if not isinstance(part, dict):
        return None
    return {"keys": sorted(part), "type": part.get("type"), "id": part.get("id")}


def message_frame(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "keys": sorted(message),
        "role": message.get("role"),
        "finish_reason": message.get("finish_reason"),
        "parts": [part_frame(p) for p in message.get("parts", [])],
    }


def frame(envelope: dict[str, Any]) -> bytes:
    """The envelope with the app's values taken out: what Emet parses, as the bytes it is sent as."""
    spans: list[dict[str, Any]] = []
    for entry in envelope["spans"]:
        payload = entry.get("payload", {})
        fixed = ("span_id", "parent_span_id", "kind", "operation", "status", "provider", "finish_reason")
        ids = ("tool_call_id", "response_id", "is_final_output")
        spans.append(
            {
                # Masking adds its own manifest to the turn
                "keys": sorted(key for key in entry if key != "attributes"),
                "fixed": {key: entry.get(key) for key in (*fixed, *ids)},
                "attributes": sorted(k for k in entry.get("attributes", {}) if not k.startswith("emet.")),
                "payload": sorted(payload),
                "messages": {
                    key: [message_frame(m) for m in payload.get(key, [])]
                    for key in ("input_messages", "output_messages")
                },
                "system": [part_frame(p) for p in payload.get("system_instructions", [])],
                "tools": [sorted(d) for d in payload.get("tool_definitions", [])],
                "rows": [sorted(r) for key in ("documents", "records") for r in payload.get(key, [])],
            }
        )
    return json.dumps(spans, sort_keys=True).encode()


def final_answer(envelope: dict[str, Any]) -> str:
    [final] = [s for s in envelope["spans"] if s.get("is_final_output")]
    [message] = final["payload"]["output_messages"]
    return "".join(p["content"] for p in message["parts"] if p["type"] == "text")


def assert_backend_accepts(envelope: dict[str, Any]) -> None:
    """The types Emet's payload serializers demand of each declared key (apps/api/serializers/payloads.py)."""

    def text(value: Any) -> bool:
        return value is None or isinstance(value, str)

    def blob(value: Any) -> bool:
        return value is None or isinstance(value, dict | str)

    def part(value: dict[str, Any]) -> None:
        assert all(text(value.get(key)) for key in ("type", "content", "name")), value
        assert blob(value.get("arguments")) and blob(value.get("response")), value

    for entry in envelope["spans"]:
        payload = entry.get("payload", {})
        assert all(isinstance(entry.get(k, ""), str) for k in ("operation", "provider", "finish_reason"))
        if entry["kind"] == "tool":
            assert blob(payload.get("arguments")) and blob(payload.get("result"))
        if entry["kind"] == "model":
            for instruction in payload.get("system_instructions", []):
                part(instruction)
            for key in ("input_messages", "output_messages"):
                for message in payload.get(key, []):
                    assert text(message.get("role")), message
                    for item in message.get("parts", []):
                        part(item)
            assert all(isinstance(d, dict) for d in payload.get("tool_definitions", []))
        if entry["kind"] in ("retrieval", "memory"):
            assert text(payload.get("query"))
            assert isinstance(payload.get("documents", []), list)
            for record in payload.get("records", []):
                assert text(record.get("content")), record


def app_text(envelope: dict[str, Any]) -> str:
    return json.dumps([s.get("payload") for s in envelope["spans"]])


def test_terms_named_like_envelope_fields_leave_the_structure_and_the_answer() -> None:
    redaction = Redaction(terms={"content co": ["Content"], "text co": ["Text"]}, key=KEY)
    envelope = spend_turn(redaction)
    assert frame(envelope) == frame(spend_turn(None))
    assert_backend_accepts(envelope)
    content, text = redaction.placeholder("Content"), redaction.placeholder("Text")
    assert final_answer(envelope) == f"{content} {text} spent 48,210 USD on paid_search."
    # Still masked wherever the app wrote them
    assert "Content Text" not in app_text(envelope)
    tools = [s["payload"] for s in envelope["spans"] if s["kind"] == "tool"]
    assert [t["result"]["client"] for t in tools] == [f"{content} {text}"] * 2


def test_a_loose_pattern_leaves_the_structure_and_the_answer() -> None:
    redaction = Redaction(patterns={"loose": r"[a-z]+_[a-z]+"})
    envelope = spend_turn(redaction)
    assert frame(envelope) == frame(spend_turn(None))
    assert_backend_accepts(envelope)
    assert final_answer(envelope) == "Content Text spent 48,210 USD on [REDACTED:loose]."
    assert "paid_search" not in app_text(envelope) and "paid_social" not in app_text(envelope)
    models = [s for s in envelope["spans"] if s["kind"] == "model"]
    assert [m["finish_reason"] for m in models] == ["tool_use", "end_turn"]
    assert {m["provider"] for m in models} == {"gcp.vertex_ai"}
    assert [s["operation"] for s in envelope["spans"]][1:4] == ["chat", "execute_tool", "execute_tool"]
    [prompt, hashed] = models[0]["payload"]["system_instructions"]
    assert prompt == {"type": "text", "content": SYSTEM[0]["content"]}
    assert (hashed["type"], hashed["name"]) == ("prompt_hash", "sha256")


@pytest.mark.parametrize(
    "rules",
    [
        {"patterns": {"loose": r"[a-z]+_[a-z]+"}},
        {"patterns": {"digits": r"\d+", "words": r"[a-z]+"}},
        {"terms": {"m": ["msg"], "t": ["toolu"], "one": ["one"], "first": ["first"]}},
    ],
)
def test_the_ids_emet_pairs_on_are_sent_as_recorded(rules: dict[str, Any]) -> None:
    envelope = spend_turn(Redaction(key=KEY, **rules))
    tools = [s for s in envelope["spans"] if s["kind"] == "tool"]
    models = [s for s in envelope["spans"] if s["kind"] == "model"]
    # Evidence is cited by the call id, and model calls sharing a response id count once
    assert [t["tool_call_id"] for t in tools] == list(CALL_IDS)
    assert [m["response_id"] for m in models] == list(RESPONSE_IDS)
    calls = [p["id"] for p in models[0]["payload"]["output_messages"][0]["parts"]]
    answers = [p["id"] for p in models[1]["payload"]["input_messages"][-1]["parts"]]
    assert calls == answers == list(CALL_IDS)


def test_no_rule_is_handed_a_structural_key_or_a_fixed_value(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    rules = Redaction.text

    def spy(self: Redaction, text: str, counts: dict[str, int]) -> str:
        seen.append(text)
        return rules(self, text, counts)

    monkeypatch.setattr(Redaction, "text", spy)
    # Rules that match every structural key and value, were they ever shown one
    redaction = Redaction(patterns={"any": r"[A-Za-z0-9_.]+"}, terms={name: [] for name in sorted(STRUCTURAL)}, key=KEY)
    envelope = spend_turn(redaction)
    assert seen and STRUCTURAL.isdisjoint(seen)
    assert frame(envelope) == frame(spend_turn(None))
    assert final_answer(envelope)
    assert_backend_accepts(envelope)


def test_the_prompt_text_is_masked_and_its_hash_is_of_the_original() -> None:
    redaction = Redaction(terms={"content co": ["Content"]}, patterns={"hex": r"[0-9a-f]{64}"}, key=KEY)
    envelope = spend_turn(redaction)
    expected = hashlib.sha256(SYSTEM[0]["content"].encode()).hexdigest()
    for entry in (s for s in envelope["spans"] if s["kind"] == "model"):
        [prompt, hashed] = entry["payload"]["system_instructions"]
        assert prompt["content"] == SYSTEM[0]["content"].replace("Content", str(redaction.placeholder("Content")))
        assert hashed == {"type": "prompt_hash", "name": "sha256", "content": expected}


def test_counts_cover_the_apps_values_only() -> None:
    redaction = Redaction(terms={"content co": ["Content"], "text co": ["Text"]}, key=KEY)
    envelope = spend_turn(redaction)
    # Each "Content Text" or "Content" the app wrote, twice per name where both appear
    occurrences = app_text(spend_turn(None)).count("Content") + app_text(spend_turn(None)).count("Text")
    agent_name = 2
    manifest = envelope["spans"][0]["attributes"]["emet.masking"]
    assert manifest["counts"] == {"term": occurrences + agent_name}
    assert masking_counts(envelope) == manifest["counts"]
    assert envelope["spans"][0]["attributes"]["emet.redactions"] == occurrences + agent_name
    assert (manifest["rules"], manifest["placeholder_prefix"]) == (["term"], "Client_")


def fields_turn(fields: list[str]) -> dict[str, Any]:
    arguments = json.dumps({"type": "row", "channel": "search"})
    spans = (
        span(1, None, "invoke_agent", op("invoke_agent")),
        span(2, 1, "execute_tool lookup", op("execute_tool", **{"gen_ai.tool.call.arguments": arguments})),
        model(3, "msg_1", "end_turn", [user("hello")], [{"type": "text", "content": "The answer."}], at=2),
    )
    return build_envelope(turn_of(*spans), (), Redaction(fields=fields) if fields else None)


def test_fields_named_like_fixed_envelope_keys_mask_the_apps_keys_only() -> None:
    names = ["type", "role", "id", "finish_reason", "parts", "output_messages", "system_instructions", "channel"]
    envelope = fields_turn(names)
    assert frame(envelope) == frame(fields_turn([]))
    assert_backend_accepts(envelope)
    assert envelope["spans"][1]["payload"]["arguments"] == {"type": "[MASKED:type]", "channel": "[MASKED:channel]"}
    assert final_answer(envelope) == "The answer."
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"] == {"field": 2}


def test_a_field_named_like_a_value_key_masks_the_value_and_keeps_the_key() -> None:
    envelope = fields_turn(["content", "arguments"])
    assert frame(envelope) == frame(fields_turn([]))
    assert_backend_accepts(envelope)
    assert envelope["spans"][1]["payload"]["arguments"] == "[MASKED:arguments]"
    assert final_answer(envelope) == "[MASKED:content]"


def test_a_key_the_app_wrote_is_still_masked() -> None:
    arguments = json.dumps({"Acme": {"Acme_spend": 5}, "type": "Acme"})
    spans = (
        span(1, None, "invoke_agent", op("invoke_agent")),
        span(2, 1, "tool", op("execute_tool", **{"gen_ai.tool.call.arguments": arguments})),
        model(3, "msg_1", "end_turn", [user("hi")], [{"type": "text", "content": "ok", "Acme": "Acme"}], at=2),
    )
    envelope = build_envelope(turn_of(*spans), (), Redaction(terms={"acme": ["Acme"]}, key=KEY))
    assert "acme" not in app_text(envelope).lower()


def chat(inputs: list[Any], redaction: Redaction | None) -> dict[str, Any]:
    spans = (span(1, None, "invoke_agent", op("invoke_agent")), model(2, "msg_1", "end_turn", inputs, [], at=1))
    return build_envelope(turn_of(*spans), (), redaction)["spans"][1]["payload"]


def tool_response(blocks: Any, redaction: Redaction | None = None, key: str = "response") -> Any:
    inputs = [{"role": "user", "parts": [{"type": "tool_call_response", "id": "c1", key: blocks}]}]
    spans = (span(1, None, "invoke_agent", op("invoke_agent")), model(2, "msg_1", "end_turn", inputs, [], at=1))
    envelope = build_envelope(turn_of(*spans), (), redaction)
    assert_backend_accepts(envelope)
    return envelope["spans"][1]["payload"]["input_messages"][0]["parts"][0]["response"]


def kept_blocks(blocks: Any, redaction: Redaction) -> Any:
    return json.loads(tool_response(blocks, redaction))


def test_text_blocks_in_a_tool_result_keep_their_type_and_text_key() -> None:
    redaction = Redaction(terms={"text co": ["Text"], "type co": ["Type"]}, key=KEY)
    text, kind = redaction.placeholder("Text"), redaction.placeholder("Type")
    # Blocks recorded as a JSON string are not unwrapped
    recorded = json.dumps([{"type": "text", "text": "Text rows"}])
    assert kept_blocks(recorded, redaction) == [{"type": "text", "text": f"{text} rows"}]
    # A block's other keys are the app's data
    blocks = [{"type": "text", "text": "x", "citations": None, "Text": "Text"}]
    assert kept_blocks(blocks, redaction) == [{"type": "text", "text": "x", "citations": None, text: text}]
    # Rows of the app's own with a type of their own are its data, keys and all
    assert kept_blocks([{"type": "Text", "text": "x"}], redaction) == [{kind: text, text: "x"}]


def test_a_field_named_text_masks_a_text_block_of_a_tool_result() -> None:
    masked = [{"type": "text", "text": "[MASKED:text]"}]
    recorded = json.dumps([{"type": "text", "text": "acme spend"}])
    assert kept_blocks(recorded, Redaction(fields=["text"])) == masked
    blocks = [{"type": "text", "text": "acme spend", "citations": None, "rows": 2}]
    assert kept_blocks(blocks, Redaction(fields=["text"])) == [{**masked[0], "citations": None, "rows": 2}]


CONTENT = [
    {"type": "text", "text": "hello Acme"},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "Acme"}},
    {"type": "tool_use", "id": "toolu_one", "name": "get_spend", "input": {"Acme": "Acme"}},
    {"type": "tool_result", "tool_use_id": "toolu_one", "content": [{"type": "text", "text": "Acme rows"}]},
    {"type": "tool_result", "tool_use_id": "toolu_two", "is_error": True, "cache_control": {"type": "ephemeral"}},
    {"type": "server_tool_use", "id": "srvtoolu_one", "name": "web_search", "input": {"query": "Acme"}},
    {
        "type": "web_search_tool_result",
        "tool_use_id": "srvtoolu_one",
        "content": [{"type": "web_search_result", "url": "https://Acme.example", "title": "Acme", "page_age": None}],
    },
    {"type": "image_url", "image_url": {"url": "https://Acme.example/a.png", "detail": "low"}},
    {"type": "input_audio", "input_audio": {"data": "Acme", "format": "wav"}},
    {"type": "file", "file": {"file_id": "Acme", "filename": "Acme.pdf"}},
    {"type": "refusal", "refusal": "Not about Acme"},
]


def shape(value: Any) -> Any:
    """A value's keys, block types and paired ids, without the app's values."""
    if isinstance(value, list):
        return [shape(item) for item in value]  # pyright: ignore[reportUnknownVariableType]
    if not isinstance(value, dict):
        return None
    kept = ("type", "id", "tool_use_id")
    return {k: v if k in kept else shape(v) for k, v in value.items() if k != "input"}  # pyright: ignore[reportUnknownVariableType]


@pytest.mark.parametrize(
    "rules",
    [
        {"terms": {"t": ["text"], "s": ["source"], "i": ["image"], "u": ["toolu", "tool", "use"], "a": ["Acme"]}},
        {"terms": {"k": ["url", "detail", "error", "type", "format", "file"], "v": ["ephemeral"], "a": ["Acme"]}},
        {"fields": ["type", "id", "tool_use_id"], "terms": {"a": ["Acme"]}},
        {"patterns": {"loose": r"[a-z]+_[a-z]+", "acme": "Acme"}},
    ],
)
def test_typed_content_blocks_keep_their_types_keys_and_ids(rules: dict[str, Any]) -> None:
    [sent] = chat([{"role": "user", "content": CONTENT}], Redaction(key=KEY, **rules))["input_messages"]
    assert shape(sent["content"]) == shape(CONTENT)
    assert "Acme" not in json.dumps(sent)


def test_a_block_of_no_known_type_is_the_apps_data() -> None:
    redaction = Redaction(terms={"a": ["Acme"]}, fields=["id"], key=KEY)
    content = [{"type": "Acme", "text": "x"}, {"type": "text", "text": "x", "id": "Acme"}, "Acme"]
    [sent] = chat([{"role": "user", "content": content}], redaction)["input_messages"]
    assert "Acme" not in json.dumps(sent)
    assert sent["content"][1] == {"type": "text", "text": "x", "id": "[MASKED:id]"}


def test_an_object_inside_a_block_keeps_only_the_providers_keys() -> None:
    redaction = Redaction(terms={"a": ["Acme"]}, key=KEY)
    acme = redaction.placeholder("Acme")
    content = [
        {"type": "tool_result", "tool_use_id": "toolu_one", "content": {"Acme": 1, "url": "Acme"}},
        {"type": "text", "text": "x", "cache_control": {"type": "Acme", "ttl": "5m"}},
    ]
    [sent] = chat([{"role": "user", "content": content}], redaction)["input_messages"]
    assert sent["content"][0]["content"] == {acme: 1, "url": acme}
    assert sent["content"][1]["cache_control"] == {"type": acme, "ttl": "5m"}


def test_a_tool_result_of_text_blocks_is_sent_as_its_text() -> None:
    assert tool_response([{"type": "text", "text": 'He said "15 degrees"'}]) == 'He said "15 degrees"'
    assert tool_response([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a\n\nb"
    # What the provider adds to a block is not the tool's result
    cached = {"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}, "citations": [{"cited_text": "x"}]}
    assert tool_response([cached]) == "a"
    assert tool_response(({"type": "text", "text": "a"},)) == "a"


def test_a_tool_result_holding_json_is_sent_as_the_object() -> None:
    text = json.dumps({"spend": 48210.55, "rows": ['a "quoted" row']})
    assert tool_response([{"type": "text", "text": text}]) == {"spend": 48210.55, "rows": ['a "quoted" row']}


def test_a_client_term_in_a_tool_result_is_masked_once() -> None:
    redaction = Redaction(terms={"acme": ["Acme"]}, key=KEY)
    placeholder = redaction.placeholder("Acme")
    rows = json.dumps({"client": "Acme", "note": 'Acme said "renew"'})
    spans = (
        span(1, None, "invoke_agent", op("invoke_agent")),
        model(2, "msg_1", "end_turn", [{"role": "user", "parts": [result_part("c1", rows)]}], [], at=1),
    )
    envelope = build_envelope(turn_of(*spans), (), redaction)
    assert_backend_accepts(envelope)
    response = envelope["spans"][1]["payload"]["input_messages"][0]["parts"][0]["response"]
    assert response == {"client": placeholder, "note": f'{placeholder} said "renew"'}
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"] == {"term": 2}
    assert "\\\\" not in json.dumps(envelope)
    assert tool_response([{"type": "text", "text": "Acme rows"}], redaction) == f"{placeholder} rows"


def test_a_field_rule_reaches_an_unwrapped_tool_result_as_the_response() -> None:
    blocks = [{"type": "text", "text": "acme spend"}]
    assert tool_response(blocks, Redaction(fields=["response"])) == "[MASKED:response]"
    rows = [{"type": "text", "text": json.dumps({"client": "acme", "rows": 2})}]
    assert tool_response(rows, Redaction(fields=["client"])) == {"client": "[MASKED:client]", "rows": 2}


def test_a_field_named_text_still_masks_an_unwrapped_tool_result() -> None:
    redaction = Redaction(fields=["text"], terms={"text co": ["Text"]}, key=KEY)
    assert tool_response([{"type": "text", "text": "acme spend"}], redaction) == "[MASKED:text]"
    assert tool_response([{"type": "text", "text": json.dumps({"rows": 2})}], redaction) == "[MASKED:text]"
    blocks = [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]
    assert tool_response(blocks, redaction) == "[MASKED:text]\n\n[image not sent]\n\n[MASKED:text]"
    spans = (
        span(1, None, "invoke_agent", op("invoke_agent")),
        model(2, "msg_1", "end_turn", [{"role": "user", "parts": [result_part("c1", "acme spend")]}], [], at=1),
    )
    envelope = build_envelope(turn_of(*spans), (), Redaction(fields=["text"]))
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"] == {"field": 1}
    # A list that stays the app's own is counted once, as before
    kept = [{"type": "text", "text": "a"}, {"type": "error"}]
    assert json.loads(tool_response(kept, Redaction(fields=["text"]))) == [
        {"type": "text", "text": "[MASKED:text]"},
        kept[1],
    ]


def test_a_field_naming_a_search_result_key_masks_it_in_an_unwrapped_tool_result() -> None:
    block = {
        "type": "search_result",
        "source": "kb://article-12",
        "title": "Refund policy",
        "content": [{"type": "text", "text": "Refunds take 5 days."}],
    }
    assert (
        tool_response([block], Redaction(fields=["title"])) == "[MASKED:title]\nkb://article-12\nRefunds take 5 days."
    )
    assert (
        tool_response([block], Redaction(fields=["source"])) == "Refund policy\n[MASKED:source]\nRefunds take 5 days."
    )
    assert tool_response([block], Redaction(fields=["text"])) == "Refund policy\nkb://article-12\n[MASKED:text]"
    assert tool_response([block], Redaction(fields=["content"])) == "Refund policy\nkb://article-12\n[MASKED:content]"


def test_a_file_in_a_tool_result_is_described_not_sent() -> None:
    data = "aGVsbG8="
    blocks = [
        {"type": "text", "text": "15 degrees"},
        {"type": "image"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
        {"type": "document", "source": {"type": "url", "url": "https://files.example/q3.pdf"}, "title": "Q3"},
    ]
    response = tool_response(blocks)
    assert response.split("\n\n") == [
        "15 degrees",
        "[image not sent]",
        media_descriptor("image/png", data),
        "[document not sent]",
    ]
    assert data not in response and "files.example" not in response


def test_search_results_in_a_tool_result_are_sent_as_text() -> None:
    block = {
        "type": "search_result",
        "source": "kb://article-12",
        "title": "Refund policy",
        "content": [{"type": "text", "text": "Refunds take 5 days."}],
        "citations": {"enabled": True},
    }
    assert tool_response([block]) == "Refund policy\nkb://article-12\nRefunds take 5 days."


def test_nested_search_results_are_read_once_per_level(monkeypatch: pytest.MonkeyPatch) -> None:
    from emet_sdk import _envelope

    levels = 40
    block: dict[str, Any] = {"type": "text", "text": "Refunds take 5 days."}
    for n in range(levels):
        block = {"type": "search_result", "source": f"kb://{n}", "title": "t", "content": [block]}
    reads = 0
    read = _envelope._block_text

    def counted(*args: Any) -> Any:
        nonlocal reads
        reads += 1
        return read(*args)

    monkeypatch.setattr(_envelope, "_block_text", counted)
    assert tool_response([block]).endswith("kb://0\nRefunds take 5 days.")
    assert reads == 2 * (levels + 1)
    reads = 0
    masked = tool_response([block], Redaction(fields=["source"]))
    assert masked.count("[MASKED:source]") == levels and "kb://" not in masked
    assert reads == 2 * (levels + 1)


def test_a_list_the_tool_returned_stays_the_apps_data() -> None:
    redaction = Redaction(terms={"text co": ["Text"]}, key=KEY)
    text = redaction.placeholder("Text")
    assert tool_response([6800, 7100]) == "[6800, 7100]"
    assert tool_response([]) == "[]"
    # A row with a key no provider block has stays a row of the list
    rows = tool_response([{"type": "text", "text": "x", "note": "Text"}], redaction)
    assert json.loads(rows) == [{"type": "text", "text": "x", "note": text}]
    assert json.loads(tool_response([{"type": "invoice", "amount": 5}])) == [{"type": "invoice", "amount": 5}]
    for rows in ([{"type": "error"}], [{"type": "invoice"}, {"type": "refund", "cache_control": None}]):
        assert json.loads(tool_response(rows)) == rows
    assert json.loads(tool_response([{"type": "text", "text": "a"}, {"type": "error"}])) == [
        {"type": "text", "text": "a"},
        {"type": "error"},
    ]


PNG = "aGVsbG8="
PDF = "JVBERi0xLjQ="
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
DOCUMENT = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": PDF},
    "title": "Q3",
}
PLAIN = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "Q3 board notes"}}


def described(block: dict[str, Any]) -> dict[str, Any]:
    source = block["source"]
    return {**block, "source": {**source, "data": media_descriptor(source["media_type"], source["data"])}}


@pytest.mark.parametrize("redaction", [None, Redaction(terms={"acme": ["Acme"]}, key=KEY)])
def test_a_file_in_a_list_kept_as_the_apps_data_is_described_not_sent(redaction: Redaction | None) -> None:
    by_url = {"type": "image", "source": {"type": "url", "url": "https://files.example/a.png"}}
    nested = {"type": "document", "source": {"type": "content", "content": (IMAGE, {"type": "text", "text": "a"})}}
    rows = [IMAGE, DOCUMENT, PLAIN, by_url, nested, {"type": "invoice", "amount": 5}, 7]
    sent = tool_response(rows, redaction)
    assert PNG not in sent and PDF not in sent and "board notes" not in sent
    assert json.loads(sent) == [
        described(IMAGE),
        described(DOCUMENT),
        described(PLAIN),
        by_url,
        {
            "type": "document",
            "source": {"type": "content", "content": [described(IMAGE), {"type": "text", "text": "a"}]},
        },
        {"type": "invoice", "amount": 5},
        7,
    ]
    # A file block with a key of the app's own, in a tuple, inside an object
    noted = {**IMAGE, "note": "chart"}
    assert json.loads(tool_response(((noted,), {"type": "error"}), redaction)) == [
        [described(noted)],
        {"type": "error"},
    ]
    assert tool_response({"chart": IMAGE, "rows": 2}, redaction) == {"chart": described(IMAGE), "rows": 2}
    assert json.loads(tool_response([noted], redaction, key="result")) == [described(noted)]


def test_a_file_held_as_bytes_is_described_not_sent() -> None:
    # Only structured span values carry bytes, so this checks the walker itself
    raw = b"\x89PNG\r\n\x1a\n"
    source: dict[str, Any] = {"type": "base64", "media_type": "image/png", "data": raw}
    image: dict[str, Any] = {"type": "image", "source": source}
    expected = f"[image/png not sent: {len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()}]"
    assert _files_described([image, {"type": "error"}]) == [
        {"type": "image", "source": {**source, "data": expected}},
        {"type": "error"},
    ]
    assert _file_descriptor({**image, "source": {**source, "data": bytearray(raw)}}) == expected


def test_a_list_a_tool_returned_through_pydantic_ai_stays_a_list() -> None:
    # Pydantic AI records what the tool returned, under result. No provider wrapped it in blocks
    for rows in (
        [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        [{"type": "image"}, {"type": "document", "title": "Q3", "context": "board"}],
        [{"type": "tool_reference", "tool_name": "get_spend"}],
    ):
        assert json.loads(tool_response(rows, key="result")) == rows
    redaction = Redaction(fields=["text"])
    assert json.loads(tool_response([{"type": "text", "text": "a"}], redaction, key="result")) == [
        {"type": "text", "text": "[MASKED:text]"}
    ]
    assert tool_response([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a\n\nb"


def test_a_block_the_provider_records_by_type_alone_is_named_not_sent() -> None:
    # The Anthropic SDK records every block but text and search results as its type alone
    blocks = [{"type": "text", "text": "a"}, {"type": "tool_reference"}, {"type": "browser_state"}, {"type": "unknown"}]
    assert tool_response(blocks).split("\n\n") == [
        "a",
        "[tool_reference not sent]",
        "[browser_state not sent]",
        "[unknown not sent]",
    ]
    assert tool_response([{"type": "tool_reference", "tool_name": "get_weather"}]) == "[tool_reference not sent]"


def test_nested_tuples_are_masked_like_lists() -> None:
    # OpenTelemetry 1.45 and later hand nested values over as tuples
    documents = ({"content": "Acme renewed", "tags": ("Acme", ("Acme",))},)
    spans = (
        span(1, None, "invoke_agent", op("invoke_agent")),
        span(2, 1, "docs", op("retrieval", **{"gen_ai.retrieval.documents": documents})),
    )
    envelope = build_envelope(turn_of(*spans), (), Redaction(terms={"acme": ["Acme"]}, key=KEY))
    assert "Acme" not in json.dumps(envelope)
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"] == {"term": 3}


def test_only_the_hash_the_sdk_wrote_is_exempt_from_the_rules() -> None:
    secret = "sk-ant-" + "a" * 40
    part = {"type": "prompt_hash", "name": "acme", "content": f"acme {secret} 123", "extra": "acme"}
    redaction = Redaction(terms={"Acme": ["acme"]}, patterns={"digits": r"\d+"}, key=KEY)
    payload = chat([{"role": "user", "parts": [part]}], redaction)
    [sent] = payload["input_messages"][0]["parts"]
    assert sent["type"] == "prompt_hash"
    assert "acme" not in json.dumps(sent) and secret not in json.dumps(sent) and "123" not in json.dumps(sent)
    assert payload["system_instructions"] == chat([], None)["system_instructions"]


def legacy_call(call_id: str) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": "get_spend", "arguments": '{"client": "Acme"}'}}


@pytest.mark.parametrize(
    "rules",
    [
        {"fields": ["id", "type"]},
        {"patterns": {"cid": r"call_\d"}},
        {"terms": {"c": ["call"], "f": ["function"], "n": ["name"], "g": ["arguments"]}},
    ],
)
def test_legacy_tool_calls_keep_their_ids_and_keys(rules: dict[str, Any]) -> None:
    function = {"name": "get_spend", "arguments": '{"client": "Acme"}'}
    message = {
        "role": "assistant",
        "tool_calls": [legacy_call("call_1"), legacy_call("call_2")],
        "function_call": function,
    }
    merged: dict[str, Any] = {**rules, "terms": {**rules.get("terms", {}), "a": ["Acme"]}}
    redaction = Redaction(key=KEY, **merged)
    [sent] = chat([message], redaction)["input_messages"]
    assert [(c["id"], c["type"], sorted(c["function"])) for c in sent["tool_calls"]] == [
        ("call_1", "function", ["arguments", "name"]),
        ("call_2", "function", ["arguments", "name"]),
    ]
    assert sorted(sent["function_call"]) == ["arguments", "name"]
    assert sent["function_call"]["name"] == "get_spend"
    assert "Acme" not in json.dumps(sent)


def test_a_legacy_tool_call_type_the_app_made_up_is_masked() -> None:
    message = {"role": "assistant", "tool_calls": [{**legacy_call("call_1"), "type": "Acme"}]}
    [sent] = chat([message], Redaction(terms={"a": ["Acme"]}, key=KEY))["input_messages"]
    assert "Acme" not in json.dumps(sent) and sent["tool_calls"][0]["id"] == "call_1"


@pytest.mark.parametrize("key", ["mime_type", "media_type"])
def test_a_media_parts_type_key_is_never_renamed(key: str) -> None:
    part = {"type": "image", key: "image/png", "content": "aGVsbG8="}
    redaction = Redaction(terms={"m": ["media", "mime"]}, key=KEY)
    [sent] = chat([{"role": "user", "parts": [part]}], redaction)["input_messages"][0]["parts"]
    assert sorted(sent) == sorted(part) and sent["type"] == "image"
    assert sent["content"].startswith("[image/png not sent: 5 bytes")


def test_the_sdks_own_resource_fields_are_sent_as_written() -> None:
    redaction = Redaction(terms={"e": ["emet", "sdk"]}, patterns={"version": r"\d+\.\d+\.\d+"}, key=KEY)
    resource = spend_turn(redaction)["resource"]
    assert resource["telemetry.sdk.name"] == spend_turn(None)["resource"]["telemetry.sdk.name"] == "emet-sdk"
    assert resource["telemetry.sdk.version"] == spend_turn(None)["resource"]["telemetry.sdk.version"]
