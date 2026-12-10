"""Bounded public web search. Returned page titles and snippets are untrusted data."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from ipaddress import ip_address
import json
import os
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

import httpx


MAX_QUERY_CHARS = 300
MAX_RESULTS = 5
MAX_RESPONSE_BYTES = 512 * 1024
_PROVIDER_SECONDS = 8.0
_SECOND_PROVIDER_DELAY = 1.0
_DDG = "https://html.duckduckgo.com/html/"
_MWMBL = "https://api.mwmbl.org/api/v2/search/"
_USER_AGENT = "Aevnema/1.0 (interactive web search)"
_UNSAFE_DISPLAY = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_DOMAIN_LABEL = re.compile(r"[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?", re.I)
_NUMERIC_HOST = re.compile(r"(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*", re.I)


class WebSearchError(RuntimeError):
    """A search failure with a diagnostic safe for application logs."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    excerpt: str
    url: str


def _plain(value: str, limit: int) -> str:
    text = " ".join(_UNSAFE_DISPLAY.sub("", value).split())
    return text[:limit]


def public_url(value: str) -> str | None:
    """Accept absolute web citations, excluding credentials, private IPs and local hostnames."""
    if (not isinstance(value, str) or len(value) > 2048 or _UNSAFE_DISPLAY.search(value)
            or any(c.isspace() or c in '\\<>"' for c in value)):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("https", "http") or parts.username is not None or parts.password is not None:
            return None
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        if not host or parts.port == 0:
            return None
    except (UnicodeError, ValueError):
        return None
    try:
        ip = ip_address(host)
        if not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in host:
            return None
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or len(host) > 253 or any(not _DOMAIN_LABEL.fullmatch(x) for x in labels)
                or _NUMERIC_HOST.fullmatch(host) or labels[-1].isdigit()
                or labels[-1] in {"localhost", "local", "internal", "invalid", "test", "onion", "lan", "home"}
                or host.endswith(".home.arpa")):
            return None
    return value


def _ddg_target(href: str) -> str | None:
    if href.startswith("//"):
        href = "https:" + href
    if href.startswith("/l/"):
        href = "https://duckduckgo.com" + href
    try:
        parts = urlsplit(href)
        if (parts.hostname or "").lower() in {"duckduckgo.com", "html.duckduckgo.com"}:
            if parts.path == "/y.js":
                return None
            if parts.path == "/l/":
                urls = parse_qs(parts.query, max_num_fields=12).get("uddg", [])
                return public_url(urls[0]) if len(urls) == 1 else None
    except ValueError:
        return None
    return public_url(href)


class _DuckResults(HTMLParser):
    def __init__(self):
        super().__init__()
        self.titles: dict[str, str] = {}
        self.snippets: dict[str, str] = {}
        self.field = None
        self.target = None
        self.text: list[str] = []
        self.empty = False
        self.challenge = False

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if "no-results" in classes or "result--no-result" in classes:
            self.empty = True
        if fields.get("id") == "challenge-form" or "anomaly-modal" in classes:
            self.challenge = True
        if tag == "a":
            self.field = self.target = None
            self.text = []
            if "result__a" in classes or "result__snippet" in classes:
                self.field = self.titles if "result__a" in classes else self.snippets
                self.target = _ddg_target(fields.get("href") or "")
        elif tag == "br" and self.target:
            self.text.append(" ")

    def handle_data(self, data):
        if self.target:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.target:
            value = _plain("".join(self.text), 160 if self.field is self.titles else 420)
            if value:
                self.field.setdefault(self.target, value)
            self.field = self.target = None
            self.text = []


def _duck_results(body: bytes) -> list[SearchResult]:
    parser = _DuckResults()
    try:
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
    except (AssertionError, ValueError):
        raise WebSearchError("Web search provider returned invalid HTML") from None
    if parser.challenge or (not parser.empty and not parser.titles):
        raise WebSearchError("Web search provider returned an unrecognized results page")
    return [SearchResult(title, parser.snippets.get(url, ""), url)
            for url, title in list(parser.titles.items())[:MAX_RESULTS]]


