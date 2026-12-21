"""One OpenTelemetry pipeline: a FastAPI app calling Claude on Vertex AI that exports elsewhere, with Emet added.

Offline: Claude's replies come from a fake transport, and the app's OTLP exporter posts to a server in this process.
"""

from __future__ import annotations

import importlib
import json
import logging
import sys
import threading
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("fastapi")
pytest.importorskip("opentelemetry.instrumentation.fastapi")
pytest.importorskip("opentelemetry.exporter.otlp.proto.http")

import httpx2
from anthropic.lib.vertex import AnthropicVertex, AsyncAnthropicVertex
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.util._once import Once

import emet_sdk
from emet_sdk import _configure, _transport, _turn
from emet_sdk._transport import Reply
from tests.record_anthropic_fixtures import ANSWER, FAKE_ACCESS, SYSTEM, TOOL_USE, TOOLS, message

MODEL = "claude-sonnet-4-5@20250929"
ROWS = [{"channel": "search", "spend": 48210.55, "currency": "USD"}]
ANSWER_TEXT = ANSWER[0]["text"]
# Differ on every run: clocks, and the port of the test's own HTTP client
VOLATILE = ("gen_ai.response.time_to_first_chunk", "net.peer.port", "client.port")


def reset_globals() -> None:
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    trace._TRACER_PROVIDER = None
    _configure._processor = None
    _configure._tracer_provider = None
    _configure._worker = None
    _configure._reports = None
    _configure._dry_run = False
    _turn._listeners.clear()


@pytest.fixture(autouse=True)
def fresh_globals(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("EMET_APPLICATION_KEY", "emet_test_key_not_real")
    monkeypatch.delenv("EMET_ENDPOINT", raising=False)
    reset_globals()
    yield
    reset_globals()


@pytest.fixture
def emet(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stands in for Emet, accepting every batch."""
    batches: list[dict[str, Any]] = []

    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        batch = json.loads(body)
        batches.append(batch)
        answer = {"trace": "t-uuid", "conversation": "c-uuid", "accepted": len(batch["spans"]), "gaps": {}}
        return Reply(202, {}, json.dumps(answer).encode())

    monkeypatch.setattr(_transport, "urllib_post", post)
    return batches


@dataclass
class Collector:
    endpoint: str = ""
    names: list[str] = field(default_factory=lambda: [])


@pytest.fixture
def collector() -> Iterator[Collector]:
    """A local OTLP/HTTP endpoint, standing in for the app's other tracing tool."""
    received = Collector()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = ExportTraceServiceRequest()
            request.ParseFromString(self.rfile.read(int(self.headers["content-length"])))
            for resource_spans in request.resource_spans:
                for scope_spans in resource_spans.scope_spans:
                    received.names += [span.name for span in scope_spans.spans]
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    received.endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def stream(content: list[dict[str, Any]]) -> str:
    # Server-sent events of one reply: https://docs.anthropic.com/en/api/messages-streaming
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"message": message(None, [])})]
    for index, block in enumerate(content):
        events += [
            ("content_block_start", {"index": index, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"index": index, "delta": {"type": "text_delta", "text": block["text"]}}),
            ("content_block_stop", {"index": index}),
        ]
    events += [
        (
            "message_delta",
            {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 24}},
        ),
        ("message_stop", {}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events)


def reply(body: dict[str, Any] | str) -> httpx2.Response:
    if isinstance(body, str):
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
    return httpx2.Response(200, json=body)


