"""Terminal logging and optional full JSON bodies for model requests."""
from __future__ import annotations

import json
import logging
import os
import sys

import httpx

log = logging.getLogger("angela.api")
COLORS = {"DEBUG": 90, "INFO": 32, "WARNING": 33, "ERROR": 31, "CRITICAL": 35}
PRIVATE_FIELDS = {"authorization", "api_key", "api-key", "x-api-key", "access_token", "password", "client_secret"}


class ConsoleFormatter(logging.Formatter):
    def __init__(self, color: bool) -> None:
        super().__init__("%(asctime)s %(levelname)-8s %(name)s  %(message)s", datefmt="%H:%M:%S")
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        if not self.color:
            return super().format(record)
        # Other handlers must still see the original, uncolored record.
        colored = logging.makeLogRecord(record.__dict__)
        code = COLORS.get(record.levelname, 37)
        colored.levelname = f"\033[{code}m{record.levelname:<8}\033[0m"
        colored.name = f"\033[36m{record.name}\033[0m"
        return super().format(colored)


def setup(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ConsoleFormatter(sys.stderr.isatty() and "NO_COLOR" not in os.environ))
    logging.basicConfig(level=level, handlers=[handler])
    for noisy in ("httpx", "httpcore", "telegram.ext", "qdrant_client", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _redact(fields: dict) -> dict:
    return {k: "[redacted]" if k.lower() in PRIVATE_FIELDS else v for k, v in fields.items()}


def log_request(request: httpx.Request) -> None:
    """Model clients only. Never include headers, URL credentials or query parameters."""
    if not log.isEnabledFor(logging.INFO):
        return
    try:
        data = json.loads(request.content, object_hook=_redact)
    except (ValueError, httpx.RequestNotRead):
        log.warning("Could not display non-JSON request")
        return
    body = json.dumps(data, ensure_ascii=False, indent=2)
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    if len(token) >= 8:
        body = body.replace(token, "[redacted]")
    operation = request.extensions.get("angela_task", "memory")
    endpoint = next((name for name in ("chat/completions", "embeddings")
                     if request.url.path.endswith("/" + name)), "tokenize")
    log.info("%s · %s %s\n%s", operation, request.method, endpoint, body)


async def log_async_request(request: httpx.Request) -> None:
    log_request(request)
