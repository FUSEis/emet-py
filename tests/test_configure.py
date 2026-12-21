from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.util._once import Once

import emet_sdk
from emet_sdk import _configure, _transport, _turn, _worker
from emet_sdk._delivery import DeliveryResult, captured
from emet_sdk._report import ReportResult
from emet_sdk._transport import Reply

KEY = "emet_test_key_not_real"


def reset_globals(timeout: float = 5) -> None:
    # A turn left queued by a failed test is sent now, to the fake still installed, not after it is gone
    flushed = _configure._worker is None or _configure._worker.flush(timeout)
    trace._TRACER_PROVIDER_SET_ONCE = Once()
    trace._TRACER_PROVIDER = None
    _configure._processor = None
    _configure._tracer_provider = None
    _configure._worker = None
    _configure._reports = None
    _configure._dry_run = False
    _configure._said_off = False
    _configure._said_bad_provider = False
    _turn._listeners.clear()
    if not flushed:
        pytest.fail("a worker was still busy at the reset; a turn may reach the next test", pytrace=False)


@pytest.fixture(autouse=True)
def fresh_globals(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("EMET_APPLICATION_KEY", KEY)
    monkeypatch.delenv("EMET_ENDPOINT", raising=False)
    reset_globals()
    yield
    reset_globals()


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stands in for Emet, accepting every batch."""
    seen: list[dict[str, Any]] = []

    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        batch = json.loads(body)
        seen.append({"url": url, "headers": headers, "batch": batch})
        answer = {"trace": "t-uuid", "conversation": "c-uuid", "accepted": len(batch["spans"]), "gaps": {}}
        return Reply(202, {}, json.dumps(answer).encode())

    monkeypatch.setattr(_transport, "urllib_post", post)
    return seen


def chat_turn(content: str = "hi", system: str | None = None) -> None:
    tracer = trace.get_tracer("test")
    attributes = {
        "gen_ai.operation.name": "chat",
        "gen_ai.input.messages": json.dumps([{"role": "user", "parts": [{"type": "text", "content": content}]}]),
    }
    if system is not None:
        attributes["gen_ai.system_instructions"] = system
    with (
        emet_sdk.turn("team", "thread-1", user="ada@acme.example"),
        tracer.start_as_current_span("chat", attributes=attributes),
    ):
        pass


def attached(provider: Any) -> bool:
    return _configure._processor in provider._active_span_processor._span_processors


def test_creates_an_sdk_provider_at_the_first_turn_when_the_app_has_none(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="emet_sdk")
    emet_sdk.configure()
    # Not yet: the app may still set its own
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    chat_turn()
    chat_turn()
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    assert provider._active_span_processor._span_processors.count(_configure._processor) == 1
    assert emet_sdk.flush(5)
    assert len(posts) == 2
    assert caplog.text.count("Emet created the app's TracerProvider") == 1


def test_configured_before_the_apps_provider_it_joins_that_provider(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    emet_sdk.configure()
    theirs, exporter = TracerProvider(), InMemorySpanExporter()
    theirs.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(theirs)
    chat_turn()
    assert trace.get_tracer_provider() is theirs
    assert attached(theirs)
    # The app's own exporter still receives its spans, and Emet the turn
    assert [span.name for span in exporter.get_finished_spans()] == ["chat"]
    assert emet_sdk.flush(5)
    assert len(posts[0]["batch"]["spans"]) == 2
    assert "Overriding of current TracerProvider" not in caplog.text
    assert "Emet created" not in caplog.text


def test_a_provider_set_late_that_cannot_take_a_processor_skips_the_turn(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    emet_sdk.configure()
    trace.set_tracer_provider(trace.NoOpTracerProvider())
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts == []
    assert caplog.text.count("Emet is off: the app's tracer provider") == 1
    result = emet_sdk.report(sent, timeout=0)
    assert (result.status, result.reason) == ("not_sent", "no_spans")


def test_a_failure_to_join_the_provider_never_raises_into_the_app(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> trace.TracerProvider:
        raise RuntimeError("boom")

    emet_sdk.configure()
    monkeypatch.setattr(trace, "get_tracer_provider", broken)
    with emet_sdk.turn("team", "thread-1"):
        pass
    assert "Emet is off: it could not join" in caplog.text


def test_a_turn_opened_while_the_first_one_is_joining_waits_for_the_provider(
    posts: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    joining, release, waiting, second_started = (threading.Event() for _ in range(4))
    held: list[bool] = []
    real_add = _configure._add_span_processor

    def slow_add() -> Any:
        joining.set()
        assert release.wait(5)
        return real_add()

    def second() -> None:
        with emet_sdk.turn("team", "thread-2"):
            second_started.set()
            with trace.get_tracer("test").start_as_current_span("chat", attributes={"gen_ai.operation.name": "chat"}):
                pass

    class Watched:
        """The listener's lock, saying when the second thread reaches it."""

        def __init__(self, lock: Any) -> None:
            self._lock = lock

        def __enter__(self) -> None:
            if threading.current_thread() is threads[1]:
                held.append(self._lock.locked())
                waiting.set()
            self._lock.acquire()

        def __exit__(self, *exc: object) -> None:
            self._lock.release()

    emet_sdk.configure()
    [listener] = _turn._listeners
    assert isinstance(listener, _configure._AtFirstTurn)
    listener._lock = Watched(listener._lock)  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setattr(_configure, "_add_span_processor", slow_add)
    threads = [threading.Thread(target=chat_turn), threading.Thread(target=second)]
    threads[0].start()
    assert joining.wait(5)
    threads[1].start()
    assert waiting.wait(5)
    # Its spans would be lost: the provider has no Emet processor yet
    assert held == [True]
    assert not second_started.is_set()
    release.set()
    for thread in threads:
        thread.join(5)
    assert second_started.is_set()
    assert emet_sdk.flush(5)
    assert sorted(len(post["batch"]["spans"]) for post in posts) == [2, 2]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_a_child_forked_while_the_first_turn_is_joining_still_runs_its_turns() -> None:
    emet_sdk.configure(dry_run=True)
    [listener] = _turn._listeners
    assert isinstance(listener, _configure._AtFirstTurn)
    with listener._lock:
        pid = os.fork()
        if pid == 0:
            child = threading.Thread(target=chat_turn, daemon=True)
            child.start()
            child.join(3)
            os._exit(1 if child.is_alive() else 0)
    assert os.waitpid(pid, 0)[1] == 0


def test_a_span_opened_before_the_first_turn_is_not_recorded_and_the_turn_is_still_sent(
    posts: list[dict[str, Any]],
) -> None:
    emet_sdk.configure()
    tracer = trace.get_tracer("app")
    recording: list[bool] = []
    for _ in range(2):
        with tracer.start_as_current_span("request") as request:
            recording.append(request.is_recording())
            chat_turn()
    # No provider until the first turn opens, so the first request span is a no-op one
    assert recording == [False, True]
    assert emet_sdk.flush(5)
    assert [len(post["batch"]["spans"]) for post in posts] == [2, 2]


def test_without_a_provider_of_its_own_the_app_cannot_add_a_processor_before_the_first_turn(
    posts: list[dict[str, Any]],
) -> None:
    emet_sdk.configure()
    assert not hasattr(trace.get_tracer_provider(), "add_span_processor")
    chat_turn()
    assert callable(getattr(trace.get_tracer_provider(), "add_span_processor", None))
    assert emet_sdk.flush(5)
    assert len(posts) == 1


def test_adds_to_the_apps_provider_without_replacing_it(posts: list[dict[str, Any]]) -> None:
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    emet_sdk.configure()
    processor = _configure._processor
    assert trace.get_tracer_provider() is provider
    assert processor in provider._active_span_processor._span_processors
    chat_turn()
    assert emet_sdk.flush(5)
    assert len(posts[0]["batch"]["spans"]) == 2


def test_uses_the_provider_another_thread_set_first(
    monkeypatch: pytest.MonkeyPatch, posts: list[dict[str, Any]]
) -> None:
    theirs = TracerProvider()
    real_set = trace.set_tracer_provider

    def set_after_them(provider: trace.TracerProvider) -> None:
        real_set(theirs)
        real_set(provider)

    monkeypatch.setattr(trace, "set_tracer_provider", set_after_them)
    emet_sdk.configure()
    chat_turn()
    assert trace.get_tracer_provider() is theirs
    assert attached(theirs)
    assert emet_sdk.flush(5)
    assert len(posts) == 1


def private_turn(provider: TracerProvider) -> None:
    with (
        emet_sdk.turn("team", "thread-1"),
        provider.get_tracer("test").start_as_current_span("chat", attributes={"gen_ai.operation.name": "chat"}),
        emet_sdk.tool_call("get_spend", call_id="toolu_1") as call,
    ):
        call.result("48210.55")


def test_a_provider_passed_in_is_joined_at_once_and_the_global_one_is_left_alone(
    posts: list[dict[str, Any]],
) -> None:
    theirs, exporter = TracerProvider(), InMemorySpanExporter()
    theirs.add_span_processor(SimpleSpanProcessor(exporter))
    emet_sdk.configure(tracer_provider=theirs)
    assert attached(theirs)
    assert _turn._listeners == [_configure._processor]
    private_turn(theirs)
    assert emet_sdk.flush(5)
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    # tool_call() records on the same provider, so the app's exporter and Emet both get the tool span
    assert [span.name for span in exporter.get_finished_spans()] == ["execute_tool get_spend", "chat"]
    [post] = posts
    assert [span["kind"] for span in post["batch"]["spans"]] == ["model", "tool", "turn"]


def test_a_provider_passed_in_and_set_as_the_global_one_later_is_joined_once(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    theirs = TracerProvider()
    emet_sdk.configure(tracer_provider=theirs)
    trace.set_tracer_provider(theirs)
    emet_sdk.configure()
    emet_sdk.configure(tracer_provider=theirs)
    private_turn(theirs)
    chat_turn()
    assert theirs._active_span_processor._span_processors.count(_configure._processor) == 1
    assert emet_sdk.flush(5)
    assert [len(post["batch"]["spans"]) for post in posts] == [3, 2]
    assert "Overriding of current TracerProvider" not in caplog.text


def test_a_provider_passed_in_wins_over_another_global_one(posts: list[dict[str, Any]]) -> None:
    theirs, other = TracerProvider(), TracerProvider()
    trace.set_tracer_provider(other)
    emet_sdk.configure(tracer_provider=theirs)
    assert attached(theirs)
    assert not attached(other)
    private_turn(theirs)
    assert emet_sdk.flush(5)
    assert [span["kind"] for span in posts[0]["batch"]["spans"]] == ["model", "tool", "turn"]


def test_the_global_proxy_passed_in_means_the_global_provider(posts: list[dict[str, Any]]) -> None:
    emet_sdk.configure(tracer_provider=trace.get_tracer_provider())
    theirs = TracerProvider()
    trace.set_tracer_provider(theirs)
    chat_turn()
    assert attached(theirs)
    assert emet_sdk.flush(5)
    assert len(posts) == 1


def test_a_provider_passed_in_that_cannot_take_a_processor_turns_emet_off(caplog: pytest.LogCaptureFixture) -> None:
    emet_sdk.configure(tracer_provider=trace.NoOpTracerProvider())
    assert _configure._processor is None
    assert _turn._listeners == []
    assert "NoOpTracerProvider, cannot take a span processor. Pass an opentelemetry.sdk" in caplog.text
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)


def test_without_a_key_tool_calls_still_go_to_the_provider_passed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    theirs, exporter = TracerProvider(), InMemorySpanExporter()
    theirs.add_span_processor(SimpleSpanProcessor(exporter))
    emet_sdk.configure(tracer_provider=theirs)
    assert _configure._processor is None
    private_turn(theirs)
    assert [span.name for span in exporter.get_finished_spans()] == ["execute_tool get_spend", "chat"]


def test_a_later_call_without_a_provider_keeps_the_one_passed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    theirs, exporter = TracerProvider(), InMemorySpanExporter()
    theirs.add_span_processor(SimpleSpanProcessor(exporter))
    emet_sdk.configure(tracer_provider=theirs)
    emet_sdk.configure()
    private_turn(theirs)
    assert [span.name for span in exporter.get_finished_spans()] == ["execute_tool get_spend", "chat"]


def test_calling_it_again_does_nothing() -> None:
    emet_sdk.configure()
    first = _configure._processor
    emet_sdk.configure()
    assert _configure._processor is first
    assert len(_turn._listeners) == 1


def test_a_provider_that_cannot_take_a_processor_turns_emet_off(caplog: pytest.LogCaptureFixture) -> None:
    trace.set_tracer_provider(trace.NoOpTracerProvider())
    emet_sdk.configure()
    emet_sdk.configure()
    assert _configure._processor is None
    assert _turn._listeners == []
    off = [r for r in caplog.records if "Emet is off" in r.getMessage()]
    assert len(off) == 1
    assert "opentelemetry.sdk.trace.TracerProvider" in off[0].getMessage()


def test_a_provider_that_refuses_the_processor_turns_emet_off(caplog: pytest.LogCaptureFixture) -> None:
    class Refusing(trace.NoOpTracerProvider):
        def add_span_processor(self, processor: Any) -> None:
            raise RuntimeError("no")

    trace.set_tracer_provider(Refusing())
    emet_sdk.configure()
    assert _configure._processor is None
    assert _turn._listeners == []
    assert "Emet is off" in caplog.text


class WrappingProvider(trace.TracerProvider):
    """Wraps the SDK's provider without subclassing it, as Logfire's does."""

    def __init__(self, inner: TracerProvider) -> None:
        self.inner = inner

    def get_tracer(self, *args: Any, **kwargs: Any) -> trace.Tracer:
        return self.inner.get_tracer(*args, **kwargs)

    def add_span_processor(self, processor: Any) -> None:
        self.inner.add_span_processor(processor)


def test_a_provider_that_wraps_the_sdk_works(posts: list[dict[str, Any]]) -> None:
    trace.set_tracer_provider(WrappingProvider(TracerProvider()))
    emet_sdk.configure()
    chat_turn()
    assert emet_sdk.flush(5)
    assert len(posts[0]["batch"]["spans"]) == 2


def test_a_configured_app_sends_its_turns_and_reports_them(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(service_name="support-agent", on_delivery=results.append)
    assert _configure._worker is not None
    with caplog.at_level(logging.INFO, logger="emet_sdk"):
        chat_turn(f"my key is {KEY}")
        chat_turn()
        assert emet_sdk.flush(5)
    first, _ = posts
    assert first["url"] == "https://app.emet.so/api/v1/traces/"
    assert first["headers"]["Authorization"] == f"Bearer {KEY}"
    batch = first["batch"]
    assert (batch["tenant_ref"], batch["enduser_ref"], batch["resource"]["service.name"]) == (
        "team",
        "ada@acme.example",
        "support-agent",
    )
    # The key is a secret like any other, wherever the app put it
    assert KEY not in json.dumps(batch)
    assert [(r["status"], r["trace"], r["accepted"]) for r in results] == [("sent", "t-uuid", 2)] * 2
    # One line for the first turn, none for a repeat of the same outcome
    assert caplog.text.count("Emet captured turn") == 1


def test_without_a_key_emet_is_off_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, posts: list[dict[str, Any]]
) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    emet_sdk.configure()
    emet_sdk.configure()
    chat_turn()
    assert caplog.text.count("Emet is off: EMET_APPLICATION_KEY is not set") == 1
    assert (_configure._processor, _turn._listeners, posts) == (None, [], [])
    assert emet_sdk.flush(1)


def test_a_skipped_turn_is_reported_not_sent(posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    with emet_sdk.turn("team", "thread-1"):
        pass
    assert emet_sdk.flush(5)
    assert [(r["status"], r["reason"]) for r in results] == [("skipped", "no_spans")]
    assert posts == []
    assert "Emet skipped a turn: no_spans" in caplog.text


@pytest.mark.parametrize("redaction", [None, emet_sdk.Redaction(pii=["email"])], ids=["no policy", "policy"])
@pytest.mark.parametrize("levels", [200, 201, 100_000])
def test_a_turn_with_deeply_nested_json_is_still_sent(
    posts: list[dict[str, Any]], tmp_path: Any, levels: int, redaction: emet_sdk.Redaction | None
) -> None:
    results: list[DeliveryResult] = []
    payload_file = tmp_path / "payload.json"
    emet_sdk.configure(
        on_delivery=results.append, redaction=redaction, on_payload=emet_sdk.write_payload_file(payload_file)
    )
    result = "[" * (levels - 1) + json.dumps({"password": "correcthorsebatterystaple"}) + "]" * (levels - 1)
    messages = json.dumps([{"role": "user", "parts": [{"type": "text", "content": "What did we spend?"}]}])
    tracer = trace.get_tracer("test")
    with (
        emet_sdk.turn("team", "thread-1"),
        tracer.start_as_current_span("invoke_agent", attributes={"gen_ai.operation.name": "invoke_agent"}),
    ):
        with emet_sdk.tool_call("lookup", {"q": "spend"}) as call:
            call.result(result)
        with tracer.start_as_current_span(
            "chat", attributes={"gen_ai.operation.name": "chat", "gen_ai.input.messages": messages}
        ):
            pass
    assert emet_sdk.flush(5)
    assert [(r["status"], r["reason"]) for r in results] == [("sent", "")]
    [post] = posts
    tool, chat = (next(s for s in post["batch"]["spans"] if s["kind"] == kind) for kind in ("tool", "model"))
    assert chat["payload"]["input_messages"][0]["parts"][0]["content"] == "What did we spend?"
    assert tool["payload"]["arguments"] == {"q": "spend"}
    assert "correcthorse" not in json.dumps(post["batch"])
    assert tool["payload"]["result"].startswith("[application/json not sent: ") == (levels > 200)
    assert tool in json.loads(payload_file.read_text())["spans"]


def test_a_failing_on_delivery_is_caught(posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture) -> None:
    def broken(result: DeliveryResult) -> None:
        raise RuntimeError("boom")

    emet_sdk.configure(on_delivery=broken)
    chat_turn()
    assert emet_sdk.flush(5)
    assert "on_delivery callback failed" in caplog.text


def test_problems_are_logged_when_the_outcome_changes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    answers = [
        {"accepted": 2, "unattributed": True, "late": True, "gaps": {"missing_tool_results": ["x"]}},
        {"accepted": 2, "unattributed": True, "late": True, "gaps": {"missing_tool_results": ["y"]}},
        None,
    ]

    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        answer = answers.pop(0)
        if answer is None:
            return Reply(403, {}, b'{"code": "permission_denied"}')
        return Reply(202, {}, json.dumps(answer).encode())

    monkeypatch.setattr(_transport, "urllib_post", post)
    emet_sdk.configure()
    chat_turn()
    chat_turn()
    chat_turn()
    assert emet_sdk.flush(5)
    assert "tenant_ref matched no Team; it arrived after the trace closed; missing_tool_results: x" in caplog.text
    assert "missing_tool_results: y" in caplog.text
    assert "stopped sending turn" in caplog.text
    assert "http_4xx (permission_denied)" in caplog.text


def test_an_endpoint_other_than_production_or_localhost_is_refused() -> None:
    with pytest.raises(ValueError, match="localhost"):
        emet_sdk.configure(endpoint="https://example.com")
    assert _configure._processor is None


def test_emet_endpoint_points_the_app_at_a_local_emet(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        seen.append(url)
        return Reply(202, {}, json.dumps({"accepted": 2, "gaps": {}}).encode())

    monkeypatch.setattr(_transport, "urllib_post", post)
    monkeypatch.setenv("EMET_ENDPOINT", "http://localhost:8000")
    emet_sdk.configure()
    chat_turn()
    assert emet_sdk.flush(5)
    assert seen == ["http://localhost:8000/api/v1/traces/"]


def test_an_explicit_endpoint_wins_over_emet_endpoint(
    monkeypatch: pytest.MonkeyPatch, posts: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("EMET_ENDPOINT", "http://localhost:8000")
    emet_sdk.configure(endpoint="https://app.emet.so")
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts[0]["url"] == "https://app.emet.so/api/v1/traces/"


def test_a_disallowed_emet_endpoint_turns_emet_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EMET_ENDPOINT", "https://user:token@example.com")
    emet_sdk.configure()
    emet_sdk.configure()
    assert _configure._processor is None
    assert caplog.text.count("Emet is off: EMET_ENDPOINT is not https://app.emet.so or a localhost address") == 1
    # The value is never logged: a URL can carry credentials
    assert "token" not in caplog.text and "example.com" not in caplog.text
    assert KEY not in caplog.text


def test_a_bad_emet_endpoint_after_setup_leaves_emet_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    emet_sdk.configure()
    processor = _configure._processor
    monkeypatch.setenv("EMET_ENDPOINT", "https://example.com")
    emet_sdk.configure()
    assert _configure._processor is processor is not None
    assert "Emet is off" not in caplog.text


def test_a_non_production_endpoint_is_said_at_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, posts: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("EMET_ENDPOINT", "http://localhost:8000")
    emet_sdk.configure()
    assert "Emet sends turns to http://localhost:8000, not production (set by EMET_ENDPOINT)" in caplog.text


def test_production_needs_no_startup_line(caplog: pytest.LogCaptureFixture, posts: list[dict[str, Any]]) -> None:
    emet_sdk.configure()
    assert "not production" not in caplog.text


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_emet_endpoint_means_production(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, posts: list[dict[str, Any]], blank: str
) -> None:
    monkeypatch.setenv("EMET_ENDPOINT", blank)
    emet_sdk.configure()
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts[0]["url"] == "https://app.emet.so/api/v1/traces/"
    assert "not production" not in caplog.text


def test_an_explicit_local_endpoint_is_said_at_startup(
    caplog: pytest.LogCaptureFixture, posts: list[dict[str, Any]]
) -> None:
    emet_sdk.configure(endpoint="http://localhost:8000")
    assert "not production (set by the endpoint argument). Remove it to send to production." in caplog.text


TRACE = "11111111-1111-1111-1111-111111111111"
FLAGGED_REPORT = {"version": 1, "report": {"status": "flagged"}, "claims": []}


@pytest.fixture
def emet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stands in for Emet: accepts every batch onto one trace and answers each report read from a script."""
    seen: dict[str, Any] = {"posts": 0, "reads": [], "answers": []}

    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        seen["posts"] += 1
        answer = {"trace": TRACE, "conversation": "c-uuid", "accepted": len(json.loads(body)["spans"]), "gaps": {}}
        return Reply(202, {}, json.dumps(answer).encode())

    def get(url: str, headers: dict[str, str], timeout: float) -> Reply:
        seen["reads"].append({"url": url, "headers": headers})
        answer = seen["answers"].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(_transport, "urllib_post", post)
    monkeypatch.setattr(_transport, "urllib_get", get)
    return seen


def test_report_reads_back_the_turn_the_block_sent(emet: dict[str, Any]) -> None:
    emet["answers"] = [Reply(200, {}, json.dumps(FLAGGED_REPORT).encode())]
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent, trace.get_tracer("test").start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
    assert emet_sdk.flush(5)
    result = emet_sdk.report(sent, timeout=5)
    assert result == ReportResult("ready", "", TRACE, FLAGGED_REPORT)
    assert result.flagged
    [read] = emet["reads"]
    assert read["url"] == f"https://app.emet.so/api/v1/traces/{TRACE}/report/"
    assert read["headers"]["Authorization"] == f"Bearer {KEY}"
    # The trace id came from the send, with no second lookup
    assert emet["posts"] == 1


async def test_areport_reads_back_the_turn_the_block_sent(emet: dict[str, Any]) -> None:
    emet["answers"] = [Reply(200, {}, json.dumps(FLAGGED_REPORT).encode())]
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent, trace.get_tracer("test").start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
    assert emet_sdk.flush(5)
    result = await emet_sdk.areport(sent, timeout=5)
    assert (result.status, result.trace, result.flagged) == ("ready", TRACE, True)


def test_report_takes_the_trace_id_of_a_delivery_result(emet: dict[str, Any]) -> None:
    emet["answers"] = [Reply(404, {}, b'{"code": "not_assessed"}')]
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    chat_turn()
    assert emet_sdk.flush(5)
    result = emet_sdk.report(results[0]["trace"], timeout=0)
    assert (result.status, result.trace, result.flagged) == ("not_assessed", TRACE, False)


def test_report_on_a_skipped_turn_says_it_was_not_sent(emet: dict[str, Any]) -> None:
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    assert emet_sdk.flush(5)
    result = emet_sdk.report(sent, timeout=5)
    assert (result.status, result.reason, emet["reads"]) == ("not_sent", "no_spans", [])


def test_report_on_a_turn_the_sdk_failed_to_send_does_not_wait(
    emet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(_configure, "build_envelope", broken)
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    assert emet_sdk.flush(5)
    # The failed turn is on record, so report() answers without waiting out its budget
    result = emet_sdk.report(sent, timeout=0)
    assert (result.status, result.reason) == ("not_sent", "sdk_error")


def test_report_on_a_turn_dropped_at_a_full_queue_does_not_wait(
    emet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_worker, "MAX_QUEUED_TURNS", 0)
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    result = emet_sdk.report(sent, timeout=0)
    assert (result.status, result.reason, emet["reads"]) == ("not_sent", "queue_full", [])


def test_report_on_a_turn_dropped_while_the_app_exits_does_not_wait(
    emet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't create new thread at interpreter shutdown")

    trace.set_tracer_provider(TracerProvider())
    emet_sdk.configure()
    monkeypatch.setattr(threading.Thread, "start", refuse)
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    monkeypatch.undo()
    result = emet_sdk.report(sent, timeout=0)
    assert (result.status, result.reason, emet["reads"]) == ("not_sent", "app_exiting", [])


async def test_without_a_key_report_says_emet_is_off(monkeypatch: pytest.MonkeyPatch, emet: dict[str, Any]) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    emet_sdk.configure()
    with emet_sdk.turn("team", "thread-1") as sent:
        pass
    off = ReportResult("not_sent", "emet_off")
    assert emet_sdk.report(sent, timeout=5) == off
    assert emet_sdk.report(TRACE, timeout=5) == off
    assert await emet_sdk.areport(sent, timeout=5) == off
    assert emet["reads"] == []


async def test_report_never_raises_into_the_app(emet: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    emet["answers"] = [RuntimeError("boom"), RuntimeError("boom")]
    emet_sdk.configure()
    broken = ReportResult("unavailable", "sdk_error")
    assert emet_sdk.report(TRACE, timeout=5) == broken
    assert await emet_sdk.areport(TRACE, timeout=5) == broken
    assert emet_sdk.report(TRACE, timeout="soon") == broken  # type: ignore[arg-type]
    assert caplog.text.count("Emet failed to read a report") == 3
    assert KEY not in caplog.text


def test_report_refuses_to_wait_on_the_sdks_own_thread(emet: dict[str, Any]) -> None:
    seen: list[tuple[str, ReportResult]] = []

    def on_delivery(result: DeliveryResult) -> None:
        seen.append((threading.current_thread().name, emet_sdk.report(result["trace"], timeout=30)))

    emet_sdk.configure(on_delivery=on_delivery)
    chat_turn()
    assert emet_sdk.flush(5)
    assert seen == [("emet-sdk", ReportResult("unavailable", "sdk_thread"))]
    assert emet["reads"] == []


MASKING_KEY = "m" * 32


def test_redaction_masks_the_bytes_that_are_sent(posts: list[dict[str, Any]]) -> None:
    redaction = emet_sdk.Redaction(terms={"acme": ["Acme"]}, pii=["email"], key=MASKING_KEY)
    emet_sdk.configure(redaction=redaction)
    chat_turn(f"Acme asked, write to ada@acme.example, key {MASKING_KEY}")
    assert emet_sdk.flush(5)
    [post] = posts
    sent = json.dumps(post["batch"])
    for leaked in ("Acme", "ada@", MASKING_KEY):
        assert leaked not in sent
    assert str(redaction.placeholder("acme")) in sent
    [root] = [s for s in post["batch"]["spans"] if s["kind"] == "turn"]
    assert root["attributes"]["emet.masking"]["rules"] == ["email", "term"]


def test_every_listed_value_is_gone_from_the_bytes_that_are_sent(posts: list[dict[str, Any]]) -> None:
    redaction = emet_sdk.Redaction(
        hide=["tool_results"],
        terms={"acme": ["Acme"]},
        pii=["email"],
        patterns={"card": r"\d{4}(?: \d{4}){3}"},
        key=MASKING_KEY,
    )
    emet_sdk.configure(redaction=redaction)
    tracer = trace.get_tracer("test")
    question = json.dumps([{"role": "user", "parts": [{"type": "text", "content": "Acme card 4111 1111 1111 1111?"}]}])
    answer = json.dumps(
        [{"role": "assistant", "parts": [{"type": "text", "content": "Acme spent 48210.55, ada@acme.example"}]}]
    )
    tool = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "get_spend",
        "gen_ai.tool.call.arguments": "{}",
        "gen_ai.tool.call.result": json.dumps({"client": "Acme", "spend": 48210.55}),
    }
    chat = {"gen_ai.operation.name": "chat", "gen_ai.input.messages": question, "gen_ai.output.messages": answer}
    with emet_sdk.turn("team", "acme-thread-1", user="ada@acme.example"):
        with tracer.start_as_current_span("execute_tool get_spend", attributes=tool):
            pass
        with tracer.start_as_current_span("chat", attributes=chat):
            pass
    assert emet_sdk.flush(5)
    [post] = posts
    sent = json.dumps(post["batch"])
    for leaked in ("Acme", "acme", "ada@", "4111 1111", MASKING_KEY):
        assert leaked not in sent
    assert "[HIDDEN:tool_result]" in sent and "[REDACTED:card]" in sent and "[REDACTED:email]" in sent
    # The answer is masked, not hidden: its numbers stay for Emet to check
    assert "48210.55" in sent and str(redaction.placeholder("acme")) in sent


def test_a_failing_mask_skips_the_turn_and_never_sends_it(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    def broken(envelope: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("client data in the message")

    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append, redaction=emet_sdk.Redaction(mask=broken))
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts == []
    assert [(r["status"], r["reason"]) for r in results] == [("skipped", "mask_failed")]
    # Only the exception type is logged; its message may hold the data being masked
    assert "RuntimeError" in caplog.text and "client data" not in caplog.text


def test_a_rule_that_fails_on_the_payload_sends_nothing(
    posts: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: emet_sdk.Redaction, text: str, counts: dict[str, int]) -> str:
        raise RuntimeError("rule failed")

    monkeypatch.setattr(emet_sdk.Redaction, "text", broken)
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append, redaction=emet_sdk.Redaction(pii=["email"]))
    chat_turn()
    assert emet_sdk.flush(5)
    assert (posts, [(r["status"], r["reason"]) for r in results]) == ([], [("stopped", "sdk_error")])


def test_a_failing_mask_never_sends_the_system_prompt(posts: list[dict[str, Any]]) -> None:
    held: list[bool] = []

    def broken(envelope: dict[str, Any]) -> dict[str, Any]:
        held.append("CLIENT SYSTEM PROMPT" in json.dumps(envelope))
        raise RuntimeError("boom")

    emet_sdk.configure(redaction=emet_sdk.Redaction(mask=broken))
    chat_turn(system="CLIENT SYSTEM PROMPT")
    assert emet_sdk.flush(5)
    assert (held, posts) == ([True], [])


def test_a_mask_that_returns_nothing_skips_the_turn(posts: list[dict[str, Any]]) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append, redaction=emet_sdk.Redaction(mask=lambda envelope: None))  # pyright: ignore[reportArgumentType]
    chat_turn()
    assert emet_sdk.flush(5)
    assert (posts, [r["reason"] for r in results]) == ([], ["mask_failed"])


def test_a_mask_that_drops_envelope_fields_skips_the_turn(posts: list[dict[str, Any]]) -> None:
    results: list[DeliveryResult] = []
    redaction = emet_sdk.Redaction(mask=lambda envelope: {"spans": envelope["spans"]})
    emet_sdk.configure(on_delivery=results.append, redaction=redaction)
    chat_turn()
    assert emet_sdk.flush(5)
    assert (posts, [r["reason"] for r in results]) == ([], ["mask_failed"])


def test_a_masked_service_name_is_counted_and_the_mask_is_reported(posts: list[dict[str, Any]]) -> None:
    redaction = emet_sdk.Redaction(terms={"acme": ["Acme"]}, mask=lambda envelope: envelope, key=MASKING_KEY)
    emet_sdk.configure(service_name="acme-reports", redaction=redaction)
    chat_turn()
    assert emet_sdk.flush(5)
    batch = posts[0]["batch"]
    assert batch["resource"]["service.name"] == f"{redaction.placeholder('acme')}-reports"
    [root] = [s for s in batch["spans"] if s["kind"] == "turn"]
    assert root["attributes"]["emet.masking"]["counts"]["term"] >= 1
    assert root["attributes"]["emet.masking"]["mask"] is True


def test_mask_sees_the_turn_after_every_rule_and_its_result_is_sent(posts: list[dict[str, Any]]) -> None:
    seen: list[str] = []

    def mask(envelope: dict[str, Any]) -> dict[str, Any]:
        seen.append(json.dumps(envelope))
        envelope["enduser_ref"] = "someone"
        return envelope

    emet_sdk.configure(redaction=emet_sdk.Redaction(pii=["email"], mask=mask))
    chat_turn("ada@acme.example")
    assert emet_sdk.flush(5)
    assert "ada@" not in seen[0]
    assert posts[0]["batch"]["enduser_ref"] == "someone"


def test_emet_hide_variables_apply_without_code(monkeypatch: pytest.MonkeyPatch, posts: list[dict[str, Any]]) -> None:
    monkeypatch.setenv("EMET_HIDE_USER_MESSAGES", "true")
    emet_sdk.configure()
    chat_turn("a client secret question")
    assert emet_sdk.flush(5)
    assert "a client secret question" not in json.dumps(posts[0]["batch"])


def test_a_bad_hiding_variable_turns_emet_off_without_raising(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EMET_HIDE_USER", "enabled")
    emet_sdk.configure()
    assert _configure._processor is None  # pyright: ignore[reportPrivateUsage]
    assert "Emet is off: EMET_HIDE_USER must be true or false" in caplog.text


def test_a_bad_hiding_variable_still_sends_tool_calls_to_the_provider_passed_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMET_HIDE_USER", "enabled")
    theirs, exporter = TracerProvider(), InMemorySpanExporter()
    theirs.add_span_processor(SimpleSpanProcessor(exporter))
    emet_sdk.configure(tracer_provider=theirs)
    assert _configure._processor is None  # pyright: ignore[reportPrivateUsage]
    private_turn(theirs)
    assert [span.name for span in exporter.get_finished_spans()] == ["execute_tool get_spend", "chat"]


def test_a_conversation_without_evidence_is_logged_with_both_fixes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        answer = {"accepted": len(json.loads(body)["spans"]), "gaps": {}, "no_evidence": True}
        return Reply(202, {}, json.dumps(answer).encode())

    monkeypatch.setattr(_transport, "urllib_post", post)
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    with caplog.at_level(logging.WARNING, logger="emet_sdk"):
        chat_turn()
        chat_turn()
        assert emet_sdk.flush(5)
    assert [(r["no_evidence"], captured(r)) for r in results] == [(True, True), (True, True)]
    # Logged when the outcome changes, like any other problem
    assert caplog.text.count("cannot check it") == 1
    assert "execute_tool" in caplog.text and "retrieval span" in caplog.text


def test_on_payload_sees_exactly_what_is_sent(posts: list[dict[str, Any]]) -> None:
    payloads: list[dict[str, Any]] = []
    redaction = emet_sdk.Redaction(pii=["email"])
    emet_sdk.configure(redaction=redaction, on_payload=payloads.append)
    chat_turn("write to ada@acme.example")
    assert emet_sdk.flush(5)
    [payload] = payloads
    [post] = posts
    by_id = {s["span_id"]: s for s in post["batch"]["spans"]}
    assert {s["span_id"]: s for s in payload["spans"]} == by_id
    assert "ada@" not in json.dumps(payload)


def test_on_payload_cannot_change_what_is_sent(posts: list[dict[str, Any]]) -> None:
    def tamper(payload: dict[str, Any]) -> None:
        payload["spans"].clear()

    emet_sdk.configure(on_payload=tamper)
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts[0]["batch"]["spans"]


def test_a_failing_on_payload_still_sends_the_turn(
    posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    def fail(payload: dict[str, Any]) -> None:
        raise RuntimeError("audit store down")

    emet_sdk.configure(on_payload=fail)
    chat_turn()
    assert emet_sdk.flush(5)
    assert posts
    assert "on_payload callback raised RuntimeError" in caplog.text


def test_dry_run_sends_nothing_and_needs_no_key(
    monkeypatch: pytest.MonkeyPatch, posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    payloads: list[dict[str, Any]] = []
    results: list[DeliveryResult] = []
    caplog.set_level(logging.INFO, "emet_sdk")
    emet_sdk.configure(dry_run=True, on_payload=payloads.append, on_delivery=results.append)
    with emet_sdk.turn("team", "thread-1") as sent, trace.get_tracer("test").start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
    assert emet_sdk.flush(5)
    assert posts == []
    assert len(payloads) == 1
    assert [(r["status"], r["trace_id"]) for r in results] == [("dry_run", payloads[0]["trace_id"])]
    assert _configure.DRY_RUN_MESSAGE in caplog.text
    assert _configure.OFF_MESSAGE not in caplog.text
    result = emet_sdk.report(sent, timeout=0)
    assert (result.status, result.reason) == ("not_sent", "dry_run")


def test_a_turn_left_unflushed_cannot_reach_the_network(
    no_outside_network: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}), _transport._NoRedirect())
    monkeypatch.setattr(_transport, "_opener", no_proxy)
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    chat_turn()
    deadline = time.monotonic() + 5
    while not no_outside_network and time.monotonic() < deadline:
        time.sleep(0.01)
    assert no_outside_network
    assert not any(host in ("localhost", "127.0.0.1", "::1") for host in no_outside_network)
    no_outside_network.clear()
    assert emet_sdk.flush(5)
    assert [r["status"] for r in results] != ["sent"]


def test_a_reset_with_a_busy_worker_fails_and_still_clears_the_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, gate = threading.Event(), threading.Event()

    def held_post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> Reply:
        entered.set()
        gate.wait(5)
        return Reply(202, {}, json.dumps({"trace": "t", "conversation": "c", "accepted": 2, "gaps": {}}).encode())

    monkeypatch.setattr(_transport, "urllib_post", held_post)
    emet_sdk.configure()
    chat_turn()
    assert entered.wait(5)
    try:
        with pytest.raises(pytest.fail.Exception, match="still busy"):
            reset_globals(timeout=0.05)
        assert _configure._worker is None
    finally:
        gate.set()


def test_dry_run_opens_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("dry run opened a connection")

    monkeypatch.setattr("socket.socket.connect", refuse)
    monkeypatch.setattr("socket.create_connection", refuse)
    results: list[DeliveryResult] = []
    emet_sdk.configure(dry_run=True, on_delivery=results.append)
    chat_turn()
    assert emet_sdk.flush(5)
    assert [r["status"] for r in results] == ["dry_run"]


def test_the_delivery_result_counts_what_each_rule_masked(posts: list[dict[str, Any]]) -> None:
    results: list[DeliveryResult] = []
    redaction = emet_sdk.Redaction(terms={"acme": ["Acme"]}, pii=["email"], key=MASKING_KEY)
    emet_sdk.configure(redaction=redaction, on_delivery=results.append)
    chat_turn("Acme and Acme again, write to ada@acme.example")
    assert emet_sdk.flush(5)
    [result] = results
    assert result["masking"]["term"] >= 2
    assert result["masking"]["email"] >= 1


def test_without_redaction_the_delivery_result_counts_nothing(posts: list[dict[str, Any]]) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    chat_turn()
    assert emet_sdk.flush(5)
    assert results[0]["masking"] == {}


def test_report_in_a_dry_run_never_asks_emet(emet: dict[str, Any]) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(dry_run=True, on_delivery=results.append)
    chat_turn()
    assert emet_sdk.flush(5)
    result = emet_sdk.report(results[0]["trace_id"], timeout=0)
    assert (result.status, result.reason, emet["reads"]) == ("not_sent", "dry_run", [])


def test_a_dry_run_without_a_key_still_hashes_masked_ids_with_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMET_APPLICATION_KEY")
    payloads: list[dict[str, Any]] = []
    emet_sdk.configure(dry_run=True, redaction=emet_sdk.Redaction(pii=["email"]), on_payload=payloads.append)
    tracer = trace.get_tracer("test")
    with emet_sdk.turn("team", "ada@acme.example"), tracer.start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
    assert emet_sdk.flush(5)
    digest = payloads[0]["conversation_id"].rsplit(":", 1)[1]
    unkeyed = hmac.new(b"", b"ada@acme.example", hashlib.sha256).hexdigest()[:16]
    assert digest != unkeyed


def test_a_failing_on_payload_logs_only_its_type(posts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture) -> None:
    def fail(payload: dict[str, Any]) -> None:
        raise RuntimeError(json.dumps(payload))

    emet_sdk.configure(on_payload=fail)
    chat_turn("secret plan")
    assert emet_sdk.flush(5)
    assert "RuntimeError" in caplog.text
    assert "secret plan" not in caplog.text


def test_a_mask_that_breaks_the_turn_attributes_still_reports_the_delivery(posts: list[dict[str, Any]]) -> None:
    def mask(envelope: dict[str, Any]) -> dict[str, Any]:
        for span in envelope["spans"]:
            if span["kind"] == "turn":
                span["attributes"] = "gone"
        return envelope

    results: list[DeliveryResult] = []
    emet_sdk.configure(redaction=emet_sdk.Redaction(mask=mask), on_delivery=results.append)
    chat_turn()
    assert emet_sdk.flush(5)
    assert (results[0]["status"], results[0]["masking"]) == ("sent", {})


def test_secrets_are_counted_without_redaction(posts: list[dict[str, Any]]) -> None:
    results: list[DeliveryResult] = []
    emet_sdk.configure(on_delivery=results.append)
    chat_turn(f"my key is {KEY}")
    assert emet_sdk.flush(5)
    assert results[0]["masking"]["secret"] >= 1
