"""Public search requests and short-lived, participant-scoped mention lookups."""
from __future__ import annotations

import asyncio
from itertools import zip_longest
import os

from services.core.chatbot.persona import get_persona_names
from services.core.chatbot.sensitive_topic_filter import detect_sensitive_topic
from services.core.chatbot.trace.live import emit
from services.core.chatbot.utils.logger import setup_logger
from services.core.chatbot.web_answer import SEARCH_EMPTY, SEARCH_UNAVAILABLE, SEARCH_USAGE, SearchRequest, WebEvidence
from services.core.chatbot.web_search import MAX_QUERY_CHARS, MAX_RESULTS, SearchResult, WebSearchError, search_public_term, search_web
from services.core.chatbot.web_terms import detect_public_terms
from packages.protocol.contracts.identity import PlatformIdentity

logger = setup_logger(__name__)
_MENTION_LOOKUP_SECONDS = 65.0
_MENTION_CACHE_SECONDS = 120.0


def _deliverable_sources(platform: str, rows: list[SearchResult]) -> list[SearchResult]:
    if platform.casefold() != "qq":
        return rows
    limit = int(os.getenv("QQ_MESSAGE_LIMIT", "4000"))
    return [row for row in rows if max(len(row.url), len(row.title) + 12) <= limit]


async def explicit_lookup(request: SearchRequest, platform: str) -> WebEvidence | str:
    """Return cited evidence or the short platform notice to deliver."""
    term = request.query
    if not term:
        return SEARCH_USAGE
    if len(term) > MAX_QUERY_CHARS:
        return f"搜尋詞最多 {MAX_QUERY_CHARS} 個字元。"
    try:
        rows = await search_web(term)
    except WebSearchError:
        return SEARCH_UNAVAILABLE
    if not rows:
        return SEARCH_EMPTY
    deliverable = _deliverable_sources(platform, rows)
    if not deliverable:
        return "找到的來源連結超過平台訊息長度，請換個關鍵詞再試。"
    return WebEvidence(term, tuple(deliverable), request.language)


async def lookup_mentions(
    identity: PlatformIdentity, original_text: str, *,
    terms: tuple[str, ...] | None, conversation_key: str | None,
    engine, cache_by_scope: dict,
) -> WebEvidence | None:
    try:
        # Includes the detector and every provider, starting in parallel
        # with recall rather than resetting the clock once planning finishes.
        async with asyncio.timeout(_MENTION_LOOKUP_SECONDS):
            if terms is None:
                terms = await detect_public_terms(original_text, engine,
                                                  persona_names=get_persona_names())
            terms = tuple(term for term in terms if not detect_sensitive_topic(identity.platform, term))
            if not terms:
                return None

            scope = (identity.key, conversation_key or identity.key)
            if scope not in cache_by_scope and len(cache_by_scope) >= 64:
                cache_by_scope.pop(next(iter(cache_by_scope)))
            cache = cache_by_scope.setdefault(scope, {})
            clock = asyncio.get_running_loop().time

            async def look_up(term: str):
                cached = cache.get(term)
                if cached is not None and cached[0] > clock():
                    return _deliverable_sources(identity.platform, list(cached[1]))
                try:
                    rows = await search_public_term(term)
                except WebSearchError:
                    return []
                if rows:
                    if term not in cache and len(cache) >= 8:
                        cache.pop(next(iter(cache)))
                    cache[term] = (clock() + _MENTION_CACHE_SECONDS, tuple(rows))
                return _deliverable_sources(identity.platform, rows)

            pages = await asyncio.gather(*(look_up(term) for term in terms))
            # Alternate results so one name cannot displace the other from the evidence budget.
            sources = {}
            for rank in zip_longest(*pages):
                for term, row in zip(terms, rank):
                    if row is not None:
                        sources.setdefault(row.url, (term, row))
            selected = list(sources.values())[:MAX_RESULTS]
            emit("route", "專有名詞自動查詢", data={"term_count": len(terms), "source_count": len(selected)})
            if selected:
                language = "en" if original_text.isascii() else ""
                return WebEvidence("、".join(terms), tuple(row for _, row in selected), language,
                                   result_terms=tuple(term for term, _ in selected))
    except TimeoutError:
        emit("route", "專有名詞查詢未及完成，繼續聊天", status="skipped")
    except Exception as exc:
        # Search merely supplements ordinary conversation, including when
        # the recognizer or a search provider is temporarily unavailable.
        logger.warning("Automatic public lookup unavailable (%s)", type(exc).__name__)
    return None
