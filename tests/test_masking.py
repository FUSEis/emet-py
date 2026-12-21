from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from emet_sdk import Redaction
from emet_sdk._envelope import build_envelope
from emet_sdk._masking import from_environment
from emet_sdk._processor import CapturedTurn
from emet_sdk._redact import Scrubber
from emet_sdk._turn import TurnInfo
from tests.fixtures import load_turn, read
from tests.test_envelope import op, span, turn_of

KEY = "k" * 32
TERMS = {"acme": ["Acme", "Acme Corp", "ACME"], "globex": ["Globex", "Globex Inc"]}


def masked(text: str, **rules: Any) -> str:
    return Redaction(key=KEY, **rules).text(text, {})


# Terms


def test_each_client_gets_its_own_stable_placeholder() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    acme, globex = redaction.placeholder("acme"), redaction.placeholder("globex")
    assert acme and globex and acme != globex
    assert acme.startswith("Client_")
    # Same key, new process: the same placeholder, so turns of one conversation agree
    assert Redaction(terms=TERMS, key=KEY).placeholder("Acme") == acme
    assert Redaction(terms=TERMS, key="x" * 32).placeholder("Acme") != acme


def test_aliases_map_to_their_clients_placeholder() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    acme = redaction.placeholder("acme")
    counts: dict[str, int] = {}
    text = redaction.text("Acme Corp and ACME and acme's  team and Acme   Corp", counts)
    assert text == f"{acme} and {acme} and {acme}'s  team and {acme}"
    assert counts == {"term": 4}


def test_a_client_swap_stays_visible() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    acme, globex = redaction.placeholder("acme"), redaction.placeholder("globex")
    evidence = redaction.text("Acme CTR 2.1%, Globex CTR 3.4%", {})
    claim = redaction.text("Globex's CTR was 2.1%", {})
    assert evidence == f"{acme} CTR 2.1%, {globex} CTR 3.4%"
    assert claim == f"{globex}'s CTR was 2.1%"


def test_a_name_inside_an_id_host_or_path_is_replaced_and_the_rest_kept() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    acme = redaction.placeholder("acme")
    text = redaction.text("see acme-prod-01, https://acme.com/report and ops@acme.example. Acme.", {})
    assert "acme" not in text.lower()
    assert text == f"see {acme}-prod-01, https://{acme}.com/report and ops@{acme}.example. {acme}."


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Acme_Holiday_2026 campaign", "{acme}_Holiday_2026 campaign"),
        ('{"acme_spend": 5}', '{{"{acme}_spend": 5}}'),
        ("#acme_renewals and campaign_acme_q4", "#{acme}_renewals and campaign_{acme}_q4"),
        ("acme-corp and acme_corp and acme%20corp", "{acme} and {acme} and {acme}"),
        ("Acme/Globex", "{acme}/{globex}"),
        ("Acme-Globex merger", "{acme}-{globex} merger"),
        ("acme.com/reports/2026-12-04", "{acme}.com/reports/2026-12-04"),
    ],
)
def test_names_joined_into_ids_are_masked_one_by_one(text: str, expected: str) -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    names = {"acme": redaction.placeholder("acme"), "globex": redaction.placeholder("globex")}
    assert redaction.text(text, {}) == expected.format(**names)


def test_an_alias_ending_in_a_dot_matches() -> None:
    redaction = Redaction(terms={"x": ["Initech Co.", "Acme Inc."]}, key=KEY)
    x = redaction.placeholder("x")
    assert redaction.text("Initech Co. spend and Acme Inc. and initech co", {}) == f"{x}. spend and {x}. and {x}"


def test_a_longer_client_name_keeps_its_own_placeholder() -> None:
    redaction = Redaction(terms={"acme": ["Acme"], "acme bank": ["Acme Bank"]}, key=KEY)
    acme, bank = redaction.placeholder("acme"), redaction.placeholder("acme bank")
    assert redaction.text("Acme-Bank and Acme", {}) == f"{bank} and {acme}"


@pytest.mark.parametrize(
    "text",
    [
        "P\u0130NNACLE",
        "P\u0131nnacle",
        "pinnacle",
        "\u017fterling",
        "STERLING",
        "Société Générale",
        "Socie\u0301te\u0301 Ge\u0301ne\u0301rale",
        "NESTLÉ",
        "Nestle\u0301",
    ],
)
def test_case_and_accent_variants_never_crash_and_are_masked(text: str) -> None:
    terms = {"p": ["Pinnacle"], "s": ["Sterling"], "sg": ["Société Générale"], "n": ["Nestle"]}
    redaction = Redaction(terms=terms, key=KEY)
    counts: dict[str, int] = {}
    masked_text = redaction.text(f"about {text} today", counts)
    assert masked_text.startswith("about Client_") and masked_text.endswith(" today")
    assert counts == {"term": 1}


def test_an_accented_alias_leaves_the_plain_word_alone() -> None:
    # Accents fold one way: alias Nestle matches Nestlé, but alias Rosé never turns "rose" into a client
    assert masked("CTR rose 12% and Rosé spend", terms={"r": ["Rosé"]}).startswith("CTR rose 12% and Client_")


