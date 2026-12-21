from __future__ import annotations

import socket
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

NetworkRefused: type[Exception] = import_module("conftest").NetworkRefused
ROOT = Path(__file__).resolve().parents[1]
OUTSIDE = "192.0.2.1"  # reserved for documentation, never routed


def test_every_way_to_reach_another_machine_is_refused(no_outside_network: list[str]) -> None:
    calls: list[Callable[[socket.socket], Any]] = [
        lambda s: s.connect((OUTSIDE, 9)),
        lambda s: s.connect_ex((OUTSIDE, 9)),
        lambda s: s.sendto(b"x", (OUTSIDE, 9)),
        lambda s: s.sendto(b"x", 0, (OUTSIDE, 9)),
        lambda s: s.sendmsg([b"x"], [], 0, (OUTSIDE, 9)),
        lambda s: socket.getaddrinfo(OUTSIDE, 9),
        lambda s: socket.gethostbyname(OUTSIDE),
        lambda s: socket.gethostbyname_ex(OUTSIDE),
        lambda s: socket.gethostbyaddr(OUTSIDE),
        lambda s: socket.getnameinfo((OUTSIDE, 9), 0),
    ]
    for call in calls:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, pytest.raises(NetworkRefused):
            call(sock)
    assert no_outside_network == [OUTSIDE] * len(calls)
    no_outside_network.clear()


def test_this_machine_stays_reachable() -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
    ):
        receiver.bind(("127.0.0.1", 0))
        address = receiver.getsockname()
        sender.sendto(b"a", address)
        sender.sendmsg([b"b"], [], 0, address)
        assert receiver.recv(10) == b"a"
        assert receiver.recv(10) == b"b"
    assert socket.gethostbyname("localhost")
    assert socket.getnameinfo(("127.0.0.1", 9), socket.NI_NUMERICHOST | socket.NI_NUMERICSERV) == ("127.0.0.1", "9")


GAP = """
import socket
from conftest import *  # the guard, as in the repo

def pytest_runtest_logfinish(nodeid, location):
    # Between one test's teardown and the next test's setup, where a thread can land
    if nodeid.endswith("test_one"):
        try:
            socket.gethostbyname("192.0.2.1")
        except NetworkRefused:
            pass
"""


def test_a_refusal_between_two_tests_is_still_reported(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    pytester.makeconftest((ROOT / "conftest.py").read_text() + GAP.split("\n", 3)[3])
    pytester.makepyfile(test_gap="def test_one(): pass\n\ndef test_two(): pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.stdout.fnmatch_lines(["*tried to reach outside this machine: *192.0.2.1*"])
    assert result.ret != 0


def test_a_refusal_after_the_last_test_fails_the_session(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    pytester.makeconftest((ROOT / "conftest.py").read_text() + GAP.split("\n", 3)[3])
    pytester.makepyfile(test_gap="def test_one(): pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.stdout.fnmatch_lines(["*after its test ended: *192.0.2.1*"])
    assert result.ret != 0


def test_the_guard_covers_any_test_folder(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    pytester.makeconftest((ROOT / "conftest.py").read_text())
    pytester.mkdir("elsewhere")
    pytester.makepyfile(
        **{"elsewhere/test_out": f"import socket\n\ndef test_out():\n    socket.gethostbyname({OUTSIDE!r})\n"}
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "elsewhere")
    result.stdout.fnmatch_lines(["*NetworkRefused*"])
    assert result.ret != 0


QUEUED = """
import json
import threading

import emet_sdk
from emet_sdk import _transport
from emet_sdk._transport import Reply
from tests.test_configure import chat_turn, fresh_globals  # noqa: F401

sent = []


def test_one_leaves_a_turn_in_flight(monkeypatch):
    entered, gate = threading.Event(), threading.Event()

    def slow_post(url, headers, body, timeout):
        entered.set()
        gate.wait(5)
        sent.append(body)
        return Reply(202, {}, json.dumps({"trace": "t", "conversation": "c", "accepted": 2, "gaps": {}}).encode())

    monkeypatch.setattr(_transport, "urllib_post", slow_post)
    emet_sdk.configure()
    chat_turn()
    assert entered.wait(5)
    threading.Timer(0.2, gate.set).start()
"""

BOUNDARY = """
def pytest_runtest_logfinish(nodeid, location):
    # After the test's teardown, before anything else could flush
    import test_queued

    open("sent_at_the_boundary", "w").write(str(len(test_queued.sent)))
"""


def test_the_fixture_sends_a_queued_turn_at_the_end_of_a_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makeconftest((ROOT / "conftest.py").read_text() + BOUNDARY)
    pytester.makepyfile(test_queued=QUEUED)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)
    assert (pytester.path / "sent_at_the_boundary").read_text() == "1"
