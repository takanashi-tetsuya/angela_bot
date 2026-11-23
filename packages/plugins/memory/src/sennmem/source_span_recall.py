"""Select verbatim source records from an ordered, authorized chunk retrieval.

The caller supplies a source corpus for document-frequency statistics and a
query-specific list of native retrieval hits. Ranking never expands that list.
The caller controls authorization, source ingestion, and the answer budget.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Mapping, Sequence


@dataclass(frozen=True)
class SourceRecord:
    record_id: str
    text: str
    speaker: str = ""
    date: str = ""


@dataclass(frozen=True)
class SourceChunk:
    chunk_id: str
    records: tuple[SourceRecord, ...]


@dataclass(frozen=True)
class SpanHit:
    chunk_id: str
    record_id: str
    text: str
    speaker: str
    date: str
    score: float


# Word boundaries in unsegmented East Asian text need different treatment from
# those in space-delimited languages. Keep single characters as well as pairs so
# a one-character name remains searchable.
_CJK = re.compile(r"([\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\U00020000-\U0002fa1f]+)")
_WORD = re.compile(r"[^\W_]+")
_QUOTED = re.compile(r'''"([^"\n]+)"|“([^”\n]+)”|「([^」\n]+)」|『([^』\n]+)』''')
_STOP = frozenset("""a an the and are as at be by can did do does for from had has have he her
    his how i in is it its of on or she that the their them they this to was were what when where
    which who whom why will with would you your""".split())
STRATEGIES = ("lexical", "balanced", "context", "dense", "dense_context")


def _rrf(values):
    """Reciprocal rank with a shared midrank for equal feature values."""
    frequencies = Counter(values)
    result = {}
    higher = 0
    for value, n in sorted(frequencies.items(), reverse=True):
        result[value] = 1.0 / (20.0 + higher + (n + 1) / 2)
        higher += n
    return result


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _terms(text: str) -> list[str]:
    terms = []
    for i, part in enumerate(_CJK.split(text)):
        if i % 2:
            terms.extend(part)
            terms.extend(part[j:j + 2] for j in range(len(part) - 1))
        else:
            terms.extend(w for w in _WORD.findall(part) if w not in _STOP)
    return terms


@dataclass(frozen=True)
class _View:
    body: str
    speaker: str
    counts: Counter
    length: int


def _view(record: SourceRecord) -> _View:
    body = _norm(record.text)
    speaker = _norm(record.speaker)
    terms = _terms(" ".join((speaker, _norm(record.date), body)))
    return _View(body, speaker, Counter(terms), len(terms))


class SpanRecall:
    def __init__(self, chunks: Sequence[SourceChunk]):
        self._chunks = {}
        doc_frequency = Counter()
        record_count = total_length = 0
        for chunk in chunks:
            if not chunk.chunk_id or chunk.chunk_id in self._chunks:
                raise ValueError("Chunk IDs must be unique and nonempty")
            seen = set()
            for record in chunk.records:
                if not record.record_id or record.record_id in seen or not record.text.strip():
                    raise ValueError("Each chunk needs unique record IDs and nonempty record text")
                seen.add(record.record_id)
                view = _view(record)
                doc_frequency.update(view.counts.keys())
                total_length += view.length
                record_count += 1
            self._chunks[chunk.chunk_id] = chunk
        self._idf = {t: math.log1p((record_count - n + 0.5) / (n + 0.5))
                     for t, n in doc_frequency.items()}
        self._average_length = max(1.0, total_length / max(1, record_count))
        # Keep only recently retrieved chunks tokenized. A full TEI corpus may
        # have hundreds of thousands of records, most untouched by a given run.
        self._views = lru_cache(maxsize=128)(self._chunk_views)

    def _chunk_views(self, chunk_id: str) -> tuple[_View, ...]:
        return tuple(_view(record) for record in self._chunks[chunk_id].records)

    def _match(self, view, query, query_terms, phrases):
        length_norm = 1.2 * (0.25 + 0.75 * view.length / self._average_length)
        score = 0.0
        for term in query_terms:
            frequency = view.counts.get(term, 0)
            if frequency:
                score += self._idf[term] * frequency * 2.2 / (frequency + length_norm)
        # Use a whole name in the query rather than matching part of a word.
        if view.speaker and re.search(r"(?<!\w)" + re.escape(view.speaker) + r"(?!\w)", query):
            score += 0.65
        score += sum(2.0 for phrase in phrases if phrase in view.body)
        return score

    def dense_candidates(self, chunk_scores: Mapping[str, float], *, limit: int = 10) -> list[str]:
        """Order the supplied authorized chunk IDs by precomputed query/chunk cosine."""
        if type(limit) is not int or limit < 0:
            raise ValueError("Expected a nonnegative integer limit")
        if any(c not in self._chunks or not math.isfinite(s) for c, s in chunk_scores.items()):
            raise ValueError("Chunk cosine scores must be finite and refer to known chunk IDs")
        return sorted(chunk_scores, key=lambda c: (-chunk_scores[c], c))[:limit]

    def rank(self, query: str, candidate_ids: Sequence[str], *, strategy: str = "balanced",
             limit: int = 10, record_scores: Mapping[str, float] | None = None) -> list[SpanHit]:
        """Return original source records in score order, with stable retrieval-order ties."""
        if strategy not in STRATEGIES or type(limit) is not int or limit < 0:
            raise ValueError("Expected a supported strategy and a nonnegative integer limit")
        if len(candidate_ids) != len(set(candidate_ids)) or any(c not in self._chunks for c in candidate_ids):
            raise ValueError("Candidates must be unique known chunk IDs")
        normalized = _norm(query)
        query_terms = set(_terms(normalized))
        # Sorting here also makes floating-point summation independent of the
        # process's hash seed when two records have nearly equal scores.
        query_terms = sorted(query_terms.intersection(self._idf))
        phrases = [next(part for part in groups if part) for groups in _QUOTED.findall(normalized)]
        rows = []
        for rank, chunk_id in enumerate(candidate_ids):
            scores = [self._match(view, normalized, query_terms, phrases) for view in self._views(chunk_id)]
            for i, record in enumerate(self._chunks[chunk_id].records):
                local = scores[i]
                if strategy in ("context", "dense_context"):
                    # Replies often depend on the immediately preceding question.
                    # Context only contributes to ranking within this same chunk.
                    adjacent = scores[max(0, i - 1):i] + scores[i + 1:i + 2]
                    local += 0.30 * max(adjacent, default=0.0)
                rows.append((local, rank, chunk_id, record))
        if strategy in ("dense", "dense_context"):
            record_ids = [r[3].record_id for r in rows]
            if len(record_ids) != len(set(record_ids)):
                raise ValueError("Dense scoring needs globally qualified record IDs in the candidate set")
            if record_scores is None or any(i not in record_scores or not math.isfinite(record_scores[i])
                                            for i in record_ids):
                raise ValueError("Dense scoring needs a finite cosine for every candidate record")
            scores = [record_scores[i] for i in record_ids]
            if strategy == "dense_context":
                dense_ranks = _rrf(scores)
                local_ranks = _rrf(r[0] for r in rows)
                scores = [0.6 * dense_ranks[d] + 0.4 * local_ranks[r[0]] for d, r in zip(scores, rows)]
        else:
            max_local = max((r[0] for r in rows), default=0.0) or 1.0
            prior_weight = 0.0 if strategy == "lexical" else 0.28
            scores = [(1 - prior_weight) * local / max_local + prior_weight / math.sqrt(1 + rank)
                      for local, rank, _, _ in rows]
        result = [SpanHit(chunk, rec.record_id, rec.text, rec.speaker, rec.date, score)
                  for (_, _, chunk, rec), score in zip(rows, scores)]
        result.sort(key=lambda hit: -hit.score)
        return result[:limit]

    def rank_chunks(self, query: str, candidate_ids: Sequence[str], *, strategy: str = "balanced",
                    limit: int = 10, record_scores: Mapping[str, float] | None = None) -> list[str]:
        """Rank each retrieved chunk by its best individual supporting record."""
        if type(limit) is not int or limit < 0:
            raise ValueError("Expected a nonnegative integer limit")
        count = sum(len(self._chunks[c].records) for c in candidate_ids if c in self._chunks)
        hits = self.rank(query, candidate_ids, strategy=strategy, limit=count, record_scores=record_scores)
        return list(dict.fromkeys(h.chunk_id for h in hits))[:limit]