def test_a_curly_apostrophe_matches_a_straight_one() -> None:
    assert masked("L\u2019Oreal spend", terms={"loreal": ["L'Oreal"]}).startswith("Client_")


@pytest.mark.parametrize("text", ["Acme2026 launch", "acme24_bf", "Q4Acme spend"])
def test_a_name_next_to_digits_is_masked(text: str) -> None:
    assert "acme" not in masked(text, terms=TERMS).lower()


@pytest.mark.parametrize(
    "text", ["Spend for Target. Media costs rose 4%.", "Top client: Target.\nMedia fees were flat."]
)
def test_a_two_word_name_never_spans_a_sentence_break(text: str) -> None:
    redaction = Redaction(terms={"target": ["Target"], "target media": ["Target Media"]}, key=KEY)
    out = redaction.text(text, {})
    assert str(redaction.placeholder("target")) in out and "Media" in out
    assert str(redaction.placeholder("target media")) not in out


def test_an_alias_with_digits_keeps_digit_edges() -> None:
    assert masked("13M impressions and 3M spend", terms={"3m": ["3M"]}).startswith("13M impressions and Client_")


def test_a_name_inside_a_longer_word_is_left_alone() -> None:
    assert masked("Acmeco and Globexian", terms=TERMS) == "Acmeco and Globexian"


def test_numbers_dates_and_metric_names_are_never_touched_by_terms() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    text = redaction.text("Acme spend 48210.55 USD on 2026-11-03, CTR 2.1%", {})
    assert text.endswith(" spend 48210.55 USD on 2026-11-03, CTR 2.1%")


