"""configure(): adds the Emet processor to the app's TracerProvider, never replacing it, and starts sending turns."""

from __future__ import annotations

import atexit
import copy
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable
from uuid import UUID

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from emet_sdk import _turn
from emet_sdk._delivery import DeliveryResult, Payload, captured, new_result
from emet_sdk._envelope import TurnSkipped, build_envelope, masking_counts
from emet_sdk._masking import Redaction, from_environment
from emet_sdk._processor import CapturedTurn, EmetSpanProcessor
from emet_sdk._report import ReportResult, Reports
from emet_sdk._transport import DEFAULT_ENDPOINT, ENDPOINT_VARIABLE, Sender, resolve_endpoint
from emet_sdk._turn import TurnInfo
from emet_sdk._worker import Worker

logger = logging.getLogger("emet_sdk")

KEY_VARIABLE = "EMET_APPLICATION_KEY"
NO_EVIDENCE = (
    "its conversation has no tool result or retrieved document, so Emet cannot check it. If the agent calls tools, "
    "check they emit execute_tool spans; if its context is in the prompt, send it as a retrieval span: "
    "https://github.com/FUSEis/emet-py#send-context-from-the-prompt-as-evidence"
)
OFF_MESSAGE = f"Emet is off: {KEY_VARIABLE} is not set. Create a key for your Application in Emet and set it."
DRY_RUN_MESSAGE = "Emet is in dry run: each turn is built and masked, then kept in this process. Nothing is sent."
CREATED_PROVIDER_MESSAGE = (
    "Emet created the app's TracerProvider at the first turn(), since none was set. OpenTelemetry keeps the first "
    "one: set your own before the first turn, or it is ignored and its exporters receive nothing."
)
EXIT_FLUSH_SECONDS = 5.0

_lock = threading.Lock()
_processor: EmetSpanProcessor | None = None
_tracer_provider: trace.TracerProvider | None = None
_worker: Worker | None = None
_reports: Reports | None = None
_dry_run = False
_said_off = False
_said_bad_endpoint = False
_said_bad_provider = False