def make_app(with_emet: bool = True, private: TracerProvider | None = None) -> FastAPI:
    """An orchestrator that calls Claude on Vertex AI and runs its own tools between the calls."""
    tool_replies = [message("tool_use", TOOL_USE), message("end_turn", ANSWER, "msg_01Aq9w938a90dw8q")]

    async def tool_reply(request: httpx2.Request) -> httpx2.Response:
        return reply(tool_replies.pop(0))

    # Without tracer_provider both clients use the app's global one
    open_telemetry: Any = {"traces": {"content_mode": "content"}}
    if private is not None:
        open_telemetry["tracer_provider"] = private
    claude = AsyncAnthropicVertex(
        access_token=FAKE_ACCESS,
        project_id="acme-analytics",
        region="us-east5",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(tool_reply)),
        open_telemetry=open_telemetry,
        max_retries=0,
    )
    streaming = AnthropicVertex(
        access_token=FAKE_ACCESS,
        project_id="acme-analytics",
        region="us-east5",
        http_client=httpx2.Client(transport=httpx2.MockTransport(lambda request: reply(stream(ANSWER)))),
        open_telemetry=open_telemetry,
        max_retries=0,
    )
    app = FastAPI()

    def turn(thread: str, **kwargs: str) -> AbstractContextManager[Any]:
        return emet_sdk.turn("team_editorial", thread, **kwargs) if with_emet else nullcontext()

    def tool(block: Any) -> AbstractContextManager[Any]:
        return emet_sdk.tool_call(block.name, block.input, call_id=block.id) if with_emet else nullcontext()

    @app.post("/chat/{thread}")
    async def chat(thread: str, body: dict[str, str]) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        messages: list[Any] = [{"role": "user", "content": body["question"]}]
        with turn(thread, user="ada@acme.example"):
            while True:
                answer = await claude.messages.create(
                    model=MODEL, max_tokens=1024, system=SYSTEM, tools=TOOLS, messages=messages
                )
                if answer.stop_reason != "tool_use":
                    break
                results: list[Any] = []
                for block in answer.content:
                    if block.type == "tool_use":
                        with tool(block) as call:
                            if call:
                                call.result(ROWS)
                        results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(ROWS)})
                messages += [{"role": "assistant", "content": answer.content}, {"role": "user", "content": results}]
        return {"answer": "".join(block.text for block in answer.content if block.type == "text")}

    # Not async: FastAPI runs it on a worker thread
    @app.post("/stream/{thread}")
    def streamed(thread: str, body: dict[str, str]) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        with (
            turn(thread),
            streaming.messages.stream(
                model=MODEL, max_tokens=1024, system=SYSTEM, messages=[{"role": "user", "content": body["question"]}]
            ) as events,
        ):
            return {"answer": "".join(events.text_stream)}

    return app


@dataclass
class Run:
    client: TestClient
    exporter: InMemorySpanExporter

    def ask(self, path: str, headers: dict[str, str] | None = None) -> str:
        response = self.client.post(path, json={"question": "What did we spend on paid search?"}, headers=headers)
        assert response.status_code == 200
        return response.json()["answer"]


@contextmanager
def running(collector: Collector, emet_at: str | None, private: bool = False) -> Generator[Run]:
    """The app with its own tracing, and emet_sdk.configure() before it, after it, or no emet_sdk in the app at all.

    A private app never sets the global provider: it hands its own to each library."""
    reset_globals()
    if emet_at == "before":
        emet_sdk.configure(service_name="orchestrator")
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource({"service.name": "orchestrator"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=collector.endpoint)))
    if not private:
        trace.set_tracer_provider(provider)
    if emet_at == "after":
        emet_sdk.configure(service_name="orchestrator", tracer_provider=provider if private else None)
    app = make_app(with_emet=emet_at is not None, private=provider if private else None)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider if private else None)
    try:
        with TestClient(app) as client:
            yield Run(client, exporter)
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
        provider.shutdown()


def described(spans: tuple[ReadableSpan, ...]) -> list[dict[str, Any]]:
    """Everything an exporter receives of each span, but its ids and clocks."""
    names = {span.context.span_id: span.name for span in spans if span.context}

    def attributes(raw: Any) -> dict[str, Any]:
        return {key: "<varies>" if key in VOLATILE else value for key, value in dict(raw or {}).items()}

    return [
        {
            "name": span.name,
            "parent": names.get(span.parent.span_id) if span.parent else None,
            "kind": span.kind.name,
            "scope": span.instrumentation_scope.name if span.instrumentation_scope else None,
            "status": (span.status.status_code.name, span.status.description),
            "attributes": attributes(span.attributes),
            "events": [(event.name, attributes(event.attributes)) for event in span.events],
            "links": len(span.links),
            "resource": dict(span.resource.attributes),
            "sampled": span.context.trace_flags.sampled if span.context else None,
        }
        for span in spans
    ]


def both_turns(run: Run) -> list[dict[str, Any]]:
    assert run.ask("/chat/thread-7") == ANSWER_TEXT
    assert run.ask("/stream/thread-8") == ANSWER_TEXT
    return described(run.exporter.get_finished_spans())