def test_reveal_puts_the_display_names_back() -> None:
    redaction = Redaction(terms=TERMS, key=KEY)
    sent = redaction.text("Acme's CTR increased by 14% last month", {})
    assert redaction.reveal(f"Verified: {sent}") == "Verified: Acme's CTR increased by 14% last month"
    assert set(redaction.placeholder_names.values()) == {"Acme", "Globex"}


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ({"terms": TERMS, "key": None}, "terms needs a key"),
        ({"terms": TERMS, "key": "short"}, "terms needs a key"),
        ({"terms": {"a": ["Shared"], "b": ["shared"]}, "key": KEY}, "belongs to both"),
        ({"hide": ["everything"]}, "Unknown hide"),
        ({"pii": ["ssn"]}, "Unknown pii"),
        ({"pii": ["phone"]}, "Unknown pii"),
        ({"patterns": {"bad": "("}}, "does not compile"),
    ],
)
def test_a_bad_rule_raises_at_startup(rules: dict[str, Any], message: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMET_REDACTION_KEY", raising=False)
    with pytest.raises(ValueError, match=message):
        Redaction(**rules)


@pytest.mark.parametrize(
    "rules",
    [
        {"hide_tools": "crm_lookup"},
        {"fields": "ssn"},
        {"pii": "email"},
        {"hide": "tool_results"},
        {"terms": {"acme": "Acme"}, "key": KEY},
    ],
)
def test_a_single_string_where_a_list_belongs_raises(rules: dict[str, Any]) -> None:
    with pytest.raises(TypeError, match="takes a list"):
        Redaction(**rules)


def test_a_generator_of_rules_is_read_once() -> None:
    assert Redaction(hide=(name for name in ["user", "tool_results"])).hide == {"user", "tool_results"}


def test_the_key_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMET_REDACTION_KEY", KEY)
    assert Redaction(terms=TERMS).placeholder("acme") == Redaction(terms=TERMS, key=KEY).placeholder("acme")


# Personal data patterns


def test_email_is_masked() -> None:
    assert masked("mail ada@acme.example now", pii=["email"]) == "mail [REDACTED:email] now"


@pytest.mark.parametrize(
    "text",
    [
        "spend 48210.55 USD",
        "impressions 1,204,550 and clicks 38,112",
        "on 2026-11-03 10:30 and 11/03/2026",
        "ctr 2.1% cpm 4.35 roas 3.2x",
        "trace 01a17f7e-d244-7192-8444-d31616de69a6",
        "user@ and @handle",
    ],
)
def test_metrics_dates_and_ids_are_not_personal_data(text: str) -> None:
    assert masked(text, pii=["email"]) == text


def test_customer_patterns_run_first_and_are_counted() -> None:
    counts: dict[str, int] = {}
    redaction = Redaction(patterns={"client_id": r"CL-\d{6}"}, pii=["email"], key=KEY)
    assert redaction.text("CL-123456 and ada@acme.example", counts) == "[REDACTED:client_id] and [REDACTED:email]"
    assert counts == {"client_id": 1, "email": 1}


# The envelope


def tool_turn(redaction: Redaction | None) -> dict[str, Any]:
    return build_envelope(load_turn(read("pydantic_ai_tool_turn", "spans")), (), redaction)


def without_the_answer(envelope: dict[str, Any]) -> str:
    """The envelope minus the agent's answer, which Emet checks and so is never hidden.

    The fixture's test model answers by echoing its tool results.
    """
    spans = [dict(s) for s in envelope["spans"]]
    for entry in spans:
        if entry.get("is_final_output"):
            entry["payload"] = {k: v for k, v in entry["payload"].items() if k != "output_messages"}
    return json.dumps(spans)


def test_no_redaction_builds_exactly_what_it_built_before() -> None:
    assert tool_turn(None) == build_envelope(load_turn(read("pydantic_ai_tool_turn", "spans")))
    assert "emet.masking" not in json.dumps(tool_turn(None))


def test_a_masked_turn_sends_none_of_the_listed_values() -> None:
    redaction = Redaction(hide=["tool_results"], terms={"acme": ["Acme"]}, pii=["email"], key=KEY)
    text = without_the_answer(tool_turn(redaction))
    # The spend figure is in tool results, so it must be gone from the tool span and every message copy
    for value in ("48210.55", "6800", "acme", "ada@"):
        assert value not in text.lower()
    assert "[HIDDEN:tool_result]" in text


def test_hidden_tool_arguments_keep_their_key_so_emet_sees_them_withheld() -> None:
    envelope = tool_turn(Redaction(hide=["tool_arguments"]))
    tools = [s for s in envelope["spans"] if s["kind"] == "tool"]
    assert {t["payload"]["arguments"] for t in tools} == {"[HIDDEN:tool_arguments]"}
    calls = [
        p
        for s in envelope["spans"]
        if s["kind"] == "model"
        for m in s["payload"].get("input_messages", []) + s["payload"].get("output_messages", [])
        for p in m["parts"]
        if p["type"] == "tool_call"
    ]
    assert calls and {p["arguments"] for p in calls} == {"[HIDDEN:tool_arguments]"}


def test_hide_tools_hides_one_tool_everywhere_and_nothing_else() -> None:
    envelope = tool_turn(Redaction(hide_tools=["get_spend"]))
    text = without_the_answer(envelope)
    assert "48210.55" not in text
    assert "6800" in text  # get_daily is untouched
    get_spend = next(s for s in envelope["spans"] if s.get("tool_name") == "get_spend")
    assert get_spend["payload"] == {"arguments": "[HIDDEN:tool_arguments]", "result": "[HIDDEN:tool_result]"}


def test_hiding_user_messages_and_the_user() -> None:
    envelope = tool_turn(Redaction(hide=["user_messages", "user"]))
    text = json.dumps(envelope)
    assert "What did we spend on paid search?" not in text
    assert "[HIDDEN:user_message]" in text
    assert envelope["enduser_ref"] == ""


def test_the_user_goes_through_the_same_rules() -> None:
    assert tool_turn(Redaction(pii=["email"]))["enduser_ref"] == "[REDACTED:email]"


def test_fields_mask_values_inside_json_string_results() -> None:
    envelope = build_envelope(
        turn_of(
            span(
                1,
                None,
                "tool",
                op(
                    "execute_tool",
                    **{
                        "gen_ai.tool.name": "lookup",
                        "gen_ai.tool.call.arguments": '{"q": 1}',
                        "gen_ai.tool.call.result": '[{"Account_Number": 99812, "spend": 120.5}]',
                    },
                ),
            )
        ),
        (),
        Redaction(fields=["account_number"]),
    )
    result = json.loads(envelope["spans"][1]["payload"]["result"])
    assert result == [{"Account_Number": "[MASKED:account_number]", "spend": 120.5}]


def test_the_manifest_says_what_ran_and_never_names_a_client() -> None:
    redaction = Redaction(hide=["tool_results"], terms=TERMS, pii=["email"], key=KEY)
    envelope = tool_turn(redaction)
    manifest = envelope["spans"][0]["attributes"]["emet.masking"]
    assert manifest["version"] == 1
    assert manifest["hidden"] == ["tool_results"]
    assert manifest["rules"] == ["email", "term"]
    assert manifest["placeholder_prefix"] == "Client_"
    assert manifest["counts"]["hidden:tool_results"] >= 1
    assert manifest["counts"]["secret"] >= 2
    assert "acme" not in json.dumps(manifest).lower()
    assert envelope["spans"][0]["attributes"]["emet.redactions"] >= sum(
        v for k, v in manifest["counts"].items() if not k.startswith("hidden:")
    )


def test_the_manifest_counts_hidden_tools_that_ran_not_the_ones_configured() -> None:
    envelope = tool_turn(Redaction(hide_tools=["get_spend", "never_called"]))
    assert envelope["spans"][0]["attributes"]["emet.masking"]["hidden_tools"] == 1


def test_environment_adds_hiding_and_never_removes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMET_HIDE_TOOL_RESULTS", "true")
    monkeypatch.setenv("EMET_HIDE_USER", "no")
    from_env = from_environment(None)
    assert from_env is not None and from_env.hide == {"tool_results"}
    code = Redaction(hide=["tool_arguments"])
    combined = from_environment(code)
    assert combined is not None and combined.hide == {"tool_arguments", "tool_results"}
    assert code.hide == {"tool_arguments"}  # the caller's rules are left as they were
    monkeypatch.delenv("EMET_HIDE_TOOL_RESULTS")
    assert from_environment(None) is None


@pytest.mark.parametrize("value", ["enabled", "ture", "y", "maybe"])
def test_a_hiding_variable_that_is_not_true_or_false_raises(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMET_HIDE_TOOL_RESULTS", value)
    with pytest.raises(ValueError, match="EMET_HIDE_TOOL_RESULTS must be true or false"):
        from_environment(None)


def test_an_unknown_hiding_variable_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMET_HIDE_TOOL_RESULT", "true")
    with pytest.raises(ValueError, match="EMET_HIDE_TOOL_RESULT is not a hiding variable"):
        from_environment(None)


def test_hidden_retrieval_documents_and_memory_records_keep_a_valid_shape() -> None:
    documents = json.dumps([{"id": "d1", "content": "Acme renewal terms"}])
    envelope = build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")),
            span(2, 1, "search", op("retrieval", **{"gen_ai.retrieval.documents": documents})),
            span(3, 1, "recall", op("search_memory", **{"gen_ai.memory.records": documents})),
        ),
        (),
        Redaction(hide=["retrieval_documents"]),
    )
    search, recall = envelope["spans"][1], envelope["spans"][2]
    assert search["payload"]["documents"] == ["[HIDDEN:retrieval_documents]"]
    assert recall["payload"]["records"] == [{"content": "[HIDDEN:retrieval_documents]"}]
    assert "Acme" not in json.dumps(envelope)


