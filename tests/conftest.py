from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Tracer

from emet_sdk import _turn
from emet_sdk._processor import CapturedTurn, EmetSpanProcessor


class NetworkRefused(Exception):
    """Raised when code under test tries to reach a host that is not this machine."""


_refused: list[str] = []
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _is_local(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str) or host in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _refuse(host: Any) -> None:
    _refused.append(str(host))
    raise NetworkRefused(f"a test reached for {host}; tests may only use this machine")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    if isinstance(address, tuple) and not _is_local(address[0]):  # pyright: ignore[reportUnknownArgumentType]
        _refuse(address[0])  # pyright: ignore[reportUnknownArgumentType]
    return _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    if isinstance(address, tuple) and not _is_local(address[0]):  # pyright: ignore[reportUnknownArgumentType]
        _refuse(address[0])  # pyright: ignore[reportUnknownArgumentType]
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    if not _is_local(host):
        _refuse(host)
    return _real_getaddrinfo(host, *args, **kwargs)


def pytest_configure(config: pytest.Config) -> None:
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = _guarded_getaddrinfo


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _refused and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(f"\nA thread reached outside this machine after its test ended: {sorted(set(_refused))}")


@pytest.fixture(autouse=True)
def no_outside_network() -> Iterator[list[str]]:
    """Fails a test, or its leftover thread, that tries to reach another machine, unless the test clears the list."""
    _refused.clear()
    yield _refused
    attempts = sorted(set(_refused))
    _refused.clear()
    if attempts:
        pytest.fail(f"tried to reach outside this machine: {attempts}", pytrace=False)


@dataclass
class Harness:
    """A local TracerProvider with the Emet processor next to another exporter, as in an app that already exports."""

    provider: TracerProvider
    tracer: Tracer
    processor: EmetSpanProcessor
    other_exporter: InMemorySpanExporter
    turns: list[CapturedTurn] = field(default_factory=lambda: [])


@pytest.fixture
def harness() -> Iterator[Harness]:
    turns: list[CapturedTurn] = []
    processor = EmetSpanProcessor(turns.append)
    other = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(processor)
    provider.add_span_processor(SimpleSpanProcessor(other))
    _turn._listeners.append(processor)
    try:
        yield Harness(provider, provider.get_tracer("test"), processor, other, turns)
    finally:
        _turn._listeners.remove(processor)
        provider.shutdown()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--update-fixtures", action="store_true", help="Rewrite the expected envelopes from the code")
