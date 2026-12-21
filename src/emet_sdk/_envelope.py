# Decoded JSON is untyped by nature
# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
"""Builds Emet's v1 envelope from a captured turn's GenAI spans, following the OpenTelemetry GenAI conventions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode

from emet_sdk._hiding import Hiding, count
from emet_sdk._ids import CONVERSATION_ID_MAX, SPAN_ID_MAX, TRACE_ID_MAX, bounded, identifier
from emet_sdk._masking import HIDDEN_TOOL_ERROR, HIDE_PLACEHOLDERS, Redaction
from emet_sdk._processor import CapturedTurn
from emet_sdk._redact import (
    JSON_DEPTH_MAX,
    NESTED_TOO_DEEP,
    SCRUB_DEPTH_MAX,
    Scrubber,
    clean_text,
    load_json,
    media_descriptor,
    nests_deeper,
)
from emet_sdk._version import VERSION

logger = logging.getLogger("emet_sdk")

SEMCONV_VERSION = "emet-genai-1"
SDK_NAME = "emet-sdk"
OPERATION = "gen_ai.operation.name"
# Operations whose span can stand for the whole turn
TURN_OPERATIONS = ("invoke_agent", "invoke_workflow")
TOOL_RESULT = "gen_ai.tool.call.result"
# Where Anthropic's tool runner records a tool's result, as content blocks, and that it cut content to its limit
ANTHROPIC_TOOL_RESULT = "anthropic.tool_result.content"
ANTHROPIC_TRUNCATED = "anthropic.content.truncated"

OPERATION_KINDS = {
    "invoke_workflow": "workflow",
    "create_agent": "agent",
    "invoke_agent": "agent",
    "plan": "plan",
    "chat": "model",
    "generate_content": "model",
    "text_completion": "model",
    "fetch_response": "model",
    "execute_tool": "tool",
    "retrieval": "retrieval",
    "search_memory": "memory",
    "create_memory": "memory",
    "update_memory": "memory",
    "upsert_memory": "memory",
    "delete_memory": "memory",
    "create_memory_store": "memory",
    "delete_memory_store": "memory",
    "embeddings": "embedding",
}

# Attributes copied onto the span's attributes; everything else, such as a framework's own message dumps, is dropped
ATTRIBUTE_PREFIXES = ("gen_ai.agent.", "gen_ai.request.", "gen_ai.output.type", "gen_ai.data_source.", "server.")
ATTRIBUTE_TEXT_MAX = 1024
ATTRIBUTES_MAX_BYTES = 16384
MEDIA_PART_TYPES = ("blob", "binary", "file", "image")
# A model call that ended normally, in each provider's words: Anthropic and Bedrock say end_turn, Gemini STOP
NORMAL_FINISHES = frozenset({"stop", "end_turn", "stop_sequence"})
MAX_TOKENS = 2_147_483_647
# Newest name first; a span carrying several names for one count is read once
CACHE_READ_ATTRIBUTES = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.details.cache_read_tokens",
)
CACHE_WRITE_ATTRIBUTES = (
    "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.details.cache_write_tokens",
)
CACHE_WRITE_1H_ATTRIBUTES = ("anthropic.usage.cache_creation.ephemeral_1h_input_tokens",)
# Keep equal to the providers Emet adds cached tokens back to before pricing
NET_INPUT_PROVIDERS = frozenset({"aws", "cursor"})
NET_INPUT_PROVIDER_WORDS = ("anthropic", "bedrock", "amazon")
# Keys the envelope or a GenAI library writes around the app's values. No masking rule is shown them
MESSAGE_KEYS = ("name", "content", "tool_calls", "function_call")
PART_KEYS = ("content", "name", "arguments", "response", "mime_type", "media_type", "modality", "file_id", "uri")
DEFINITION_KEYS = ("name", "description", "parameters")
ROW_KEYS = ("content", "id", "score")
# Provider content blocks and the objects inside them. An object of any other type is the app's data
BLOCK_TYPES = frozenset(
    {
        *("text", "image", "document", "thinking", "redacted_thinking", "search_result"),
        *("tool_use", "tool_result", "server_tool_use", "web_search_tool_result", "web_search_result"),
        *("web_search_tool_result_error", "image_url", "input_audio", "file", "refusal"),
        *("base64", "url", "content", "ephemeral"),
    }
)
BLOCK_IDS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("tool_use", "server_tool_use"), ("id",)),
    **dict.fromkeys(("tool_result", "web_search_tool_result"), ("tool_use_id",)),
}
TOOL_CALL_TYPES = ("function", "custom")
BLOCK_KEYS = (
    *("text", "thinking", "signature", "source", "content", "name", "input", "media_type", "data", "url"),
    *("title", "context", "is_error", "error_code", "encrypted_content", "page_age", "refusal"),
    *("image_url", "detail", "input_audio", "format", "file", "file_data", "file_id", "filename"),
    *("cache_control", "ttl", "citations"),
)
# Block keys whose value is the app's own JSON
BLOCK_DATA = ("input",)
# What a block of a tool result may carry. Any other type or key makes the row the app's own data
RESULT_BLOCK_KEYS = {
    "text": {"type", "text", "cache_control", "citations"},
    "search_result": {"type", "source", "title", "content", "cache_control", "citations"},
    "image": {"type", "source", "cache_control"},
    "document": {"type", "source", "title", "context", "cache_control", "citations"},
    "tool_reference": {"type", "tool_name", "cache_control"},
    "browser_state": {"type", "tabs", "state_changes", "cache_control"},
    "unknown": {"type"},
}
FILE_BLOCK_TYPES = ("image", "document")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class TurnSkipped(Exception):
    """The turn has nothing Emet can take; reason goes in the delivery result."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_envelope(
    captured: CapturedTurn,
    secrets: tuple[str, ...] = (),
    redaction: Redaction | None = None,
    service_name: str | None = None,
) -> dict[str, Any]:
    """Returns the envelope for one turn, or raises TurnSkipped when it has nothing Emet can take."""
    info = captured.info
    if captured.skipped:
        raise TurnSkipped(captured.skipped)
    if not info.tenant_ref or not info.conversation_id:
        raise TurnSkipped("missing_turn_value")
    if not captured.spans:
        # Sampled out, or no instrumented agent ran inside turn()
        raise TurnSkipped("no_spans")
    if len(info.tenant_ref) > 255:
        raise TurnSkipped("tenant_ref_too_long")
    if captured.dropped_spans:
        # The turn's own root may be among the dropped spans, so the tree cannot be trusted
        raise TurnSkipped("state_cap")
    spans = sorted(captured.spans, key=lambda s: (s.start_time or 0, _span_id(s)))
    candidates = [s for s in spans if isinstance(_attrs(s).get(OPERATION), str)]
    if not candidates:
        raise TurnSkipped("no_genai_spans")
    candidate_ids = {_span_id(s) for s in candidates}
    parents = {_span_id(s): _parent_id(s) for s in spans}

    def candidate_parent(span: ReadableSpan) -> str:
        parent = parents.get(_span_id(span), "")
        while parent and parent not in candidate_ids:
            parent = parents.get(parent, "")
        return parent

    tops = [s for s in candidates if not candidate_parent(s)]
    # A span opened before the agent, such as a retrieval, must not take the turn's place
    root = next((s for s in tops if _attrs(s).get(OPERATION) in TURN_OPERATIONS), tops[0])
    started_at = _time(min(s.start_time or 0 for s in candidates))
    ended_at = _time(max(_end(s) for s in candidates))
    scrub = Scrubber(secrets, redaction)
    hiding = _hiding(candidates, redaction)
    hidden_errors: set[str] = set()
    for hidden in candidates:
        if _error_message(hidden) and _hides_tool_data(hidden, hiding):
            ancestor = _span_id(hidden)
            while ancestor:
                hidden_errors.add(ancestor)
                ancestor = parents.get(ancestor, "")
    out: list[dict[str, Any]] = []
    if _attrs(root).get(OPERATION) in TURN_OPERATIONS:
        root_id = _span_id(root)
    else:
        # A bare model or tool call keeps its payload, under a turn span of its own
        root_id = f"turn.{_span_id(root)}"
        out.append(
            {
                "span_id": root_id,
                "parent_span_id": "",
                "name": "emet.turn",
                "kind": "turn",
                "status": "error" if any(s.status.status_code is StatusCode.ERROR for s in tops) else "ok",
                "started_at": started_at,
                "ended_at": ended_at,
            }
        )
    for span in candidates:
        entry = _span(span, scrub, hiding, _span_id(span) in hidden_errors)
        if entry["span_id"] == root_id:
            entry.update(kind="turn", started_at=started_at, ended_at=ended_at)
            entry.pop("payload", None)
        else:
            entry["parent_span_id"] = candidate_parent(span) or root_id
        out.append(entry)
    _mark_final_output(out, {_span_id(s): _end(s) for s in candidates}, {_span_id(s): _attrs(s) for s in candidates})
    enduser = _enduser(info.user, redaction, scrub)
    conversation_id = _masked_id(info.conversation_id, redaction, scrub, CONVERSATION_ID_MAX)
    if redaction is None:
        resource = Scrubber(secrets)(_resource(root))
        if service_name:
            resource["service.name"] = Scrubber(secrets).text(service_name)
    else:
        # Mask before clipping, so a name across the cut is still masked
        resource = _resource(root, scrub.text)
        if service_name:
            resource["service.name"] = scrub.text(service_name)[:255]
    session = _attrs(root).get("session.id")
    session_ref = ""
    if isinstance(session, str) and session:
        session_ref = Scrubber(secrets).text(bounded(session, 255))
        masked_session = scrub.text(session) if redaction is not None else session
        if redaction is not None and masked_session != session:
            session_ref = f"{bounded(masked_session, 255 - 17)}:{_raw_digest(session, redaction, scrub)}"
    turn_entry = next(entry for entry in out if entry["span_id"] == root_id)
    if scrub.redactions:
        turn_entry.setdefault("attributes", {})["emet.redactions"] = scrub.redactions
    if redaction is not None:
        hidden_tools = len(hiding.tools) if hiding else 0
        turn_entry.setdefault("attributes", {})["emet.masking"] = redaction.manifest(scrub.counts, hidden_tools)
    if "attributes" in turn_entry:
        fit_attributes(turn_entry["attributes"], ("emet.masking", "emet.redactions"))

    trace_id = identifier(f"{root.context.trace_id:032x}-{root_id}" if root.context else root_id, TRACE_ID_MAX)
    envelope: dict[str, Any] = {
        "tenant_ref": info.tenant_ref,
        "conversation_id": conversation_id,
        "trace_id": trace_id,
        "enduser_ref": enduser,
        "ingestion_mode": "sdk",
        "semconv_version": SEMCONV_VERSION,
        "resource": resource,
        "spans": out,
        "end": True,
    }
    if session_ref:
        envelope["session_ref"] = session_ref
    return envelope