@pytest.mark.parametrize("result", ["[not json", "{also not", "plain text", "[1, 2]"])
def test_fields_leave_text_that_is_not_a_json_object_as_text(result: str) -> None:
    envelope = build_envelope(
        turn_of(
            span(
                1,
                None,
                "tool",
                op("execute_tool", **{"gen_ai.tool.call.arguments": "{}", "gen_ai.tool.call.result": result}),
            )
        ),
        (),
        Redaction(fields=["account_number"]),
    )
    assert envelope["spans"][1]["payload"]["result"] == result


def tool_span(result: Any, **extra: Any) -> Any:
    return span(
        2,
        1,
        "tool",
        op(
            "execute_tool",
            **{
                "gen_ai.tool.name": "crm_lookup",
                "gen_ai.tool.call.arguments": "{}",
                "gen_ai.tool.call.result": result,
                **extra,
            },
        ),
    )


@pytest.mark.parametrize(
    "result",
    [
        json.dumps(["Notes:\nAcme renewed\n4111111111111111\n+14155552671", "Société Générale"]),
        json.dumps(["Notes:\nAcme renewed\n4111111111111111\n+14155552671", "Société Générale"], ensure_ascii=False),
    ],
)
def test_rules_see_through_json_escapes_in_list_results(result: str) -> None:
    cards_and_phones = {"card": r"\d{16}", "phone": r"\+\d{11}"}
    redaction = Redaction(terms={"acme": ["Acme"], "sg": ["Société Générale"]}, patterns=cards_and_phones, key=KEY)
    envelope = build_envelope(turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(result)), (), redaction)
    sent = json.dumps(envelope, ensure_ascii=False)
    for leaked in ("Acme", "4111", "4155552671", "Soci", "\\u00e9"):
        assert leaked not in sent
    assert json.loads(envelope["spans"][1]["payload"]["result"])[0].startswith("Notes:\nClient_")


@pytest.mark.parametrize(
    "result",
    [
        str([{"note": "x\nAcme renewed", "card": "y\n4111111111111111"}]),
        "\n".join(json.dumps({"note": f"{i}\nAcme", "card": "\n4111111111111111"}) for i in range(2)),
        json.dumps(json.dumps(["\nAcme", "\n4111111111111111"])),
    ],
)
def test_escapes_in_text_that_is_not_one_json_value_are_boundaries(result: str) -> None:
    redaction = Redaction(terms={"acme": ["Acme"]}, patterns={"card": r"\d{16}"}, key=KEY)
    envelope = build_envelope(turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(result)), (), redaction)
    sent = json.dumps(envelope)
    assert "Acme" not in sent and "4111" not in sent


def test_a_json_result_no_rule_touches_is_sent_byte_for_byte() -> None:
    result = '[{"spend": 0.10, "cpm": 1E3}]'
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(result)), (), Redaction(pii=["email"])
    )
    assert envelope["spans"][1]["payload"]["result"] == result


def test_numbers_are_masked_only_when_a_rule_matches_all_of_them() -> None:
    arguments = json.dumps({"account": 12345678, "card": 4111111111111111, "spend": 48210, "long": 123456789})
    redaction = Redaction(patterns={"acct": r"\b\d{8}\b", "card": r"^4\d{15}$"}, key=KEY)
    envelope = build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")), tool_span("{}", **{"gen_ai.tool.call.arguments": arguments})
        ),
        (),
        redaction,
    )
    assert envelope["spans"][1]["payload"]["arguments"] == {
        "account": "[REDACTED:acct]",
        "card": "[REDACTED:card]",
        "spend": 48210,
        "long": 123456789,
    }
    # A rule that matches part of a number leaves it whole
    partial = Redaction(patterns={"acct": r"\d{4}"}, key=KEY)
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(json.dumps({"n": 48210}))), (), partial
    )
    assert envelope["spans"][1]["payload"]["result"] == {"n": 48210}