class _Pipeline:
    def __init__(
        self,
        sender: Sender,
        reports: Reports,
        endpoint: str,
        key: str,
        service_name: str | None,
        on_delivery: Callable[[DeliveryResult], None] | None,
        redaction: Redaction | None = None,
        on_payload: Callable[[Payload], None] | None = None,
        dry_run: bool = False,
    ) -> None:
        self._sender = sender
        self._reports = reports
        self._endpoint = endpoint
        self._redaction = redaction
        masking_key = redaction.key.decode("utf-8", "replace") if redaction is not None and redaction.key else ""
        # A dry run without a key still hashes masked ids with a secret, so a saved payload cannot be reversed
        app_secret = key or (secrets.token_urlsafe(32) if dry_run else "")
        self._secrets = tuple(secret for secret in (app_secret, masking_key) if secret)
        self._service_name = service_name
        self._on_delivery = on_delivery
        self._on_payload = on_payload
        self._dry_run = dry_run
        self._last_outcome: tuple[object, ...] | None = None

    def handle(self, turn: CapturedTurn) -> DeliveryResult:
        result: DeliveryResult | None = None
        try:
            result = self._send(turn)
            return result
        finally:
            # Also when sending raised, so report() is not left waiting for this turn
            self._reports.record(turn.info.id, result)

    def _send(self, turn: CapturedTurn) -> DeliveryResult:
        try:
            envelope = build_envelope(turn, self._secrets, self._redaction, self._service_name)
        except TurnSkipped as skipped:
            return new_result("skipped", skipped.reason)
        if self._redaction is not None and self._redaction.mask is not None:
            try:
                masked = self._redaction.mask(envelope)
            except Exception as error:  # noqa: BLE001  (never send the unmasked turn)
                logger.warning("Emet's mask function raised %s; the turn was not sent", type(error).__name__)
                return new_result("skipped", "mask_failed")
            if (
                not isinstance(masked, dict)  # pyright: ignore[reportUnnecessaryIsInstance]
                or not isinstance(masked.get("spans"), list)
                or not set(envelope) <= set(masked)  # pyright: ignore[reportUnknownArgumentType]
            ):
                logger.warning("Emet's mask function did not return the envelope; the turn was not sent")
                return new_result("skipped", "mask_failed")
            envelope = masked
        if self._on_payload is not None:
            try:
                self._on_payload(copy.deepcopy(envelope))
            except Exception as error:  # noqa: BLE001  (its message may quote the payload)
                logger.warning("Emet's on_payload callback raised %s", type(error).__name__)
        result = (
            new_result("dry_run", "dry_run", envelope["trace_id"]) if self._dry_run else self._sender.send(envelope)
        )
        result["masking"] = masking_counts(envelope)
        return result

    def deliver(self, result: DeliveryResult) -> None:
        outcome = (
            result["status"],
            result["reason"],
            result["code"],
            result["unattributed"],
            result["late"] or result["late_after_retry"],
            json.dumps(result["gaps"], sort_keys=True),
            result["no_evidence"],
        )
        if outcome != self._last_outcome:
            self._last_outcome = outcome
            self._log(result)
        if self._on_delivery is not None:
            try:
                self._on_delivery(result)
            except Exception:
                logger.exception("Emet's on_delivery callback failed")

    def _log(self, result: DeliveryResult) -> None:
        trace_id, reason = result["trace_id"], result["reason"]
        if result["status"] == "dry_run":
            logger.info("Emet built turn %s and did not send it: dry run", trace_id)
        elif result["status"] == "skipped":
            logger.warning("Emet skipped a turn: %s", reason)
        elif result["status"] == "stopped":
            detail = f"{reason} ({result['code']})" if result["code"] else reason
            logger.warning("Emet stopped sending turn %s: %s", trace_id, detail)
        elif captured(result) and not result["no_evidence"]:
            logger.info("Emet captured turn %s. It shows under AI usage: %s/ai-usage", trace_id, self._endpoint)
        else:
            problems = [
                *(["tenant_ref matched no Team"] if result["unattributed"] else []),
                *(["it arrived after the trace closed"] if result["late"] or result["late_after_retry"] else []),
                *(f"{key}: {', '.join(names)}" for key, names in result["gaps"].items() if names),
                *([NO_EVIDENCE] if result["no_evidence"] else []),
            ]
            logger.warning("Emet received turn %s, but %s", trace_id, "; ".join(problems))


def _add_span_processor(
    provider: trace.TracerProvider | None = None,
) -> Callable[[EmetSpanProcessor], object] | None:
    """The add_span_processor of the given provider, or of the global one, or None, said once, when it has none."""
    global _said_bad_provider
    given = provider is not None
    if provider is None:
        provider = trace.get_tracer_provider()
    # Not an isinstance check: Logfire's provider wraps the SDK's without subclassing it
    add_span_processor = getattr(provider, "add_span_processor", None)
    if callable(add_span_processor):
        return add_span_processor
    if not _said_bad_provider:
        _said_bad_provider = True
        logger.error(
            "Emet is off: the app's tracer provider, %s, cannot take a span processor. %s",
            type(provider).__name__,
            "Pass an opentelemetry.sdk.trace.TracerProvider as tracer_provider."
            if given
            else "Set an opentelemetry.sdk.trace.TracerProvider before calling emet_sdk.configure().",
        )
    return None


def _attach(add_span_processor: Callable[[EmetSpanProcessor], object], processor: EmetSpanProcessor) -> bool:
    try:
        add_span_processor(processor)
    except Exception:
        logger.exception("Emet is off: the app's tracer provider refused its span processor")
        return False
    return True


