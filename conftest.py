from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from typing import Any

import pytest

pytest_plugins = ["pytester"]


class NetworkRefused(Exception):
    """Raised when code under test tries to reach a host that is not this machine."""


_refused: list[str] = []
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_sendto = socket.socket.sendto
_real_sendmsg = socket.socket.sendmsg
_real_getaddrinfo = socket.getaddrinfo
_real_gethostbyname = socket.gethostbyname
_real_gethostbyname_ex = socket.gethostbyname_ex
_real_gethostbyaddr = socket.gethostbyaddr
_real_getnameinfo = socket.getnameinfo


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


def _check_address(address: Any) -> None:
    if isinstance(address, tuple) and not _is_local(address[0]):  # pyright: ignore[reportUnknownArgumentType]
        _refuse(address[0])  # pyright: ignore[reportUnknownArgumentType]


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _check_address(address)
    return _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _check_address(address)
    return _real_connect_ex(self, address)


def _guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
    _check_address(args[-1] if args else None)
    return _real_sendto(self, data, *args)


def _guarded_sendmsg(self: socket.socket, buffers: Any, *args: Any) -> int:
    _check_address(args[2] if len(args) == 3 else None)
    return _real_sendmsg(self, buffers, *args)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    if not _is_local(host):
        _refuse(host)
    return _real_getaddrinfo(host, *args, **kwargs)


def _guarded_gethostbyname(host: Any) -> str:
    if not _is_local(host):
        _refuse(host)
    return _real_gethostbyname(host)


def _guarded_gethostbyname_ex(host: Any) -> Any:
    if not _is_local(host):
        _refuse(host)
    return _real_gethostbyname_ex(host)


def _guarded_gethostbyaddr(host: Any) -> Any:
    if not _is_local(host):
        _refuse(host)
    return _real_gethostbyaddr(host)


def _guarded_getnameinfo(sockaddr: Any, flags: int) -> Any:
    _check_address(sockaddr)
    return _real_getnameinfo(sockaddr, flags)


def pytest_configure(config: pytest.Config) -> None:
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
    socket.socket.sendto = _guarded_sendto  # type: ignore[method-assign]
    socket.socket.sendmsg = _guarded_sendmsg  # type: ignore[method-assign]
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname
    socket.gethostbyname_ex = _guarded_gethostbyname_ex
    socket.gethostbyaddr = _guarded_gethostbyaddr
    socket.getnameinfo = _guarded_getnameinfo


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _refused and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(f"\nA thread reached outside this machine after its test ended: {sorted(set(_refused))}")


@pytest.fixture(autouse=True)
def no_outside_network() -> Iterator[list[str]]:
    """Fails a test, or its leftover thread, that tries to reach another machine, unless the test clears the list."""
    yield _refused
    attempts = _refused[:]
    del _refused[: len(attempts)]  # keeps what a thread adds meanwhile for the next test or the session end
    if attempts:
        pytest.fail(f"tried to reach outside this machine: {sorted(set(attempts))}", pytrace=False)