def _mwmbl_results(body: bytes) -> list[SearchResult]:
    try:
        data = json.loads(body)
        rows = data["results"]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise WebSearchError("Web search provider returned invalid JSON") from None
    if not isinstance(rows, list):
        raise WebSearchError("Web search provider returned invalid results")
    query = data.get("query", "")
    terms = set(re.findall(r"\w+", query.casefold())) if isinstance(query, str) else set()
    ranked = []
    for row in rows[:30]:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            continue
        url = public_url(row.get("url"))
        title = _plain(row["title"], 160)
        if url and title:
            raw = row.get("content")
            excerpt = _plain(raw, 420) if isinstance(raw, str) else ""
            combined = (title + " " + excerpt).casefold()
            coverage = sum(term in combined for term in terms)
            # Highlights are matched words, not a source passage. Use them for ranking only.
            order = (not bool(excerpt), -coverage, not bool(row.get("content_highlights")))
            ranked.append((order, SearchResult(title, excerpt, url)))
    if rows and not ranked:
        raise WebSearchError("Web search provider returned no valid citation URLs")
    # Keep provider order at equal quality. Prefer distinct excerpts and sites to translated
    # or versioned copies of one page, while still serving a focused single-site query.
    ranked.sort(key=lambda pair: pair[0])
    candidates = []
    urls = set()
    passages = set()
    for _, result in ranked:
        host = urlsplit(result.url).hostname
        passage = (host, (result.excerpt or result.title).casefold())
        if result.url not in urls and passage not in passages:
            candidates.append(result)
            passages.add(passage)
            urls.add(result.url)
    sites = Counter()
    selected = []
    overflow = []
    for result in candidates:
        host = urlsplit(result.url).hostname
        if sites[host] < 2:
            selected.append(result)
        else:
            overflow.append(result)
        sites[host] += 1
    return (selected + overflow)[:MAX_RESULTS]


async def _body(client, endpoint, params, media_type):
    async with client.stream("GET", endpoint, params=params, headers={"Accept": media_type}) as response:
        if (response.status_code != 200
                or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != media_type):
            raise WebSearchError("Web search provider unavailable")
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in {"", "identity", "gzip", "deflate", "br"}:
            raise WebSearchError("Web search provider unavailable")
        size = response.headers.get("Content-Length")
        if size is not None and (
            not size.isascii() or not size.isdigit() or len(size) > 12 or int(size) > MAX_RESPONSE_BYTES
        ):
            raise WebSearchError("Invalid web search response size")
        data = bytearray()
        async for chunk in response.aiter_bytes(8192):
            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                raise WebSearchError("Web search response too large")
            data.extend(chunk)
        return bytes(data)


def _term_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _mentions(term: str, text: str) -> bool:
    name = unicodedata.normalize("NFKC", term).casefold()
    if name.isascii():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])",
                              unicodedata.normalize("NFKC", text).casefold()))
    return _term_key(name) in _term_key(text)


async def _encyclopedia_language(client, term: str, language: str) -> list[SearchResult]:
    host = f"{language}.wikipedia.org"
    params = {"action": "query", "format": "json", "formatversion": 2, "generator": "search",
              "gsrsearch": term, "gsrlimit": 3, "prop": "extracts|info", "inprop": "url",
              "exintro": 1, "explaintext": 1, "exchars": 380, "exlimit": 3}
    if language == "zh":
        params["inprop"] = "url|varianttitles"
    try:
        async with asyncio.timeout(_PROVIDER_SECONDS):
            raw = await _body(client, f"https://{host}/w/api.php", params, "application/json")
        pages = json.loads(raw)["query"]["pages"]
    except (TimeoutError, httpx.HTTPError, WebSearchError, KeyError, TypeError, ValueError, RecursionError):
        return []
    if not isinstance(pages, list):
        return []
    key = _term_key(term)
    ranked = []
    for page in pages[:3]:
        if not isinstance(page, dict):
            continue
        url = public_url(page.get("fullurl"))
        title, intro = page.get("title"), page.get("extract")
        if not url or urlsplit(url).netloc != host or not isinstance(title, str) or not isinstance(intro, str):
            continue
        variants = page.get("varianttitles")
        if isinstance(variants, dict) and not _mentions(term, title):
            title = next((v for v in variants.values() if isinstance(v, str) and _mentions(term, v)), title)
        result = SearchResult(_plain(title, 160), _plain(intro, 420), url)
        if result.excerpt and _mentions(term, result.title + " " + result.excerpt):
            idx = page.get("index")
            ranked.append((key != _term_key(title), idx if isinstance(idx, int) else 99, result))
    return [result for _, _, result in sorted(ranked, key=lambda row: row[:2])]