def masking_counts(envelope: dict[str, Any]) -> dict[str, int]:
    """What each rule replaced in this turn, read from the attributes Emet receives."""
    spans = [s for s in envelope["spans"] if isinstance(s, dict)]
    turn = next((s for s in spans if s.get("kind") == "turn"), {})
    attributes = turn.get("attributes")
    if not isinstance(attributes, dict):
        return {}
    manifest = attributes.get("emet.masking")
    if isinstance(manifest, dict) and isinstance(manifest.get("counts"), dict):
        return dict(manifest["counts"])
    redactions = attributes.get("emet.redactions")
    return {"secret": redactions} if isinstance(redactions, int) and redactions else {}


def _attrs(span: ReadableSpan) -> Mapping[str, Any]:
    return span.attributes or {}


def _span_id(span: ReadableSpan) -> str:
    return identifier(f"{span.context.span_id:016x}", SPAN_ID_MAX) if span.context else ""


def _parent_id(span: ReadableSpan) -> str:
    return f"{span.parent.span_id:016x}" if span.parent else ""


def _end(span: ReadableSpan) -> int:
    return span.end_time or span.start_time or 0


def _time(nanoseconds: int) -> str:
    moment = _EPOCH + timedelta(microseconds=nanoseconds // 1000)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _tokens(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, MAX_TOKENS)


def _first_tokens(attrs: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        count = _tokens(attrs.get(name))
        if count is not None:
            return count
    return None


def _input_excludes_cache(provider: str) -> bool:
    """Whether Emet prices this provider's input tokens as not counting cached ones."""
    name = provider.strip().lower()
    return name in NET_INPUT_PROVIDERS or any(word in name for word in NET_INPUT_PROVIDER_WORDS)


def _usage(attrs: Mapping[str, Any], provider: str) -> dict[str, int]:
    """Token counts as Emet prices them: input without cached tokens for Anthropic and Bedrock, with them elsewhere."""
    counted = _tokens(attrs.get("gen_ai.usage.input_tokens"))
    read = _first_tokens(attrs, CACHE_READ_ATTRIBUTES)
    write = _first_tokens(attrs, CACHE_WRITE_ATTRIBUTES)
    cached = (read or 0) + (write or 0)
    if counted is not None and cached:
        # An input count below its cached part was reported without it
        fresh, total = (counted, counted + cached) if counted < cached else (counted - cached, counted)
        counted = min(fresh if _input_excludes_cache(provider) else total, MAX_TOKENS)
    one_hour = _first_tokens(attrs, CACHE_WRITE_1H_ATTRIBUTES)
    if one_hour is not None and one_hour > (write or 0):
        one_hour = None
    usage = {
        "input_tokens": counted,
        "output_tokens": _tokens(attrs.get("gen_ai.usage.output_tokens")),
        "cache_read_tokens": read,
        "cache_write_tokens": write,
        "cache_write_1h_tokens": one_hour,
    }
    return {key: count for key, count in usage.items() if count is not None}


def _masked_id(raw: str, redaction: Redaction | None, scrub: Scrubber, limit: int) -> str:
    """An id after masking. When a rule changed it, a keyed digest of the raw id keeps distinct ids distinct.

    The digest is keyed with the masking key, or else the application key, so it cannot be reversed by guessing.
    """
    if redaction is None:
        return identifier(raw, limit)
    masked = scrub.text(raw)
    if masked == raw:
        return identifier(raw, limit)
    return identifier(f"{masked[: limit - 17]}:{_raw_digest(raw, redaction, scrub)}", limit)


def _raw_digest(raw: str, redaction: Redaction, scrub: Scrubber) -> str:
    key = redaction.key or (scrub.secrets[0].encode("utf-8") if scrub.secrets else b"")
    return hmac.new(key, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _enduser(user: str | None, redaction: Redaction | None, scrub: Scrubber) -> str:
    if not user or (redaction is not None and redaction.hides("user")):
        return ""
    if redaction is not None:
        user = scrub.text(user)
    return user if len(user) <= 255 else ""


def _hiding(spans: Sequence[ReadableSpan], redaction: Redaction | None) -> Hiding | None:
    if redaction is None:
        return None
    hiding = Hiding(redaction)
    if redaction.hide_tools:
        for span in spans:
            attrs = _attrs(span)
            hiding.see_tool(attrs.get("gen_ai.tool.name"), attrs.get("gen_ai.tool.call.id"))
            for attribute in ("gen_ai.input.messages", "gen_ai.output.messages"):
                hiding.see_messages(_messages(_decode(attrs.get(attribute))) or [])
    return hiding


def _span(
    span: ReadableSpan,
    scrub: Scrubber,
    hiding: Hiding | None = None,
    hide_error: bool = False,
) -> dict[str, Any]:
    attrs = _attrs(span)
    operation = str(attrs[OPERATION])
    kind = OPERATION_KINDS.get(operation, "unknown")
    entry: dict[str, Any] = {
        "span_id": _span_id(span),
        "parent_span_id": "",
        "name": scrub.text(span.name)[:255],
        "kind": kind,
        "operation": scrub.fixed(operation)[:32],
        "status": "error" if span.status.status_code is StatusCode.ERROR else "ok",
        "started_at": _time(span.start_time or 0),
        "ended_at": _time(_end(span)),
    }
    columns = {
        "model_name": _text(attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model"), 255),
        "tool_name": _text(attrs.get("gen_ai.tool.name"), 255),
    }
    entry.update({key: scrub.text(value) for key, value in columns.items() if value})
    # Emet pairs evidence on the call id and counts model calls by response id, so no rule may merge two of them
    fixed = {
        "provider": _text(attrs.get("gen_ai.provider.name") or attrs.get("gen_ai.system"), 100),
        "tool_call_id": _text(attrs.get("gen_ai.tool.call.id"), 255),
        "response_id": _text(attrs.get("gen_ai.response.id"), 255),
    }
    entry.update({key: scrub.fixed(value) for key, value in fixed.items() if value})
    if kind == "model":
        entry.update(_usage(attrs, entry.get("provider", "")))
        reason = _finish_reason(attrs)
        if reason is not None:
            entry["finish_reason"] = scrub.fixed(reason)[:32]
    entry.update(_error(span, scrub, hide_error))
    if kind == "tool" and attrs.get(ANTHROPIC_TRUNCATED) is True:
        entry["is_truncated"] = True
    attributes = _attributes(attrs, scrub)
    if attributes:
        entry["attributes"] = attributes
    payload = _payload(kind, attrs, scrub, hiding)
    if payload:
        entry["payload"] = payload
    return entry


def _hides_tool_data(span: ReadableSpan, hiding: Hiding | None) -> bool:
    attrs = _attrs(span)
    if hiding is None or OPERATION_KINDS.get(str(attrs.get(OPERATION))) != "tool":
        return False
    return hiding.tool_data(attrs.get("gen_ai.tool.name"), attrs.get("gen_ai.tool.call.id"))


def _exception(span: ReadableSpan) -> Mapping[str, Any]:
    event = next((e for e in span.events if e.name == "exception"), None)
    return (event.attributes or {}) if event else {}


def _error_message(span: ReadableSpan) -> str:
    if span.status.status_code is not StatusCode.ERROR:
        return ""
    message = _text(_exception(span).get("exception.message") or span.status.description, 10000)
    # The stack trace is never sent: it names files and local variables
    return message.split("Traceback (most recent call last)")[0].rstrip()


def _error(span: ReadableSpan, scrub: Scrubber, hide_message: bool = False) -> dict[str, str]:
    if span.status.status_code is not StatusCode.ERROR:
        return {}
    error_type = _text(_exception(span).get("exception.type") or _attrs(span).get("error.type"), 64)
    message = _error_message(span)
    result = {}
    if error_type:
        result["error_type"] = scrub.text(error_type)
    if message and hide_message:
        result["error_message"] = HIDDEN_TOOL_ERROR
        count(scrub.counts, "tool_error")
    elif message:
        result["error_message"] = scrub.text(message)
    return result


def _attributes(attrs: Mapping[str, Any], scrub: Scrubber) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for key in sorted(attrs):
        if not key.startswith(ATTRIBUTE_PREFIXES):
            continue
        value = attrs[key]
        if isinstance(value, str | bool | int | float):
            kept[key] = value
        elif isinstance(value, Sequence):
            kept[key] = list(value)
    # Redact before clipping, so a clipped secret still matches its pattern
    kept = scrub(kept, keep_keys=True)
    kept = {
        key: value[:ATTRIBUTE_TEXT_MAX]
        if isinstance(value, str)
        else [v[:ATTRIBUTE_TEXT_MAX] if isinstance(v, str) else v for v in value]
        if isinstance(value, list)
        else value
        for key, value in kept.items()
    }
    return fit_attributes(kept)


def fit_attributes(kept: dict[str, Any], keep: tuple[str, ...] = ()) -> dict[str, Any]:
    """Drops the largest attributes, never one named in keep, until they fit the limit Emet enforces."""
    while len(json.dumps(kept, ensure_ascii=False).encode("utf-8")) > ATTRIBUTES_MAX_BYTES:
        droppable = [key for key in kept if key not in keep]
        if not droppable:
            break
        kept.pop(max(droppable, key=lambda k: len(json.dumps(kept[k], ensure_ascii=False))))
    return kept


def _plain(value: Any, depth: int = 0) -> Any:
    """Turns nested tuples and mappings, as a structured attribute arrives, into lists and dicts."""
    # Past the depth the Scrubber cuts at, the value stays as it arrived
    if depth >= SCRUB_DEPTH_MAX:
        return value
    if isinstance(value, Mapping):
        return {k: _plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_plain(v, depth + 1) for v in value]
    return value


def _decode(value: Any) -> Any:
    """Returns an attribute as the value it holds: JSON strings decoded, structured values as lists and dicts."""
    if isinstance(value, str):
        try:
            return load_json(value)
        except ValueError:
            return value
    return _plain(value)


def _object_or_string(value: Any) -> Any:
    """An object stays an object; anything else travels as its JSON string, as Emet requires."""
    if isinstance(value, str):
        decoded = _decode(value)
        return decoded if isinstance(decoded, dict) else value
    if isinstance(value, dict) or value is None:
        return value
    return _json_text(value)


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except RecursionError:
        return NESTED_TOO_DEEP


def _payload(
    kind: str,
    attrs: Mapping[str, Any],
    scrub: Scrubber,
    hiding: Hiding | None = None,
) -> dict[str, Any]:
    redaction = hiding.redaction if hiding else None
    payload: dict[str, Any] = {}
    if kind == "tool":
        whole_tool = hiding is not None and hiding.tool(attrs.get("gen_ai.tool.name"), attrs.get("gen_ai.tool.call.id"))
        blocks = None if TOOL_RESULT in attrs else _result_blocks(attrs.get(ANTHROPIC_TOOL_RESULT))
        for key, attribute, category in (
            ("arguments", "gen_ai.tool.call.arguments", "tool_arguments"),
            ("result", TOOL_RESULT, "tool_results"),
        ):
            unwrap = key == "result" and blocks is not None
            if attribute in attrs or unwrap:
                if whole_tool or (redaction is not None and redaction.hides(category)):
                    payload[key] = HIDE_PLACEHOLDERS[category]
                    count(scrub.counts, category)
                else:
                    payload[key] = _object_or_string(_blocks_result(blocks, scrub) if unwrap else attrs[attribute])
    elif kind == "model":
        system_texts: list[str] = []
        for key, attribute in (
            ("input_messages", "gen_ai.input.messages"),
            ("output_messages", "gen_ai.output.messages"),
        ):
            messages = _messages(_decode(attrs.get(attribute)), scrub)
            if messages is None:
                continue
            if hiding is not None:
                hiding.messages(messages, scrub.counts)
            if key == "input_messages":
                system_texts += [t for m in messages if m.get("role") == "system" for t in _part_texts(m.get("parts"))]
                messages = [m for m in messages if m.get("role") != "system"]
            payload[key] = messages
        system_texts += _part_texts(_decode(attrs.get("gen_ai.system_instructions")))
        text = "" if attrs.get("anthropic.content.truncated") is True else clean_text("\n\n".join(system_texts))
        if text:
            digest = {
                "type": "prompt_hash",
                "name": "sha256",
                "content": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }
            if redaction is not None and redaction.hides("system_prompt"):
                count(scrub.counts, "system_prompt")
                payload["system_instructions"] = [digest]
            else:
                payload["system_instructions"] = [{"type": "text", "content": text}, digest]
        definitions = _decode(attrs.get("gen_ai.tool.definitions"))
        if isinstance(definitions, list):
            payload["tool_definitions"] = [d for d in definitions if isinstance(d, dict)]
    elif kind in ("retrieval", "memory"):
        prefix = "gen_ai.retrieval." if kind == "retrieval" else "gen_ai.memory."
        query = attrs.get(f"{prefix}query.text")
        if isinstance(query, str):
            if redaction is not None and redaction.hides("user_messages"):
                query = HIDE_PLACEHOLDERS["user_messages"]
                count(scrub.counts, "user_messages")
            payload["query"] = query
        items = _decode(attrs.get(f"{prefix}documents" if kind == "retrieval" else f"{prefix}records"))
        if isinstance(items, str) and items.lstrip().startswith("[") and nests_deeper(items, JSON_DEPTH_MAX):
            # Not decoded: the Scrubber describes it
            items = [items] if kind == "retrieval" else [{"content": items}]
        if isinstance(items, list):
            if redaction is not None and redaction.hides("retrieval_documents"):
                placeholder = HIDE_PLACEHOLDERS["retrieval_documents"]
                items = [placeholder] if kind == "retrieval" else [{"content": placeholder}]
                count(scrub.counts, "retrieval_documents")
            payload["documents" if kind == "retrieval" else "records"] = items
    return _masked_payload(payload, scrub)


def _masked_payload(payload: dict[str, Any], scrub: Scrubber) -> dict[str, Any]:
    """Masks the app's values in a payload. The keys Emet reads and their fixed values are never shown to a rule."""
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if key in ("input_messages", "output_messages"):
            out[key] = [_masked_message(message, scrub) for message in value]
        elif key == "system_instructions":
            # The prompt text is the app's; the digest is the SDK's own
            out[key] = [part if part.get("type") == "prompt_hash" else _masked_part(part, scrub) for part in value]
        elif key == "tool_definitions":
            out[key] = [_masked(definition, scrub, DEFINITION_KEYS, fixed=("type",)) for definition in value]
        elif key in ("documents", "records"):
            out[key] = [_masked(row, scrub, ROW_KEYS) if isinstance(row, dict) else scrub(row) for row in value]
        else:
            out.update(scrub({key: value}, keep_keys=True))
    return out


def _masked(
    item: dict[str, Any],
    scrub: Scrubber,
    keys: Sequence[str],
    fixed: Sequence[str] = (),
    shaped: Mapping[str, Callable[[Any, Scrubber], Any]] | None = None,
) -> dict[str, Any]:
    """Masks one object of the envelope. A key named in keys, fixed or shaped is the envelope's own and stays as
    written, and a fixed value stays too. Any other key is the app's data, masked with its value.

    The fields rule still replaces the value under a key in keys."""
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key in fixed and isinstance(value, str):
            out[key] = scrub.fixed(value)
        elif key in keys and (marker := scrub.field(key)) is not None:
            out[key] = marker
        elif shaped and key in shaped:
            out[key] = shaped[key](value, scrub)
        elif key in keys or key in fixed:
            out[key] = scrub(value)
        else:
            out.update(scrub({key: value}))
    return out


def _masked_message(message: dict[str, Any], scrub: Scrubber) -> dict[str, Any]:
    return _masked(
        message,
        scrub,
        MESSAGE_KEYS,
        fixed=("role", "finish_reason", "tool_call_id"),
        shaped={
            "parts": _masked_parts,
            "content": _masked_content,
            "tool_calls": _masked_tool_calls,
            "function_call": _masked_function,
        },
    )


def _masked_tool_calls(calls: Any, scrub: Scrubber) -> Any:
    """Tool calls in OpenAI's older message shape keep their keys and the ids their results pair on."""
    return [_masked_tool_call(call, scrub) for call in calls] if isinstance(calls, list) else scrub(calls)


def _masked_tool_call(call: Any, scrub: Scrubber) -> Any:
    if not isinstance(call, dict):
        return scrub(call)
    fixed = ("id", "type") if call.get("type") in TOOL_CALL_TYPES else ("id",)
    return _masked(call, scrub, TOOL_CALL_TYPES, fixed=fixed, shaped=dict.fromkeys(TOOL_CALL_TYPES, _masked_function))


def _masked_function(function: Any, scrub: Scrubber) -> Any:
    return _masked(function, scrub, ("name", "arguments", "input")) if isinstance(function, dict) else scrub(function)


def _masked_parts(parts: Any, scrub: Scrubber) -> Any:
    return [_masked_part(part, scrub) for part in parts] if isinstance(parts, list) else scrub(parts)


def _masked_part(part: Any, scrub: Scrubber) -> Any:
    if not isinstance(part, dict):
        return scrub(part)
    return _masked(part, scrub, PART_KEYS, fixed=("type", "id"), shaped={"response": _masked_response})


def _masked_content(value: Any, scrub: Scrubber) -> Any:
    """A message's content as a provider's list of typed blocks keeps the blocks' own keys, types and paired ids."""
    return [_masked_block(block, scrub) for block in value] if isinstance(value, list) else scrub(value)


def _masked_block(block: Any, scrub: Scrubber, inner: bool = False) -> Any:
    """Masks a provider's block. An object inside one may carry no type; any other object is the app's data."""
    if not isinstance(block, dict | list):
        return scrub(block)
    if scrub.outer >= SCRUB_DEPTH_MAX:
        return NESTED_TOO_DEEP
    kind = block.get("type") if isinstance(block, dict) else None
    known = isinstance(kind, str) and kind in BLOCK_TYPES
    if not (inner and isinstance(block, list)) and not known and not (inner and "type" not in block):
        return scrub(block)
    # The levels walked here count against the same allowance as the ones Scrubber walks
    scrub.outer += 1
    try:
        if isinstance(block, list):
            return [_masked_block(item, scrub, inner=True) for item in block]
        ids = BLOCK_IDS.get(kind, ()) if isinstance(kind, str) else ()
        return _masked(block, scrub, BLOCK_KEYS, fixed=("type", *ids), shaped=_BLOCK_SHAPES)
    finally:
        scrub.outer -= 1


def _masked_inner(value: Any, scrub: Scrubber) -> Any:
    return _masked_block(value, scrub, inner=True)


_BLOCK_SHAPES = {key: _masked_inner for key in BLOCK_KEYS if key not in BLOCK_DATA}


def _masked_response(value: Any, scrub: Scrubber) -> Any:
    """A tool result as Anthropic's list of text blocks keeps the blocks' own type and text keys."""
    blocks = _decode(value) if isinstance(value, str) and scrub.redaction is not None else None
    if not isinstance(blocks, list) or not all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in blocks
    ):
        return scrub(value)
    masked = [_masked_block(block, scrub) for block in blocks]
    return value if masked == blocks else json.dumps(masked, ensure_ascii=False)


def _part_texts(parts: Any) -> list[str]:
    if isinstance(parts, str):
        return [parts]
    if not isinstance(parts, list):
        return []
    return [
        p["content"]
        for p in parts
        if isinstance(p, dict) and p.get("type") in ("text", None) and isinstance(p.get("content"), str)
    ]


def _messages(raw: Any, scrub: Scrubber | None = None) -> list[dict[str, Any]] | None:
    """Returns the messages in the shape Emet validates, or None when the attribute holds no list."""
    if not isinstance(raw, list):
        return None
    messages: list[dict[str, Any]] = []
    for message in raw:
        if not isinstance(message, dict):
            continue
        out: dict[str, Any] = {k: v for k, v in message.items() if k not in ("role", "parts", "finish_reason")}
        if isinstance(message.get("role"), str):
            out["role"] = message["role"]
        if isinstance(message.get("finish_reason"), str):
            out["finish_reason"] = message["finish_reason"]
        parts = message.get("parts")
        if isinstance(parts, list):
            out["parts"] = [_part(p, scrub) for p in parts if isinstance(p, dict)]
        messages.append(out)
    return messages


def _part(raw: dict[str, Any], scrub: Scrubber | None = None) -> dict[str, Any]:
    part = dict(raw)
    kind = part.get("type")
    # Pydantic AI names the outcome result; the convention, and Emet, read response
    returned = kind == "tool_call_response" and "response" not in part and "result" in part
    if returned:
        part["response"] = part.pop("result")
    if kind == "tool_call_response" and "response" in part:
        # Under result the value is what the tool returned, never a provider's blocks
        text = None if returned else _blocks_text(part["response"])
        if text is None:
            part["response"] = _files_described(part["response"])
        else:
            # A second pass, so a list that is not unwrapped counts no field
            part["response"] = _blocks_text(part["response"], scrub) if scrub is not None else text
    for key in ("arguments", "response"):
        if key in part:
            part[key] = _object_or_string(part[key])
    if kind in MEDIA_PART_TYPES and isinstance(part.get("content"), (str, bytes, bytearray)):
        media = part.get("mime_type") or part.get("media_type") or kind
        part["content"] = media_descriptor(str(media), part["content"])
    for key in ("type", "content", "name", "role"):
        if key in part and part[key] is not None and not isinstance(part[key], str):
            part[key] = _json_text(part[key])
    if "id" in part and part["id"] is not None:
        part["id"] = str(part["id"])
    return part


def _result_blocks(value: Any) -> list[Any] | None:
    """The content blocks a tool runner recorded as a tool's result, or None when it recorded none."""
    blocks = _decode(value)
    return blocks if isinstance(blocks, list) and blocks else None


def _blocks_result(blocks: Any, scrub: Scrubber) -> Any:
    """A tool's own result out of its content blocks. Blocks that do not unwrap stay a list."""
    if _blocks_text(blocks) is None:
        return _files_described(blocks)
    # A second pass, so a list that is not unwrapped counts no field
    return _blocks_text(blocks, scrub)


def _blocks_text(value: Any, scrub: Scrubber | None = None) -> str | None:
    """A tool result recorded as a list of content blocks, as plain text. None when it is any other value.

    With a scrubber, the fields rule replaces the value under a block key it names."""
    if isinstance(value, str) or not isinstance(value, Sequence) or not value:
        return None
    texts = [_block_text(block, scrub) for block in value]
    return None if None in texts else "\n\n".join(t for t in texts if t is not None)


def _block_text(block: Any, scrub: Scrubber | None = None) -> str | None:
    """One content block as text, with a descriptor in place of a file. None when it is not a content block."""
    if not isinstance(block, Mapping):
        return None
    kind = block.get("type")
    if not isinstance(kind, str) or kind not in RESULT_BLOCK_KEYS or not block.keys() <= RESULT_BLOCK_KEYS[kind]:
        return None
    if kind == "text":
        return _field_or(scrub, "text", block["text"]) if isinstance(block.get("text"), str) else None
    if kind == "search_result":
        # Read once per level; with a scrubber the caller has already read these blocks without one
        body = _field_or(scrub, "content", None) or _blocks_text(block.get("content"), scrub)
        if body is None:
            return None
        head = [_field_or(scrub, key, block[key]) for key in ("title", "source") if isinstance(block.get(key), str)]
        return "\n".join([*(h for h in head if h), body])
    return _file_descriptor(block) or f"[{kind} not sent]"


def _file_descriptor(block: Mapping[str, Any]) -> str | None:
    """The descriptor of the file an image or document block carries inline. None when it carries none."""
    source = block.get("source")
    if block.get("type") not in FILE_BLOCK_TYPES or not isinstance(source, Mapping):
        return None
    data = source.get("data")
    if isinstance(data, bytes | bytearray):
        data = base64.b64encode(data).decode("ascii")
    return media_descriptor(str(source.get("media_type") or block["type"]), data) if isinstance(data, str) else None


def _files_described(value: Any, depth: int = 0) -> Any:
    """A tool result kept as the app's data, with a descriptor in place of each file a provider block carries inline."""
    if isinstance(value, Mapping):
        if depth >= SCRUB_DEPTH_MAX:
            return NESTED_TOO_DEEP
        row = {key: _files_described(item, depth + 1) for key, item in value.items()}
        descriptor = _file_descriptor(row)
        return row if descriptor is None else {**row, "source": {**row["source"], "data": descriptor}}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        # Past the depth the Scrubber cuts at, nothing is read, so no file is sent from there
        return NESTED_TOO_DEEP if depth >= SCRUB_DEPTH_MAX else [_files_described(item, depth + 1) for item in value]
    return value


def _field_or(scrub: Scrubber | None, key: str, value: Any) -> Any:
    """The fields rule's marker for a key it names, or the value."""
    marker = scrub.field(key) if scrub is not None else None
    return value if marker is None else marker


def _finish_reason(attrs: Mapping[str, Any]) -> str | None:
    """Why a model call ended, as its library wrote it: in the convention's attribute, Anthropic's, or the message."""
    return next((r for r in _finish_reasons(attrs) if isinstance(r, str) and r.strip()), None)


def _finish_reasons(attrs: Mapping[str, Any]) -> Iterator[Any]:
    reasons = attrs.get("gen_ai.response.finish_reasons")
    if isinstance(reasons, Sequence) and not isinstance(reasons, str):
        yield from reasons
    else:
        yield reasons
    yield attrs.get("anthropic.message.stop_reason")
    messages = _decode(attrs.get("gen_ai.output.messages"))
    if isinstance(messages, list):
        yield from (m.get("finish_reason") for m in messages if isinstance(m, dict))


def _ended_normally(attrs: Mapping[str, Any]) -> bool:
    """Whether every reason the call recorded is a normal end, so one cut-off output keeps it from being final."""
    # No recorded reason counts as normal, or a library that records none would never have a final answer
    reasons = [r for r in _finish_reasons(attrs) if isinstance(r, str) and r.strip()]
    return all(r.strip().lower() in NORMAL_FINISHES for r in reasons)


def _mark_final_output(spans: list[dict[str, Any]], ends: dict[str, int], attrs: dict[str, Mapping[str, Any]]) -> None:
    """Marks the turn's last model call as the final output when it ended normally and answered in text."""
    models = [s for s in spans if s["kind"] == "model"]
    if not models:
        return
    last = max(models, key=lambda s: ends.get(s["span_id"], 0))
    # The reason as recorded, since masking may rewrite the one the envelope carries
    if last["status"] != "ok" or not _ended_normally(attrs.get(last["span_id"], {})):
        return
    parts = [p for m in last.get("payload", {}).get("output_messages", []) for p in m.get("parts", [])]
    if any(p.get("type") == "tool_call" for p in parts):
        return
    if any(p.get("type") in ("text", None) and p.get("content") for p in parts):
        last["is_final_output"] = True


def _resource(span: ReadableSpan, mask: Callable[[str], str] | None = None) -> dict[str, Any]:
    attrs = span.resource.attributes
    resource: dict[str, Any] = {
        key: (mask(str(attrs[key])) if mask else str(attrs[key]))[:255]
        for key in ("service.name", "service.version", "deployment.environment.name")
        if isinstance(attrs.get(key), str) and attrs[key]
    }
    resource["telemetry.sdk.name"] = SDK_NAME
    resource["telemetry.sdk.version"] = VERSION
    return resource
