"""Read one public HTTPS page as plain text. Page content is untrusted data."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import httpx
from lxml import html

from .websearch import public_url

MAX_PAGE_BYTES = 1024 * 1024
MAX_PAGE_CHARS = 10_000
_TIMEOUT = 12.0


def page_url(value: str) -> str | None:
    if not public_url(value):
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.port not in (None, 443):
        return None
    return value


async def _resolves_public(host: str) -> bool:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses)


def extract_page(body: bytes, media_type: str, charset: str | None, *, offset: int = 0) -> dict:
    if media_type == "text/plain":
        title, text = "", body.decode(charset or "utf-8", errors="replace")
    elif media_type in {"text/html", "application/xhtml+xml"}:
        parser = html.HTMLParser(encoding=charset, no_network=True, remove_comments=True, huge_tree=False)
        tree = html.fromstring(body, parser=parser)
        title = " ".join(tree.xpath("//title/text()"))
        sections = tree.xpath("//main | //article | //*[@role='main'] | //body")
        section = next((part for part in sections if part.tag != "body"), sections[0] if sections else tree)
        for node in section.xpath(".//script | .//style | .//noscript | .//nav | .//aside | .//form | .//svg | .//footer"):
            node.drop_tree()
        for node in section.iter("h1", "h2", "h3", "h4", "p", "li", "pre", "br", "tr"):
            node.tail = "\n" + (node.tail or "")
        text = section.text_content()
    else:
        raise ValueError(f"unsupported content type {media_type}")
    text = "\n".join(line for raw in text.splitlines() if (line := " ".join(raw.split())))
    if not text:
        raise ValueError("no readable text on the page")
    if offset >= len(text):
        raise ValueError("offset is past the end of the page")
    chunk = text[offset : offset + MAX_PAGE_CHARS]
    truncated = offset + len(chunk) < len(text)
    return {"title": " ".join(title.split())[:160], "text": chunk,
            "next_offset": offset + len(chunk) if truncated else None}


async def read_page(url: str, offset: int = 0, *, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    if not page_url(url) or not 0 <= offset <= MAX_PAGE_BYTES:
        raise ValueError("expected a public https URL")
    host = urlsplit(url).hostname or ""
    if transport is None and not await _resolves_public(host):
        raise ValueError("the host does not resolve to a public address")
    async with httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=_TIMEOUT,
                                 headers={"User-Agent": "Angela/2.0 (page reader)",
                                          "Accept": "text/html, text/plain"}) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            data = bytearray()
            async for chunk in response.aiter_bytes(16384):
                data.extend(chunk)
                if len(data) > MAX_PAGE_BYTES:
                    raise ValueError("page is too large")
            content_type = response.headers.get("Content-Type", "")
    media_type = content_type.split(";")[0].strip().lower()
    match = re.search(r"charset=([\w-]+)", content_type, re.I)
    return {"url": url, **extract_page(bytes(data), media_type, match.group(1) if match else None, offset=offset)}