class _AtFirstTurn:
    """Adds the processor to the global provider when the first turn opens, for a configure() that ran before the
    app set its provider. Creates an SDK provider only when the app still has none by then."""

    def __init__(self, processor: EmetSpanProcessor) -> None:
        self._processor = processor
        self._done = False
        self._reset()
        if hasattr(os, "register_at_fork"):  # not on Windows
            os.register_at_fork(after_in_child=self._reset)

    def _reset(self) -> None:
        # A forked child may inherit the lock held by a parent thread
        self._lock = threading.Lock()

    def turn_opened(self, info: TurnInfo) -> None:
        if not self._done:
            # Turns opened meanwhile wait here, so none starts its spans before the processor is on
            with self._lock:
                if not self._done:
                    try:
                        self._attach()
                    finally:
                        self._done = True
        # Also when it could not attach: the turn is then reported as skipped, with no spans
        self._processor.turn_opened(info)

    def turn_closed(self, info: TurnInfo) -> None:
        self._processor.turn_closed(info)

    def _attach(self) -> None:
        try:
            if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
                trace.set_tracer_provider(TracerProvider())
                logger.info(CREATED_PROVIDER_MESSAGE)
            # Read back by the helper: another thread may have set the provider first
            add_span_processor = _add_span_processor()
            if add_span_processor is not None:
                _attach(add_span_processor, self._processor)
        except Exception:  # never raise into the app
            logger.exception("Emet is off: it could not join the app's tracer provider")


def configure(
    *,
    service_name: str | None = None,
    on_delivery: Callable[[DeliveryResult], None] | None = None,
    endpoint: str | None = None,
    redaction: Redaction | None = None,
    on_payload: Callable[[Payload], None] | None = None,
    dry_run: bool = False,
    tracer_provider: trace.TracerProvider | None = None,
) -> None:
    """Adds Emet to the global TracerProvider, creating an SDK provider when the app has none.

    Reads the key from EMET_APPLICATION_KEY; without it, logs that Emet is off and only keeps tracer_provider for
    tool_call(). Call it after
    the app's own tracing setup, such as logfire.configure(). Called before it, Emet joins the provider the app has
    set by the first turn(), and creates one only when there is still none; a span started before that turn is not
    recorded. An app that already exports elsewhere keeps doing so, with the same sampling. Calling it again does
    nothing.

    service_name names the app in Emet. on_delivery receives each turn's delivery result on Emet's own thread.
    endpoint is for testing against Emet on this machine; without it, EMET_ENDPOINT is used, then production.
    redaction masks what leaves the process, on top of the secret redaction every turn gets; the EMET_HIDE_*
    variables can add hiding to it. A turn its mask function fails on is skipped, never sent unmasked.
    on_payload receives a copy of each turn after every masking rule, before it is split into batches and sent.
    dry_run builds and masks each turn but never sends it, and needs no key.
    tracer_provider is for an app that keeps its provider out of the global slot: Emet joins that provider at once,
    tool_call() records on it, and the global one is left alone; a later call without one keeps it. Pass the same one
    to your model client.
    """
    global _processor, _worker, _reports, _dry_run, _tracer_provider
    global _said_off, _said_bad_endpoint, _said_bad_provider
    if isinstance(tracer_provider, trace.ProxyTracerProvider):
        tracer_provider = None
    # An explicit bad endpoint raises here, before anything is installed
    origin, source = resolve_endpoint(endpoint, None) if endpoint is not None else (DEFAULT_ENDPOINT, "")
    with _lock:
        if _processor is not None:
            return
        if tracer_provider is not None:
            _tracer_provider = tracer_provider
        try:
            redaction = from_environment(redaction)
        except ValueError as error:
            logger.error("Emet is off: %s", error)
            return
        if endpoint is None:
            try:
                origin, source = resolve_endpoint(None, os.environ.get(ENDPOINT_VARIABLE))
            except ValueError:
                # The value is not logged: a URL can carry credentials
                if not _said_bad_endpoint:
                    _said_bad_endpoint = True
                    logger.error(
                        "Emet is off: %s is not https://app.emet.so or a localhost address. "
                        "Unset it, or set it to your local Emet, such as http://localhost:8000.",
                        ENDPOINT_VARIABLE,
                    )
                return
        key = os.environ.get(KEY_VARIABLE, "").strip()
        if not key and not dry_run:
            if not _said_off:
                _said_off = True
                logger.warning(OFF_MESSAGE)
            return
        # No provider yet: the app may still set its own, so Emet joins at the first turn
        deferred = tracer_provider is None and isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
        add_span_processor = None if deferred else _add_span_processor(tracer_provider)
        if not deferred and add_span_processor is None:
            return
        reports = Reports(origin, key)
        pipeline = _Pipeline(
            Sender(origin, key), reports, origin, key, service_name, on_delivery, redaction, on_payload, dry_run
        )
        worker = Worker(pipeline.handle, pipeline.deliver)

        def submit(turn: CapturedTurn) -> None:
            dropped = worker.submit(turn)
            if dropped:
                # On record, so report() does not wait for a turn that will never be sent
                reports.record(turn.info.id, new_result("skipped", dropped))

        processor = EmetSpanProcessor(submit)
        if add_span_processor is None:
            _turn._listeners.append(_AtFirstTurn(processor))  # pyright: ignore[reportPrivateUsage]
        elif _attach(add_span_processor, processor):
            _turn._listeners.append(processor)  # pyright: ignore[reportPrivateUsage]
        else:
            return
        _processor, _worker, _reports, _dry_run = processor, worker, reports, dry_run
        if dry_run:
            logger.warning(DRY_RUN_MESSAGE)
        elif origin != DEFAULT_ENDPOINT:
            # A local endpoint left in a deployed app would lose every turn as unreachable
            logger.warning(
                "Emet sends turns to %s, not production (set by %s). Remove it to send to production.", origin, source
            )
        atexit.register(flush, EXIT_FLUSH_SECONDS)