def by_kind(batch: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [span for span in batch["spans"] if span["kind"] == kind]


TOOL_SPAN_ATTRIBUTES = {
    "gen_ai.operation.name": "execute_tool",
    "gen_ai.tool.name": "get_spend",
    "gen_ai.tool.call.id": TOOL_USE[1]["id"],
    "gen_ai.tool.call.arguments": json.dumps({"channel": "search"}),
    "gen_ai.tool.call.result": json.dumps(ROWS),
}


@pytest.mark.parametrize("emet_at", ["after", "before"])
def test_emet_adds_only_the_tool_spans_and_leaves_every_other_span_as_the_app_made_it(
    collector: Collector, emet: list[dict[str, Any]], emet_at: str, caplog: pytest.LogCaptureFixture
) -> None:
    with running(collector, None) as run:
        without = both_turns(run)
    without_names, collector.names = collector.names, []
    with running(collector, emet_at) as run:
        with_emet = both_turns(run)
        assert emet_sdk.flush(5)
    tool_spans = [span for span in with_emet if span["scope"] == "emet_sdk"]
    others = [span for span in with_emet if span["scope"] != "emet_sdk"]
    # Names, attributes, events, links, parents, status and resource of the app's own spans
    assert others == without
    assert [span["name"] for span in without if span["kind"] in ("SERVER", "CLIENT")] == [
        "anthropic.messages.create",
        "anthropic.messages.create",
        "POST /chat/{thread}",
        "anthropic.messages.create",
        "POST /stream/{thread}",
    ]
    assert not [name for name in without_names if name.startswith("execute_tool")]
    # tool_call() adds the one span GenAI semantic conventions define for a tool run by the app's own code
    [tool_span] = tool_spans
    assert tool_span == {
        "name": "execute_tool get_spend",
        "parent": "POST /chat/{thread}",
        "kind": "INTERNAL",
        "scope": "emet_sdk",
        "status": ("UNSET", None),
        "attributes": TOOL_SPAN_ATTRIBUTES,
        "events": [],
        "links": 0,
        "resource": without[0]["resource"],
        "sampled": True,
    }
    assert sorted(collector.names) == sorted([*without_names, "execute_tool get_spend"])
    assert len(emet) == 2
    assert "Overriding of current TracerProvider" not in caplog.text


@pytest.mark.parametrize("emet_at", ["after", "before"])
def test_a_tool_turn_reaches_emet_with_its_answer_its_evidence_and_its_finish_reason(
    collector: Collector, emet: list[dict[str, Any]], emet_at: str
) -> None:
    with running(collector, emet_at) as run:
        run.ask("/chat/thread-7")
        assert emet_sdk.flush(5)
    [batch] = emet
    assert (batch["tenant_ref"], batch["conversation_id"], batch["end"]) == ("team_editorial", "thread-7", True)
    # Only the turn's GenAI spans: the request span and its send and receive spans stay out
    assert [(span["kind"], span["name"]) for span in batch["spans"]] == [
        ("model", "anthropic.messages.create"),
        ("tool", "execute_tool get_spend"),
        ("model", "anthropic.messages.create"),
        ("turn", "emet.turn"),
    ]
    asked, final = by_kind(batch, "model")
    assert (asked["finish_reason"], asked.get("is_final_output")) == ("tool_use", None)
    assert (final["finish_reason"], final["is_final_output"]) == ("end_turn", True)
    assert (final["provider"], final["model_name"]) == ("gcp.vertex_ai", "claude-sonnet-4-5")
    assert final["payload"]["output_messages"] == [
        {"role": "assistant", "parts": [{"type": "text", "content": ANSWER_TEXT}]}
    ]
    [tool] = by_kind(batch, "tool")
    assert tool["status"] == "ok"
    assert tool["payload"] == {"arguments": {"channel": "search"}, "result": json.dumps(ROWS)}
    # The tool span carries the id the model asked with, so Emet can pair the two
    [request] = [part for part in asked["payload"]["output_messages"][0]["parts"] if part["type"] == "tool_call"]
    assert tool["tool_call_id"] == request["id"] == TOOL_USE[1]["id"]


def test_an_app_that_keeps_its_provider_private_gets_the_same_spans_and_the_turn_with_its_evidence(
    collector: Collector, emet: list[dict[str, Any]]
) -> None:
    with running(collector, None, private=True) as run:
        without = both_turns(run)
    without_names, collector.names = collector.names, []
    with running(collector, "after", private=True) as run:
        with_emet = both_turns(run)
        assert emet_sdk.flush(5)
        assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    assert len(without) > 5
    assert [span for span in with_emet if span["scope"] != "emet_sdk"] == without
    [tool_span] = [span for span in with_emet if span["scope"] == "emet_sdk"]
    assert (tool_span["parent"], tool_span["attributes"]) == ("POST /chat/{thread}", TOOL_SPAN_ATTRIBUTES)
    assert tool_span["resource"] == without[0]["resource"]
    assert sorted(collector.names) == sorted([*without_names, "execute_tool get_spend"])
    chat, streamed = emet
    assert [(span["kind"], span["name"]) for span in chat["spans"]] == [
        ("model", "anthropic.messages.create"),
        ("tool", "execute_tool get_spend"),
        ("model", "anthropic.messages.create"),
        ("turn", "emet.turn"),
    ]
    [tool] = by_kind(chat, "tool")
    assert tool["payload"] == {"arguments": {"channel": "search"}, "result": json.dumps(ROWS)}
    assert tool["tool_call_id"] == TOOL_USE[1]["id"]
    assert by_kind(chat, "model")[1]["payload"]["output_messages"] == [
        {"role": "assistant", "parts": [{"type": "text", "content": ANSWER_TEXT}]}
    ]
    assert [span["kind"] for span in streamed["spans"]] == ["model", "turn"]


def test_a_streamed_turn_reaches_emet_with_its_answer_and_its_finish_reason(
    collector: Collector, emet: list[dict[str, Any]]
) -> None:
    with running(collector, "after") as run:
        run.ask("/stream/thread-8")
        assert emet_sdk.flush(5)
    [batch] = emet
    assert batch["conversation_id"] == "thread-8"
    [model] = by_kind(batch, "model")
    assert (model["finish_reason"], model["is_final_output"]) == ("end_turn", True)
    assert model["payload"]["output_messages"][0]["parts"] == [{"type": "text", "content": ANSWER_TEXT}]


def test_a_trace_the_caller_sampled_out_reaches_neither_emet_nor_the_other_exporters(
    collector: Collector, emet: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="emet_sdk")
    with running(collector, "after") as run:
        # The default sampler follows the caller's decision: https://www.w3.org/TR/trace-context/#sampled-flag
        run.ask("/chat/thread-7", {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-00"})
        assert emet_sdk.flush(5)
        assert run.exporter.get_finished_spans() == ()
    assert emet == []
    assert "Emet skipped a turn: no_spans" in caplog.text


EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "fastapi-claude-vertex"
THREAD = "3f2b8a4e-6c1d-4a57-9e0b-5d7c1a2b3c4d"


@pytest.fixture
def example(
    monkeypatch: pytest.MonkeyPatch,
    collector: Collector,
    emet: list[dict[str, Any]],
) -> Iterator[ModuleType]:
    monkeypatch.syspath_prepend(str(EXAMPLE))
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.endpoint.removesuffix("/v1/traces"))
    for name in ("main", "fake_vertex", "data"):
        sys.modules.pop(name, None)
    module = importlib.import_module("main")
    try:
        yield module
    finally:
        FastAPIInstrumentor.uninstrument_app(module.app)
        module.provider.shutdown()
        for name in ("main", "fake_vertex", "data"):
            sys.modules.pop(name, None)


def test_the_example_answers_and_both_pipelines_get_the_turn(
    example: ModuleType,
    collector: Collector,
    emet: list[dict[str, Any]],
) -> None:
    with TestClient(example.app) as client:
        refused = client.post("/chat", json={"message": "hi", "thread_id": "maya@marlowhome.example"})
        response = client.post("/chat", json={"message": "What did we spend on paid search?", "thread_id": THREAD})
    assert refused.status_code == 422
    assert response.json() == {"answer": "Spend was 48,210.55 USD."}
    example.provider.force_flush()
    assert emet_sdk.flush(5)
    assert "anthropic.messages.create" in collector.names
    assert "execute_tool get_spend" in collector.names
    [batch] = emet
    assert batch["conversation_id"] == THREAD
    model = [span for span in batch["spans"] if span["kind"] == "model"]
    assert [span["finish_reason"] for span in model] == ["tool_use", "end_turn"]
    [tool] = [span for span in batch["spans"] if span["kind"] == "tool"]
    assert tool["status"] == "ok"
    assert tool["tool_call_id"] == "toolu_01A09q90qw90lq917835lq9"
