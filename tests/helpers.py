from __future__ import annotations

from angela.app import App, build
from angela.config import Config

from .conftest import FakeLLM, FakeMemory


def build_app(config: Config, llm: FakeLLM, memory: FakeMemory | None = None) -> App:
    return build(config, memory=memory or FakeMemory(), llm=llm)  # type: ignore[arg-type]


def live_context(request: dict) -> str:
    """Read only the fresh context, never match a quote in the conversation itself."""
    latest = next(m for m in reversed(request["messages"]) if m["role"] == "user")
    content = latest["content"]
    text = content[0]["text"] if isinstance(content, list) else content
    data, marker, _ = text.partition("\n</context>\n\n")
    assert marker and data.startswith("<context>\n")
    return data.removeprefix("<context>\n")


def png(width: int = 4, height: int = 3) -> bytes:
    """A small but valid RGB PNG, built without Pillow."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(
        b"\x00" + bytes(value for x in range(width) for value in (x * 40 % 256, y * 60 % 256, 128))
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
