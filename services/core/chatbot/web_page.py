"""Bounded reading of an explicitly selected public HTTPS page."""
from __future__ import annotations

import asyncio
from http.client import HTTPException
import json
import re
import signal
import ssl
import sys
from urllib.parse import quote, urlsplit

from lxml import etree, html

from services.tool_gateway.network_fetch import _PublicTLS
from .web_search import public_url

MAX_PAGE_BYTES = 512 * 1024
MAX_PAGE_CHARS = 10_000
MAX_PAGE_TEXT_BYTES = 12_000
_URL = re.compile(r"https://[^\s<>\"'「」『』]+", re.I)


def page_url(value):
    if not public_url(value):
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.port not in (None, 443):
        return None
    return value


def explicit_urls(text):
    return {value for match in _URL.finditer(text or "")
            if (value := page_url(match.group().rstrip(".,;!?。！？、，；）)")))}


def bounded_page_text(text):
    encoded = text[:MAX_PAGE_CHARS].encode("utf-8")
    return (encoded[:MAX_PAGE_TEXT_BYTES].decode("utf-8", errors="ignore"),
            len(text) > MAX_PAGE_CHARS or len(encoded) > MAX_PAGE_TEXT_BYTES)


def extract_page(body, media_type, charset=None, *, offset=0):
    if media_type == "text/plain":
        title, text = "", body.decode(charset or "utf-8", errors="replace")
    elif media_type == "text/html":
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
        raise ValueError("Expected a public text or HTML page")
    text = "\n".join(line for raw in text.splitlines()
                     if (line := " ".join(raw.split())))
    if not text:
        raise ValueError("No readable page text")
    if offset >= len(text):
        raise ValueError("Page offset exceeds readable text")
    text, truncated = bounded_page_text(text[offset:])
    return {"title": " ".join(title.split())[:160], "text": text, "truncated": truncated,
            "next_offset": offset + len(text) if truncated else None}


def fetch_page(url, offset=0):
    if not page_url(url) or type(offset) is not int or not 0 <= offset <= MAX_PAGE_BYTES:
        raise ValueError("Expected a public HTTPS URL")
    parts = urlsplit(url)
    host = parts.hostname.rstrip(".").encode("idna").decode("ascii")
    target = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        target += "?" + quote(parts.query, safe="%/?&=:@!$'()*+,;+-._~")
    connection = _PublicTLS(host, timeout=4, context=ssl.create_default_context())
    try:
        connection.request("GET", target, headers={
            "Accept": "text/html, text/plain", "Accept-Encoding": "identity",
            "Connection": "close", "User-Agent": "Angela/1.0 (public page reader)",
        })
        response = connection.getresponse()
        if response.status != 200 or response.headers.get("Content-Encoding", "identity").casefold() != "identity":
            raise ValueError("Page response unavailable")
        body = response.read(MAX_PAGE_BYTES + 1)
        if len(body) > MAX_PAGE_BYTES:
            raise ValueError("Page response exceeds the read limit")
        return {"url": url, **extract_page(body, response.headers.get_content_type(),
                                            response.headers.get_content_charset(), offset=offset)}
    finally:
        connection.close()


async def read_page(url, offset=0):
    if not page_url(url) or type(offset) is not int or not 0 <= offset <= MAX_PAGE_BYTES:
        raise ValueError("Expected a public HTTPS URL")
    # A fixed worker process enforces an absolute timeout, including DNS and
    # slow responses. There is no model-selected executable or shell.
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(14):
            output, _ = await process.communicate(json.dumps({"url": url, "offset": offset}, ensure_ascii=False).encode())
    except BaseException:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError("Public page unavailable")
    return json.loads(output)


if __name__ == "__main__":
    signal.alarm(12)
    try:
        request = json.loads(sys.stdin.buffer.read(16384))
        print(json.dumps(fetch_page(request["url"], request["offset"]), ensure_ascii=False))
    except (OSError, ValueError, TypeError, LookupError, HTTPException, etree.ParserError):
        raise SystemExit(1) from None