def failing_tool(**rules: Any) -> dict[str, Any]:
    return build_envelope(load_turn(read("pydantic_ai_failed_tool", "spans")), (), Redaction(**rules))


@pytest.mark.parametrize(
    "rules", [{"hide_tools": ["broken"]}, {"hide": ["tool_results"]}, {"hide": ["tool_arguments"]}]
)
def test_a_hidden_tools_error_message_is_hidden_and_its_type_kept(rules: dict[str, Any]) -> None:
    envelope = failing_tool(**rules)
    [tool] = [s for s in envelope["spans"] if s["kind"] == "tool"]
    assert tool["error_message"] == "[HIDDEN:tool_error]"
    assert tool["error_type"]
    assert "postgres" not in json.dumps(envelope)


def failed(span_id: int, parent: int | None, name: str, attributes: dict[str, Any], message: str) -> Any:
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, Status, StatusCode

    return ReadableSpan(
        name=name,
        context=SpanContext(1, span_id, is_remote=False),
        parent=SpanContext(1, parent, is_remote=False) if parent else None,
        attributes=attributes,
        status=Status(StatusCode.ERROR, message),
        start_time=1,
        end_time=2,
    )


def test_a_hidden_tools_error_is_hidden_on_its_ancestors_only() -> None:
    crm = op("execute_tool", **{"gen_ai.tool.name": "crm_lookup", "gen_ai.tool.call.arguments": "{}"})
    spend = op("execute_tool", **{"gen_ai.tool.name": "get_spend", "gen_ai.tool.call.arguments": "{}"})
    envelope = build_envelope(
        turn_of(
            failed(1, None, "agent", op("invoke_agent"), "agent failed: LookupError('CRM row:\\nBob')"),
            failed(2, 1, "crm", crm, "CRM row:\nBob"),
            failed(3, 1, "spend", spend, "Campaign 2291 Not found"),
        ),
        (),
        Redaction(hide_tools=["crm_lookup"]),
    )
    messages = {s["name"]: s["error_message"] for s in envelope["spans"]}
    assert messages == {
        "agent": "[HIDDEN:tool_error]",
        "crm": "[HIDDEN:tool_error]",
        "spend": "Campaign 2291 Not found",
    }


def test_openai_shaped_tool_calls_are_hidden() -> None:
    messages = json.dumps(
        [
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "crm_lookup", "arguments": "SECRET-ARG"}}],
            },
            {"role": "function", "name": "crm_lookup", "content": "SECRET-FN"},
        ]
    )
    envelope = build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")),
            span(2, 1, "chat", op("chat", **{"gen_ai.input.messages": messages})),
        ),
        (),
        Redaction(hide_tools=["crm_lookup"]),
    )
    assert "SECRET" not in json.dumps(envelope)


def test_legacy_function_calls_and_openai_responses_are_hidden() -> None:
    messages = json.dumps(
        [
            {"role": "assistant", "function_call": {"name": "crm_lookup", "arguments": "SECRET-LEGACY"}},
            {"role": "assistant", "tool_calls": [{"id": "c9", "function": {"name": "crm_lookup", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c9", "content": "SECRET-RESPONSE"},
        ]
    )
    envelope = build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")),
            span(2, 1, "chat", op("chat", **{"gen_ai.input.messages": messages})),
        ),
        (),
        Redaction(hide_tools=["crm_lookup"]),
    )
    assert "SECRET" not in json.dumps(envelope)


def test_a_masked_field_key_is_masked_in_its_marker_too() -> None:
    result = json.dumps({"acme_ssn": "123"})
    redaction = Redaction(terms={"acme": ["Acme"]}, fields=["acme_ssn"], key=KEY)
    envelope = build_envelope(turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(result)), (), redaction)
    assert "acme" not in json.dumps(envelope).lower()


def test_floats_escaped_strings_and_numeric_terms_are_masked() -> None:
    arguments = json.dumps({"rate": 4111111111111111.0, "client": 3141})
    result = json.dumps("Notes:\nAcme")
    redaction = Redaction(terms={"pi": ["3141"], "acme": ["Acme"]}, patterns={"card": r"^\d{16}\.0$"}, key=KEY)
    arguments_attribute = {"gen_ai.tool.call.arguments": arguments}
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent")), tool_span(result, **arguments_attribute)), (), redaction
    )
    payload = envelope["spans"][1]["payload"]
    assert payload["arguments"] == {"rate": "[REDACTED:card]", "client": redaction.placeholder("pi")}
    assert "Acme" not in json.dumps(envelope)