def flush(timeout: float = 10.0) -> bool:
    """Waits until every finished turn has been sent. Returns False when the timeout ran out first.

    Call it before a short-lived process exits; Emet also flushes for up to 5 seconds at exit. A turn whose
    turn() block or spans are still open is not finished yet.
    """
    worker = _worker
    return True if worker is None else worker.flush(timeout)


def report(turn: TurnInfo | str | UUID, *, timeout: float) -> ReportResult:
    """Waits up to timeout seconds for Emet's report on a turn and returns it, or the reason there is none.

    turn is what the turn() block gave (`with emet_sdk.turn(...) as sent`), asked after the block has closed, or
    the trace id from a delivery result. Emet says when to ask again while it is still checking. A timeout of 0
    never waits: it asks once about a trace id, and answers not_ready for a turn that is still being sent. No
    request starts once the timeout has passed; one started with under a second left gets one second. Never
    raises: a network or server error is a result too. Check result.flagged, and read result.document for the
    answer and its claims. Call areport() from async code, since this one blocks.
    """
    try:
        reports = _readable()
        return reports if isinstance(reports, ReportResult) else reports.read(turn, timeout)
    except Exception:  # never raise into the app
        logger.exception("Emet failed to read a report")
        return ReportResult("unavailable", "sdk_error")


async def areport(turn: TurnInfo | str | UUID, *, timeout: float) -> ReportResult:
    """report() for async code: the same result, without blocking the event loop."""
    try:
        reports = _readable()
        return reports if isinstance(reports, ReportResult) else await reports.aread(turn, timeout)
    except Exception:  # never raise into the app
        logger.exception("Emet failed to read a report")
        return ReportResult("unavailable", "sdk_error")


def _readable() -> Reports | ReportResult:
    reports, worker = _reports, _worker
    if reports is None or worker is None:
        return ReportResult("not_sent", "emet_off")
    if _dry_run:
        return ReportResult("not_sent", "dry_run")
    if worker.on_own_thread():
        # Called from on_delivery: waiting here would hold up every turn still to be sent
        return ReportResult("unavailable", "sdk_thread")
    return reports
