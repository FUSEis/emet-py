from __future__ import annotations

import json
from pathlib import Path

import pytest

import emet_sdk
from emet_cli._check import _explain
from emet_cli._main import main
from emet_sdk._delivery import new_result


def test_prints_the_last_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".emet").mkdir()
    emet_sdk.write_payload_file(tmp_path / ".emet" / "last-payload.json")({"trace_id": "abc", "spans": []})
    monkeypatch.chdir(tmp_path)
    assert main(["payload"]) == 0
    assert json.loads(capsys.readouterr().out) == {"trace_id": "abc", "spans": []}


def test_says_how_to_get_a_payload_when_there_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["payload"]) == 1
    assert "write_payload_file" in capsys.readouterr().err


def test_an_unreadable_payload_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".emet").mkdir()
    (tmp_path / ".emet" / "last-payload.json").write_text("{not json")
    monkeypatch.chdir(tmp_path)
    assert main(["payload"]) == 1
    assert "could not be read" in capsys.readouterr().err


def test_check_last_explains_a_dry_run() -> None:
    what, fix = _explain(new_result("dry_run", trace_id="abc"), "abc")
    assert what.startswith("Not sent: dry run")
    assert "dry_run=True" in fix


def test_a_symlinked_payload_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "credentials.json"
    secret.write_text('{"token": "do-not-print"}')
    (tmp_path / ".emet").mkdir()
    (tmp_path / ".emet" / "last-payload.json").symlink_to(secret)
    monkeypatch.chdir(tmp_path)
    assert main(["payload"]) == 1
    captured = capsys.readouterr()
    assert "do-not-print" not in captured.out + captured.err