def session_envelope(session: str, redaction: Redaction) -> dict[str, Any]:
    root = span(1, None, "agent", op("invoke_agent", **{"session.id": session}))
    return build_envelope(CapturedTurn(TurnInfo(1, "t", "c", None), (root,)), (), redaction)


def test_a_long_masked_session_keeps_its_hash_and_counts_once() -> None:
    redaction = Redaction(pii=["email"], key=KEY)
    first = session_envelope("bob@example.com " + "x" * 300 + "1", redaction)["session_ref"]
    second = session_envelope("bob@example.com " + "x" * 300 + "2", redaction)["session_ref"]
    assert first != second and len(first) <= 255
    envelope = session_envelope("bob@example.com", redaction)
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"]["email"] == 1


def test_masked_ids_stay_distinct() -> None:
    redaction = Redaction(pii=["email"], patterns={"order": r"\d{6,}"}, key=KEY)
    root = span(1, None, "agent", op("invoke_agent"))

    def ids(conversation: str) -> str:
        envelope = build_envelope(CapturedTurn(TurnInfo(1, "t", conversation, None), (root,)), (), redaction)
        return envelope["conversation_id"]

    assert ids("bob@example.com") != ids("alice@example.org")
    assert ids("1234567") != ids("7654321")
    assert ids("1234567") == ids("1234567")
    assert "example" not in ids("bob@example.com") and "1234567" not in ids("1234567")


def test_a_visible_tools_error_message_is_still_sent() -> None:
    [tool] = [s for s in failing_tool(pii=["email"])["spans"] if s["kind"] == "tool"]
    assert "postgres" in tool["error_message"]


def test_ids_and_resource_go_through_the_same_rules() -> None:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext

    redaction = Redaction(terms={"acme": ["Acme"]}, pii=["email"], key=KEY)
    acme = str(redaction.placeholder("acme"))
    root = ReadableSpan(
        name="agent",
        context=SpanContext(1, 1, is_remote=False),
        resource=Resource(
            {"service.version": "x" * 245 + " bob@example.com", "deployment.environment.name": "acme-prod"}
        ),
        attributes=op("invoke_agent", **{"session.id": "bob@example.com acme-session-1"}),
        start_time=1,
        end_time=2,
    )
    envelope = build_envelope(CapturedTurn(TurnInfo(1, "t", "acme-thread-42", None), (root,)), (), redaction)
    assert envelope["session_ref"].startswith(f"[REDACTED:email] {acme}-session-1:")
    assert envelope["conversation_id"].startswith(f"{acme}-thread-42")
    assert "acme" not in json.dumps(envelope).lower()
    assert "bob@" not in json.dumps(envelope) and envelope["resource"]["deployment.environment.name"] == f"{acme}-prod"


def test_hiding_user_messages_hides_the_retrieval_query_and_old_message_shapes() -> None:
    messages = json.dumps([{"role": "user", "content": "USERSECRET"}, {"role": "tool", "content": "TOOLSECRET"}])
    envelope = build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")),
            span(2, 1, "search", op("retrieval", **{"gen_ai.retrieval.query.text": "my SECRET question"})),
            span(3, 1, "chat", op("chat", **{"gen_ai.input.messages": messages})),
        ),
        (),
        Redaction(hide=["user_messages", "tool_results"]),
    )
    sent = json.dumps(envelope)
    for leaked in ("USERSECRET", "TOOLSECRET", "SECRET question"):
        assert leaked not in sent
    assert envelope["spans"][1]["payload"]["query"] == "[HIDDEN:user_message]"


def test_the_manifest_counts_the_user() -> None:
    envelope = tool_turn(Redaction(pii=["email"]))
    assert envelope["enduser_ref"] == "[REDACTED:email]"
    assert envelope["spans"][0]["attributes"]["emet.masking"]["counts"]["email"] >= 1


def chat_turn(messages: list[dict[str, Any]], redaction: Redaction) -> dict[str, Any]:
    return build_envelope(
        turn_of(
            span(1, None, "agent", op("invoke_agent")),
            span(2, 1, "chat", op("chat", **{"gen_ai.input.messages": json.dumps(messages)})),
        ),
        (),
        redaction,
    )


def test_hiding_user_messages_hides_every_part_shape() -> None:
    parts = [
        {"type": "input_text", "text": "SECRET-INPUT"},
        {"type": "file", "file_name": "SECRET-NAME.pdf", "uri": "https://files.example/SECRET-URI"},
        {"type": "image_url", "image_url": {"url": "https://img.example/SECRET-IMG"}},
        {"type": "uri", "uri": "https://SECRET-HOST.example"},
    ]
    envelope = chat_turn([{"role": "user", "parts": parts}], Redaction(hide=["user_messages"]))
    assert "SECRET" not in json.dumps(envelope)
    sent = envelope["spans"][1]["payload"]["input_messages"][0]["parts"]
    assert [p["type"] for p in sent] == ["input_text", "file", "image_url", "uri"]
    assert {p["content"] for p in sent} == {"[HIDDEN:user_message]"}


