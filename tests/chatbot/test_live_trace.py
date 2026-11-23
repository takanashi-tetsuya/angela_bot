"""Offline contract tests for the optional conversation trace.

These never start a bot, open a display, or send a model request.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

from services.core.chatbot.trace import live
from services.core.chatbot.trace import launcher


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_disabled_trace_does_not_write(tmp_path: Path) -> None:
    with patch.object(live, "_recorder", None):
        with live.turn(platform="test", conversation_key="private", text="question") as turn_id:
            assert turn_id is None
            live.emit("model_request", "would have sent", data={"request": "secret"})
    assert list(tmp_path.iterdir()) == []


def test_concurrent_turns_keep_distinct_paths_and_monotonic_sequence(tmp_path: Path) -> None:
    path = tmp_path / "private" / "trace.jsonl"
    recorder = live.LiveTraceRecorder(path)

    def run(index: int) -> None:
        with live.turn(platform="test", conversation_key=f"user-{index}", text=f"q-{index}"):
            for number in range(50):
                live.emit("route", f"step-{number}", data={"worker": index})

    try:
        with patch.object(live, "_recorder", recorder):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(run, [0, 1]))
    finally:
        recorder.close()

    rows = _read(path)
    assert len(rows) == 104
    assert [row["sequence"] for row in rows] == list(range(1, 105))
    turns = [row for row in rows if row["kind"] == "turn" and row["status"] == "started"]
    assert len(turns) == 2
    assert len({row["turn_id"] for row in turns}) == 2
    for index in (0, 1):
        beginning = next(row for row in turns if row["data"]["conversation_key"] == f"user-{index}")
        own = [row for row in rows if row["turn_id"] == beginning["turn_id"]]
        assert len(own) == 52
        assert [row["data"]["worker"] for row in own if row["kind"] == "route"] == [index] * 50
        assert all(row["elapsed_seconds"] is not None for row in own)


def test_turn_preserves_each_debounced_message_in_order(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    recorder = live.LiveTraceRecorder(path)
    try:
        with patch.object(live, "_recorder", recorder):
            with live.turn(
                platform="test", conversation_key="same-user",
                text="第一則\n第二則", messages=["第一則", "第二則"],
            ):
                live.emit("route", "已開始檢索")
    finally:
        recorder.close()
    rows = _read(path)
    assert rows[0]["data"]["messages"] == ["第一則", "第二則"]
    assert len({row["turn_id"] for row in rows}) == 1


def test_secrets_are_redacted_but_nonsecret_payload_is_visible(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    recorder = live.LiveTraceRecorder(path)
    try:
        recorder.write(
            "model_request",
            "send",
            data={
                "headers": {
                    "Authorization": "Bearer redacted-token",
                    "Proxy-Authorization": "Bearer proxy-hidden",
                    "x-api-key": "header-hidden",
                    "Cookie": "session=hidden",
                },
                "api_key": "plain-hidden",
                "nested": [{"access_token": "another-hidden", "text": "normal question"}],
                "request": "Bearer embedded-token and sk-abcdefghijklmnop",
            },
        )
    finally:
        recorder.close()
    raw = path.read_text(encoding="utf-8")
    for secret in ("redacted-token", "proxy-hidden", "header-hidden", "session=hidden", "plain-hidden", "another-hidden", "embedded-token", "sk-abcdefghijklmnop"):
        assert secret not in raw
    row = _read(path)[0]
    assert row["data"]["nested"][0]["text"] == "normal question"
    assert row["data"]["headers"]["Authorization"] == "[REDACTED]"
    assert row["data"]["headers"]["Proxy-Authorization"] == "[REDACTED]"
    assert row["data"]["headers"]["x-api-key"] == "[REDACTED]"
    assert row["data"]["headers"]["Cookie"] == "[REDACTED]"


def test_trace_directly_under_shared_tmp_tolerates_parent_chmod_denial() -> None:
    path = Path("/tmp") / f"aevnema-trace-test-{uuid4().hex}.jsonl"
    try:
        with patch.object(live.os, "chmod", side_effect=PermissionError("shared parent")):
            recorder = live.LiveTraceRecorder(path)
        try:
            recorder.write("system", "started")
        finally:
            recorder.close()
        assert _read(path)[0]["label"] == "started"
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        path.unlink(missing_ok=True)


def test_trace_write_failure_does_not_change_conversation(tmp_path: Path) -> None:
    class FailedStream:
        def write(self, _value: str) -> None:
            raise OSError("disk unavailable")

        def close(self) -> None:
            pass

    recorder = live.LiveTraceRecorder(tmp_path / "trace.jsonl")
    recorder._stream.close()
    recorder._stream = FailedStream()
    with patch.object(live, "_recorder", recorder):
        with live.turn(platform="test", conversation_key="user", text="hello"):
            live.emit("route", "continue", data={"step": 1})
    assert "OSError" in recorder.error


def test_viewer_combines_send_and_return_without_reordering_other_hops() -> None:
    # The event aggregator is pure; a tiny wx stub avoids requiring a display
    # or native wxPython in the headless test environment.
    wx_stub = ModuleType("wx")
    wx_stub.Frame = object
    with patch.dict(sys.modules, {"wx": wx_stub}):
        viewer = importlib.import_module("services.core.chatbot.trace.viewer")
    records = [
        {"sequence": 1, "kind": "model_request", "label": "send A", "call_id": "a", "status": "waiting", "data": {"request": "A"}},
        {"sequence": 2, "kind": "route", "label": "other branch", "call_id": "", "status": "info"},
        {"sequence": 3, "kind": "model_request", "label": "send B", "call_id": "b", "status": "waiting", "data": {"request": "B"}},
        {"sequence": 4, "kind": "model_response", "label": "return B", "call_id": "b", "status": "completed", "data": {"response": "B done"}},
        {"sequence": 5, "kind": "model_error", "label": "fail A", "call_id": "a", "status": "error", "data": {"error": "timeout"}},
    ]
    rows = viewer._display_events(records)
    assert [row["sequence"] for row in rows] == [1, 2, 3]
    assert rows[0]["status"] == "error"
    assert rows[0]["reply"] == {"error": "timeout"}
    assert rows[2]["status"] == "completed"
    assert rows[2]["reply"] == {"response": "B done"}
    assert rows[1]["label"] == "other branch"


def test_private_trace_file_permissions(tmp_path: Path) -> None:
    path = tmp_path / "run" / "trace.jsonl"
    recorder = live.LiveTraceRecorder(path)
    recorder.close()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_launcher_starts_independent_wx_viewer(tmp_path: Path, monkeypatch) -> None:
    class Check:
        returncode = 0
        stderr = ""

    started = []
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(launcher.subprocess, "run", lambda *_args, **_kwargs: Check())
    monkeypatch.setattr(
        launcher.subprocess, "Popen",
        lambda command, **kwargs: started.append((command, kwargs)),
    )
    try:
        with patch.object(live, "_recorder", None):
            path = launcher.start_live_trace(tmp_path)
            assert path.exists()
            assert started[0][0][1:3] == ["-m", "services.core.chatbot.trace.viewer"]
            assert started[0][0][3] == str(path)
            assert started[0][1]["start_new_session"] is True
            assert _read(path)[0]["kind"] == "system"
            live._recorder.close()
    finally:
        live._recorder = None


def test_wx_check_failure_keeps_trace_log_and_does_not_start_viewer(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")

    def unavailable(*_args, **_kwargs):
        raise OSError("not installed")

    monkeypatch.setattr(launcher.subprocess, "run", unavailable)
    started = []
    monkeypatch.setattr(
        launcher.subprocess, "Popen",
        lambda *_args, **_kwargs: started.append(True),
    )
    try:
        with patch.object(live, "_recorder", None):
            path = launcher.start_live_trace(tmp_path)
            assert path.exists()
            assert not started
            live._recorder.close()
    finally:
        live._recorder = None
