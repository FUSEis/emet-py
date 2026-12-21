"""A FastAPI agent on Claude via Vertex AI. One OpenTelemetry pipeline feeds an OTLP backend and Emet."""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import UUID

import fake_vertex
from anthropic.lib.vertex import AsyncAnthropicVertex
from data import CHANNEL_SPEND
from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased
from pydantic import BaseModel

import emet_sdk

MODEL = "claude-sonnet-4-5@20250929"
SYSTEM = "You answer questions about marketing spend. Use the tools; never guess a number."
TOOLS: list[Any] = [
    {
        "name": "get_spend",
        "description": "Returns last month's spend for a channel: paid_search, social or display.",
        "input_schema": {"type": "object", "properties": {"channel": {"type": "string"}}, "required": ["channel"]},
    }
]

# 1. Your own tracing first. Keep every trace sampled: a ratio sampler would drop turns whole.
provider = TracerProvider(resource=Resource.create({"service.name": "spend-assistant"}), sampler=ParentBased(ALWAYS_ON))
if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
    # The second pipeline: your other tracing tool, which keeps receiving every span
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)

# 2. Emet joins the same provider. Without EMET_APPLICATION_KEY it logs "Emet is off" and the app runs as is.
emet_sdk.configure(service_name="spend-assistant")

# 3. Claude on Vertex, recording message content, on the global provider. Offline this talks to fake_vertex; for the
# real service drop http_client and access_token, and pass your own project_id and region.
claude = AsyncAnthropicVertex(
    access_token="offline",  # noqa: S106
    project_id="acme-analytics",
    region="us-east5",
    http_client=fake_vertex.http_client(),
    open_telemetry={"traces": {"content_mode": "content"}},
)

app = FastAPI(title="Spend assistant")
FastAPIInstrumentor.instrument_app(app)


class ChatIn(BaseModel):
    message: str
    # An opaque id your server minted, so free text never reaches telemetry
    thread_id: UUID


@app.post("/chat")
async def chat(body: ChatIn) -> dict[str, str]:
    # Take these from your server's own auth and storage, never from the request body
    team, user = "marketing", "maya@marlowhome.example"
    thread_id = str(body.thread_id)
    thread = claude.with_options(open_telemetry={**claude.open_telemetry, "conversation_id": thread_id})
    messages: list[Any] = [{"role": "user", "content": body.message}]
    with emet_sdk.turn(tenant_ref=team, conversation_id=thread_id, user=user):
        while True:
            reply = await thread.messages.create(
                model=MODEL, max_tokens=1024, system=SYSTEM, tools=TOOLS, messages=messages
            )
            if reply.stop_reason != "tool_use":
                return {"answer": "".join(block.text for block in reply.content if block.type == "text")}
            results: list[Any] = []
            for block in reply.content:
                if block.type == "tool_use":
                    with emet_sdk.tool_call(block.name, block.input, call_id=block.id) as call:
                        spend = {"currency": "USD", "spend": CHANNEL_SPEND.get(block.input["channel"], 0.0)}
                        call.result(spend)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(spend)})
            messages += [{"role": "assistant", "content": reply.content}, {"role": "user", "content": results}]