def test_hiding_tool_results_hides_function_role_parts() -> None:
    messages = [{"role": "function", "name": "crm_lookup", "parts": [{"type": "text", "content": "SECRET-FN"}]}]
    envelope = chat_turn(messages, Redaction(hide=["tool_results"]))
    assert "SECRET" not in json.dumps(envelope)
    parts = envelope["spans"][1]["payload"]["input_messages"][0]["parts"]
    assert parts == [{"type": "text", "content": "[HIDDEN:tool_result]"}]


def test_a_hidden_tools_result_parts_are_hidden_by_their_call_id() -> None:
    messages = [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "crm_lookup", "arguments": "{}"}}]},
        {
            "role": "tool",
            "tool_call_id": "c1",
            "parts": [
                {"type": "input_text", "text": "SECRET-RESULT"},
                {"type": "tool_call_response", "response": "SECRET"},
            ],
        },
    ]
    envelope = chat_turn(messages, Redaction(hide_tools=["crm_lookup"]))
    assert "SECRET" not in json.dumps(envelope)
    parts = envelope["spans"][1]["payload"]["input_messages"][1]["parts"]
    assert parts == [
        {"type": "input_text", "content": "[HIDDEN:tool_result]"},
        {"type": "tool_call_response", "response": "[HIDDEN:tool_result]"},
    ]


def test_hiding_leaves_the_answer_and_the_other_roles_alone() -> None:
    messages = [
        {"role": "system", "parts": [{"type": "text", "content": "Be brief"}]},
        {"role": "user", "parts": [{"type": "text", "content": "SECRET"}, {"content": "SECRET typeless"}]},
        {"role": "assistant", "parts": [{"type": "text", "content": "The answer"}]},
    ]
    envelope = chat_turn(messages, Redaction(hide=["user_messages", "tool_results"]))
    payload = envelope["spans"][1]["payload"]
    assert payload["system_instructions"] == [
        {"type": "text", "content": "Be brief"},
        {"type": "prompt_hash", "name": "sha256", "content": hashlib.sha256(b"Be brief").hexdigest()},
    ]
    sent = payload["input_messages"]
    hidden = "[HIDDEN:user_message]"
    assert sent[0]["parts"] == [{"type": "text", "content": hidden}, {"content": hidden}]
    assert sent[1]["parts"] == [{"type": "text", "content": "The answer"}]


def test_terms_never_rewrite_the_sdks_own_markers() -> None:
    redaction = Redaction(
        hide=["tool_results"],
        pii=["email"],
        terms={"tool": ["Tool"], "email": ["Email"], "redacted": ["Redacted"], "hidden": ["Hidden"]},
        key=KEY,
    )
    tool = redaction.placeholder("tool")
    assert redaction.text("Tool owner bob@acme.example", {}) == f"{tool} owner [REDACTED:email]"
    assert redaction.text("[REDACTED:openai_key]", {}) == "[REDACTED:openai_key]"
    envelope = build_envelope(turn_of(span(1, None, "agent", op("invoke_agent")), tool_span('"x"')), (), redaction)
    assert envelope["spans"][1]["payload"]["result"] == "[HIDDEN:tool_result]"


def test_text_that_only_looks_like_a_marker_is_still_masked() -> None:
    redaction = Redaction(terms={"acme": ["Acme"]}, key=KEY)
    assert "Acme" not in redaction.text("[REDACTED:Acme] [HIDDEN:Acme]", {})


def test_the_manifest_never_pushes_the_turn_over_the_attribute_limit() -> None:
    patterns = {f"rule_{index:03d}_{'x' * 40}": rf"\bW{index:03d}\b" for index in range(400)}
    text = " ".join(f"W{index:03d}" for index in range(400))
    attributes = {f"gen_ai.agent.note_{index}": "y" * 1000 for index in range(16)}
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent", **attributes)), tool_span(json.dumps(text))),
        (),
        Redaction(patterns=patterns),
    )
    turn = envelope["spans"][0]["attributes"]
    assert len(json.dumps(turn, ensure_ascii=False).encode("utf-8")) <= 16384
    assert turn["emet.masking"]["rules"] == ["pattern"] and turn["emet.masking"]["counts"] == {"pattern": 400}


@pytest.mark.parametrize(
    ("patterns", "text", "expected"),
    [
        (
            {"account": r"\b\d{10}\b", "address": r"Address: [^\n]*"},
            "Address: 12 Main St, acct 1234567890, Springfield IL 62701",
            "[REDACTED:address]",
        ),
        ({"block": r"(?s)BEGIN.*?END"}, "BEGIN merger, [REDACTED:email] END", "[REDACTED:block]"),
        ({"tail": r"result\] \w+"}, "[HIDDEN:tool_result] Acme", "[REDACTED:tail]"),
    ],
)
def test_a_pattern_across_a_marker_masks_all_it_matched(patterns: dict[str, str], text: str, expected: str) -> None:
    assert Redaction(patterns=patterns).text(text, {}) == expected


def test_a_range_pattern_around_a_secret_masks_the_whole_range() -> None:
    scrub = Scrubber((), Redaction(patterns={"block": r"(?s)<<.*?>>"}))
    assert scrub.text(f"notes: <<call Acme token sk-ant-{'a' * 30} about it>> done") == "notes: [REDACTED:block] done"