async def _encyclopedia(client, term: str) -> list[SearchResult]:
    language = "en"
    for script, code in ((r"[ぁ-ヿ]", "ja"), (r"[가-힣]", "ko"), (r"[㐀-鿿]", "zh")):
        if re.search(script, term):
            language = code
            break
    rows = await _encyclopedia_language(client, term, language)
    # Kanji-only Japanese names cannot be distinguished from Chinese by script.
    # Try the Japanese encyclopedia once when Chinese has no usable passage.
    if not rows and language == "zh":
        rows = await _encyclopedia_language(client, term, "ja")
    return rows


async def _search(query: str, *, transport=None, public_term=False) -> list[SearchResult]:
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS or _UNSAFE_DISPLAY.search(query):
        raise WebSearchError("Invalid web search query")
    query = " ".join(query.split())
    if public_term and not _term_key(query):
        return []
    providers = ((_DDG, "text/html", _duck_results), (_MWMBL, "application/json", _mwmbl_results))
    trust_env = os.getenv("ANGELA_WEB_SEARCH_TRUST_ENV", "1").strip().casefold() not in {"0", "false", "no", "off"}
    async with httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=trust_env,
                                 timeout=_PROVIDER_SECONDS,
                                 headers={"User-Agent": _USER_AGENT}) as client:
        primary_missed = asyncio.Event()

        async def fetch(provider, *, primary):
            if not primary:
                # Fast successes use one service. Start the second as soon as
                # the first misses, or after a short head start if it stalls.
                try:
                    async with asyncio.timeout(_SECOND_PROVIDER_DELAY):
                        await primary_missed.wait()
                except TimeoutError:
                    pass
            endpoint, media_type, parse = provider
            try:
                async with asyncio.timeout(_PROVIDER_SECONDS):
                    results = parse(await _body(client, endpoint, {"q": query}, media_type))
                if public_term:
                    results = [r for r in results if r.excerpt and _mentions(query, r.title + " " + r.excerpt)]
            except (TimeoutError, httpx.HTTPError, WebSearchError):
                results = None
            if primary and not results:
                primary_missed.set()
            return results

        tasks = [asyncio.create_task(fetch(provider, primary=index == 0))
                 for index, provider in enumerate(providers)]
        had_empty_page = False
        try:
            for completed in asyncio.as_completed(tasks):
                results = await completed
                if results:
                    return results
                had_empty_page |= results is not None
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if public_term:
            return await _encyclopedia(client, query)
        # Fall back to Wikipedia for any query when search providers yield no results.
        if len(query) <= 120:
            rows = await _encyclopedia(client, query)
            if rows:
                return rows
    if had_empty_page:
        return []
    raise WebSearchError("Web search providers unavailable")


async def search_web(query: str, *, transport=None) -> list[SearchResult]:
    """Search for the user's explicit query, including title-only hits."""
    return await _search(query, transport=transport)


async def search_public_term(name: str, *, transport=None) -> list[SearchResult]:
    """Look up one named entity, retaining sources with relevant passages for the conversation."""
    return await _search(name, transport=transport, public_term=True)
