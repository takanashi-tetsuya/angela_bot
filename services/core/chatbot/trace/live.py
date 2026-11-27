"""Thread-safe event stream consumed by the optional wxPython trace window."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
from time import monotonic
from typing import Any, Iterator
from uuid import uuid4


_private_request = ContextVar("private_character_request", default=False)


def private_request() -> bool:
    return _private_request.get()


@contextmanager
def protect_character_request(enabled: bool):
    token = _private_request.set(_private_request.get() or enabled)
    try:
        yield
    finally:
        _private_request.reset(token)


_turn_id: ContextVar[str | None] = ContextVar("aevnema_trace_turn", default=None)
_bearer = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_api_token = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{12,}")


def _secret_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
    return normalized in {
        "apikey", "xapikey", "authorization", "proxyauthorization",
        "cookie", "setcookie", "accesstoken", "refreshtoken",
        "password", "secret", "credential",
    }


def _safe(value: Any, key: str = "") -> Any:
    if _secret_key(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _safe(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(v) for v in value]
    if isinstance(value, str):
        return _api_token.sub("[REDACTED]", _bearer.sub("Bearer [REDACTED]", value))
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)


class LiveTraceRecorder:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except PermissionError:
            # A private trace file can also be placed directly under /tmp by
            # tests or a diagnostic launcher; do not modify a shared parent.
            pass
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        self._stream = os.fdopen(descriptor, "w", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()
        self._sequence = 0
        self._started: dict[str, float] = {}
        self.error: str = ""

    def write(
        self,
        kind: str,
        label: str,
        *,
        status: str = "info",
        data: Any = None,
        call_id: str = "",
    ) -> None:
        turn = _turn_id.get()
        with self._lock:
            self._sequence += 1
            now = monotonic()
            row = {
                "sequence": self._sequence,
                "turn_id": turn or "",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "elapsed_seconds": (
                    round(now - self._started[turn], 6)
                    if turn in self._started else None
                ),
                "kind": kind,
                "label": label,
                "status": status,
                "call_id": call_id,
                "data": _safe(data),
            }
            try:
                self._stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                self._stream.flush()
            except OSError as error:
                # Trace failure never alters the user's chat, and is not
                # mistaken for an empty model response.
                self.error = f"{type(error).__name__}: {error}"

    def start_turn(self, turn: str) -> None:
        with self._lock:
            self._started[turn] = monotonic()

    def close(self) -> None:
        with self._lock:
            self._stream.close()


_recorder: LiveTraceRecorder | None = None


def configure(path: Path) -> LiveTraceRecorder:
    global _recorder
    if _recorder is not None:
        raise RuntimeError("live trace already configured")
    _recorder = LiveTraceRecorder(path)
    return _recorder


def active() -> bool:
    return _recorder is not None


def emit(
    kind: str,
    label: str,
    *,
    status: str = "info",
    data: Any = None,
    call_id: str = "",
) -> None:
    recorder = _recorder
    if recorder is not None:
        recorder.write(kind, label, status=status, data=None if private_request() else data, call_id=call_id)


def new_call_id() -> str:
    return uuid4().hex[:12]


@contextmanager
def turn(
    *,
    platform: str,
    conversation_key: str,
    text: str,
    messages: list[str] | None = None,
) -> Iterator[str | None]:
    recorder = _recorder
    if recorder is None:
        yield None
        return
    turn_id = uuid4().hex
    token = _turn_id.set(turn_id)
    recorder.start_turn(turn_id)
    emit(
        "turn",
        "使用者輸入",
        status="started",
        data={
            "platform": platform,
            "conversation_key": conversation_key,
            "text": text,
            "messages": list(messages) if messages is not None else [text],
        },
    )
    try:
        yield turn_id
    except BaseException as error:
        emit("turn", "本輪結束", status="error", data={"error": type(error).__name__})
        raise
    else:
        emit("turn", "本輪結束", status="completed")
    finally:
        _turn_id.reset(token)
