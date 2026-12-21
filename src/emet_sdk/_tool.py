"""tool_call(): records a tool your own code runs, so Emet can check answers against its result."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, Tracer

from emet_sdk import _configure
from emet_sdk._redact import NESTED_TOO_DEEP
from emet_sdk._version import VERSION

TRACER_NAME = "emet_sdk"


class ToolCall:
    """The tool call a tool_call() block records. Give it the tool's output with result()."""

    def __init__(self, span: Span) -> None:
        self._span = span

    def result(self, value: Any) -> None:
        """Records what the tool returned: a string as is, anything else as JSON."""
        self._span.set_attribute("gen_ai.tool.call.result", as_text(value))


def tracer() -> Tracer:
    provider = _configure._tracer_provider  # pyright: ignore[reportPrivateUsage]
    return trace.get_tracer(TRACER_NAME, VERSION, tracer_provider=provider)


class tool_call:
    """Records one call of a tool your own code runs, inside turn(). Pass the model's tool call id as call_id so
    Emet can pair the call with the model's request for it. An exception marks the call failed and is re-raised."""

    def __init__(self, name: str, arguments: Any = None, *, call_id: str | None = None) -> None:
        attributes: dict[str, str] = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}
        if arguments is not None:
            attributes["gen_ai.tool.call.arguments"] = as_text(arguments)
        if call_id:
            attributes["gen_ai.tool.call.id"] = call_id
        self._span_block: AbstractContextManager[Span] = tracer().start_as_current_span(
            f"execute_tool {name}", attributes=attributes
        )

    def __enter__(self) -> ToolCall:
        return ToolCall(self._span_block.__enter__())

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._span_block.__exit__(exc_type, exc, traceback)


def as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except RecursionError:
        return NESTED_TOO_DEEP