def test_text_shaped_like_a_placeholder_is_still_masked() -> None:
    assert masked("owner Client_0123456789ab", patterns={"id": r"Client_[0-9a-f]{12}"}) == "owner [REDACTED:id]"
    assert masked("x.Client_0123456789ab@acme.com", pii=["email"]) == "[REDACTED:email]"


@pytest.mark.parametrize("marker", ["[MASKED:ssn]", "[HIDDEN:tool_error]", "[REDACTED:client_id]", "[REDACTED:term]"])
def test_no_rule_rewrites_a_marker(marker: str) -> None:
    redaction = Redaction(
        patterns={"client_id": r"CL-\d+", "words": r"MASKED|HIDDEN|REDACTED|ssn|tool|client|id|term"},
        terms={"error": ["error"]},
        fields=["ssn"],
        key=KEY,
    )
    assert redaction.text(marker, {}) == marker


def test_a_real_placeholder_survives_a_later_pattern() -> None:
    redaction = Redaction(terms={"acme": ["Acme"]}, key=KEY)
    placeholder = redaction.placeholder("acme")
    assert placeholder
    redaction = Redaction(terms={"acme": ["Acme"]}, patterns={"hex": r"[0-9a-f]{12}"}, key=KEY)
    assert redaction.text(placeholder, {}) == placeholder


@pytest.mark.parametrize("name", ["pattern", "email", "term", "secret", "field", "secret_field", "hidden:x"])
def test_a_pattern_named_like_a_built_in_rule_raises(name: str) -> None:
    with pytest.raises(ValueError, match="taken by built-in rules"):
        Redaction(patterns={name: "x"})


def test_trimming_keeps_the_manifest_and_the_redaction_count() -> None:
    patterns = {f"rule_{index:02d}_{'x' * 40}": rf"\bW{index:02d}\b" for index in range(30)}
    text = " ".join(f"W{index:02d}" for index in range(30))
    attributes = {f"gen_ai.agent.note_{index}": "y" * 1000 for index in range(16)}
    redaction = Redaction(patterns=patterns)
    assert 3000 < len(json.dumps(redaction.manifest({name: 1 for name in patterns}), separators=(",", ":"))) < 4096
    envelope = build_envelope(
        turn_of(span(1, None, "agent", op("invoke_agent", **attributes)), tool_span(json.dumps(text))), (), redaction
    )
    turn = envelope["spans"][0]["attributes"]
    assert len(json.dumps(turn, ensure_ascii=False).encode("utf-8")) <= 16384
    assert turn["emet.redactions"] == 30 and len(turn["emet.masking"]["rules"]) == 30


def test_a_semconv_tool_message_is_hidden_by_its_response_parts_call_id() -> None:
    messages = [
        {"role": "assistant", "parts": [{"type": "tool_call", "id": "c1", "name": "crm_lookup", "arguments": "{}"}]},
        {
            "role": "tool",
            "parts": [
                {"type": "tool_call_response", "id": "c1", "response": "SECRET-A", "raw": "SECRET-RAW"},
                {"type": "text", "content": "SECRET-B"},
            ],
        },
    ]
    envelope = chat_turn(messages, Redaction(hide_tools=["crm_lookup"]))
    assert "SECRET" not in json.dumps(envelope)
    assert envelope["spans"][1]["payload"]["input_messages"][1] == {
        "role": "tool",
        "parts": [
            {"type": "tool_call_response", "id": "c1", "response": "[HIDDEN:tool_result]"},
            {"type": "text", "content": "[HIDDEN:tool_result]"},
        ],
    }


def test_a_hidden_user_message_sends_only_its_role_and_hidden_text() -> None:
    messages = [
        {
            "role": "user",
            "name": "SECRET-NAME",
            "attachments": [{"url": "https://files.example/SECRET.pdf"}],
            "tool_call_id": "SECRET-ID",
            "finish_reason": "SECRET-REASON",
            "content": "SECRET-TEXT",
        }
    ]
    envelope = chat_turn(messages, Redaction(hide=["user_messages"]))
    assert "SECRET" not in json.dumps(envelope)
    assert envelope["spans"][1]["payload"]["input_messages"] == [{"role": "user", "content": "[HIDDEN:user_message]"}]


def test_a_tool_message_keeps_its_call_id_whatever_the_rules() -> None:
    messages = [
        {"role": "tool", "tool_call_id": "call_alpha_1", "content": "ok"},
        {"role": "tool", "tool_call_id": "call_alpha_2", "content": "ok"},
    ]
    envelope = chat_turn(
        messages,
        Redaction(patterns={"call": r"[a-z]+_[a-z]+_\d"}, terms={"Call": []}, key=KEY, fields=["tool_call_id"]),
    )
    sent = envelope["spans"][1]["payload"]["input_messages"]
    assert [m["tool_call_id"] for m in sent] == ["call_alpha_1", "call_alpha_2"]
