"""Records the Anthropic fixtures from the Anthropic SDK's own tracing, on a fake transport with made-up replies.

Run `uv run python -m tests.record_anthropic_fixtures`, then review the diff of tests/fixtures before committing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
from anthropic import beta_tool
from anthropic.lib.vertex import AnthropicVertex
from anthropic.types import MessageParam, ToolResultBlockParam
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.fixtures import dump_spans, stable, write

# Test vectors shaped like real credentials; none works
FAKE_API_KEY = "sk-ant-" + "a1" * 12
FAKE_ACCESS = "ya29." + "a1" * 12
# Values that change on every run
STABLE = {"gen_ai.response.time_to_first_chunk": 0.25}
TURN = {"tenant_ref": "team_editorial", "conversation_id": "thread-7"}
SYSTEM = "You answer spend questions."
QUESTION: MessageParam = {"role": "user", "content": "What did we spend on paid search last week?"}
ANSWER = [{"type": "text", "text": "We spent $48,210.55 on paid search last week."}]
CUT_OFF = [{"type": "text", "text": "We spent $48,210.55 on paid se"}]
TOOL_USE: list[Any] = [
    {"type": "text", "text": "Let me look that up."},
    {"type": "tool_use", "id": "toolu_01A09q90qw90lq917835lq9", "name": "get_spend", "input": {"channel": "search"}},
]
TOOLS: list[Any] = [
    {
        "name": "get_spend",
        "description": "Returns spend for a channel.",
        "input_schema": {"type": "object", "properties": {"channel": {"type": "string"}}, "required": ["channel"]},
    }
]
USAGE = {
    "input_tokens": 180,
    "output_tokens": 24,
    "cache_creation_input_tokens": 1024,
    "cache_read_input_tokens": 0,
    "cache_creation": {"ephemeral_5m_input_tokens": 768, "ephemeral_1h_input_tokens": 256},
}


def message(
    stop_reason: str | None, content: list[dict[str, Any]], message_id: str = "msg_01XFDUDYJgAACzvnptvVoYEL"
) -> dict[str, Any]:
    # The Messages API reply: https://docs.anthropic.com/en/api/messages
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": USAGE,
    }


def stream(stop_reason: str, content: list[dict[str, Any]]) -> str:
    # The same reply as server-sent events: https://docs.anthropic.com/en/api/messages-streaming
    events = [("message_start", {"type": "message_start", "message": message(None, [])})]
    for index, block in enumerate(content):
        events += [
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": {**block, "text": ""}},
            ),
            (
                "content_block_delta",
                {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block["text"]}},
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]
    events += [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 24},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


def transport(replies: list[dict[str, Any] | str]) -> httpx2.Client:
    def reply(request: httpx2.Request) -> httpx2.Response:
        body = replies.pop(0)
        if isinstance(body, str):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
        return httpx2.Response(200, json=body)

    return httpx2.Client(transport=httpx2.MockTransport(reply))


def vertex(provider: TracerProvider, replies: list[dict[str, Any] | str]) -> AnthropicVertex:
    # Claude on Vertex AI, with message content recorded
    return AnthropicVertex(
        access_token=FAKE_ACCESS,
        project_id="acme-analytics",
        region="us-east5",
        http_client=transport(replies),
        open_telemetry={"tracer_provider": provider, "traces": {"content_mode": "content"}},
        max_retries=0,
    )


def direct(provider: TracerProvider, replies: list[dict[str, Any] | str]) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key=FAKE_API_KEY,
        http_client=transport(replies),
        open_telemetry={"tracer_provider": provider, "traces": {"content_mode": "content"}},
        max_retries=0,
    )


def record(name: str, run: Callable[[TracerProvider], Any]) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    run(provider)
    write(name, "spans", dump_spans(stable(exporter.get_finished_spans(), STABLE), TURN))


def end_turn(provider: TracerProvider) -> None:
    client = vertex(provider, [message("end_turn", ANSWER)])
    client.messages.create(model="claude-sonnet-4-5@20250929", max_tokens=1024, system=SYSTEM, messages=[QUESTION])


def max_tokens(provider: TracerProvider) -> None:
    client = vertex(provider, [message("max_tokens", CUT_OFF)])
    client.messages.create(model="claude-sonnet-4-5@20250929", max_tokens=16, system=SYSTEM, messages=[QUESTION])


def stream_max_tokens(provider: TracerProvider) -> None:
    client = vertex(provider, [stream("max_tokens", CUT_OFF)])
    with client.messages.stream(
        model="claude-sonnet-4-5@20250929", max_tokens=16, system=SYSTEM, messages=[QUESTION]
    ) as reply:
        reply.until_done()


def tool_turn(provider: TracerProvider) -> None:
    # The app runs the tool itself between the two calls, as an orchestrator without Anthropic's tool runner does
    client = direct(provider, [message("tool_use", TOOL_USE), message("end_turn", ANSWER, "msg_01Aq9w938a90dw8q")])
    client.messages.create(model="claude-sonnet-4-5", max_tokens=1024, system=SYSTEM, tools=TOOLS, messages=[QUESTION])
    result: ToolResultBlockParam = {
        "type": "tool_result",
        "tool_use_id": TOOL_USE[1]["id"],
        "content": '{"spend": 48210.55, "currency": "USD"}',
    }
    client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=1024,
        system=SYSTEM,
        tools=TOOLS,
        messages=[QUESTION, {"role": "assistant", "content": TOOL_USE}, {"role": "user", "content": [result]}],
    )


@beta_tool
def get_spend(channel: str) -> str:
    """Returns spend for a channel."""
    return '{"spend": 48210.55, "currency": "USD"}'


def tool_runner(provider: TracerProvider) -> None:
    # Anthropic's tool runner runs the tool itself and records its result on a tool span
    client = direct(provider, [message("tool_use", TOOL_USE), message("end_turn", ANSWER, "msg_01Aq9w938a90dw8q")])
    runner = client.beta.messages.tool_runner(
        model="claude-sonnet-4-5",
        max_tokens=1024,
        system=SYSTEM,
        tools=[get_spend],
        messages=[{"role": "user", "content": str(QUESTION["content"])}],
    )
    runner.until_done()


def main() -> None:
    record("anthropic_vertex_end_turn", end_turn)
    record("anthropic_vertex_max_tokens", max_tokens)
    record("anthropic_vertex_stream_max_tokens", stream_max_tokens)
    record("anthropic_tool_turn", tool_turn)
    record("anthropic_tool_runner", tool_runner)


if __name__ == "__main__":
    main()
