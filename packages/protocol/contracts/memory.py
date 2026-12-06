"""Requests, results, budgets and routing shared at the memory boundary."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from time import perf_counter
from typing import Any, Protocol, runtime_checkable

from .identity import PlatformIdentity


SOURCE_LEDGER_BACKENDS = frozenset({"mem0", "sennmem-dialog"})


def uses_source_ledger(memory) -> bool:
    return getattr(memory, "backend_name", None) in SOURCE_LEDGER_BACKENDS


_VIEWING_ZH = re.compile(
    r"(?:(?:你|妳)?(?:还|還)?(?:记得|記得|记不记得|記不記得))?"
    r"(?:(?:我(?:今天|今日|昨天|昨日|前天)?|(?:今天|今日|昨天|昨日|前天)我)"
    r"(?:[看觀观](?:了|過|过|的)?)(?:(?:哪(?:一)?[部齣出個个]?|[什甚][麼么啥]|啥)电影|"
    r"(?:那[部個个]|的)?电影(?:叫[什甚][麼么]|[片名名子字]+(?:是|叫)?[什甚][麼么])))"
    r"(?:嗎|吗|呢|呀|啊)?")
_VIEWING_JA = re.compile(
    r"(?:(?:今日|昨日|一昨日)(?:は|に)?(?:私|僕|わたし|ぼく)?(?:が|は)?|(?:私|僕|わたし|ぼく)(?:が|は)?(?:今日|昨日|一昨日)?)?"
    r"(?:(?:どの|何の|なんの)映画を?(?:観|見)た(?:の|か|ん)?|(?:観|見)た映画(?:の(?:タイトル|題名|名前))?(?:は|って)?(?:何|なん))"
    r"(?:(?:だ|でした)?っけ|覚えて(?:る|いる|ます)(?:か)?|だった(?:かな|か)|ですか|かな)?")
_VIEWING_EN = re.compile(r"(?:do you (?:still )?remember )?(?:which|what)(?: movie| film) "
                         r"(?:(?:did i (?:see|watch))|(?:i (?:saw|watched)))(?: today| yesterday| last night)?")


def is_personal_viewing_recall(question: str) -> bool:
    """An explicit question about the caller's past viewing, eligible for private-source retrieval."""
    if len(question) > 140 or "\n" in question:
        return False
    text = question.strip().casefold().rstrip("？?！!。. ")
    if _VIEWING_EN.fullmatch(" ".join(text.split())):
        return True
    compact = "".join(text.split()).replace("電影", "电影")
    return bool(_VIEWING_ZH.fullmatch(compact) or _VIEWING_JA.fullmatch(compact))


@dataclass(frozen=True, slots=True)
class DeadlineBudget:
    """One monotonic deadline shared by planning, retrieval, and generation.

    A provider retry may only spend time left in this request; it never gets a
    fresh per-model timeout.  This object is request-local and deliberately
    has no persistence or prompt representation.
    """

    # Match the configured 8-second intent planner and 20-second chat model.
    # The prior 4/12-second outer caps discarded valid planner responses and
    # cancelled chat calls before their own provider deadline.
    total_deadline: float = 53.0
    planning_deadline: float = 8.5
    retrieval_deadline: float = 22.0
    answer_deadline: float = 20.0
    fallback_reserve: float = 2.0
    started_at: float = field(default_factory=perf_counter, repr=False)

    def __post_init__(self) -> None:
        for name in (
            "total_deadline",
            "planning_deadline",
            "retrieval_deadline",
            "answer_deadline",
            "fallback_reserve",
        ):
            if float(getattr(self, name)) < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.total_deadline <= 0:
            raise ValueError("total_deadline must be positive")

    def remaining(self, now: float | None = None) -> float:
        current = perf_counter() if now is None else float(now)
        return max(0.0, self.total_deadline - (current - self.started_at))

    def planning_timeout(self, now: float | None = None) -> float:
        return min(self.planning_deadline, self.remaining(now))

    def retrieval_timeout(self, now: float | None = None) -> float:
        return max(
            0.0,
            min(
                self.retrieval_deadline,
                self.remaining(now) - self.answer_deadline - self.fallback_reserve,
            ),
        )

    def answer_timeout(self, now: float | None = None) -> float:
        return max(
            0.0,
            min(self.answer_deadline, self.remaining(now) - self.fallback_reserve),
        )

    def fallback_timeout(self, now: float | None = None) -> float:
        return min(self.fallback_reserve, self.remaining(now))

    def as_dict(self, now: float | None = None) -> dict[str, float]:
        return {
            "total_deadline": self.total_deadline,
            "planning_deadline": self.planning_deadline,
            "retrieval_deadline": self.retrieval_deadline,
            "answer_deadline": self.answer_deadline,
            "fallback_reserve": self.fallback_reserve,
            "remaining": round(self.remaining(now), 6),
        }


@dataclass(slots=True)
class RetrievedMemory:
    context: str
    raw_result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    domains: tuple[str, ...] = ()
    # Request-local normalized embedding used only by the semantic plan cache.
    # Keeping it outside ``raw_result`` avoids logs and prompt serialization.
    semantic_vector: Any | None = None
    # Request-local whole/atomic vectors shared by contextual retrieval.  This
    # field is intentionally excluded from raw_result/prompt serialization.
    query_vector_bundle: Any | None = None
    # Private immutable receipt handlers created by the authorized recall path.
    # Never reconstruct source proof from raw_result or serialize these handles.
    _answer_captures: tuple[Any, ...] = field(default=(), repr=False, compare=False)

    @property
    def available(self) -> bool:
        return bool(self.raw_result) and not self.error


@dataclass(slots=True, frozen=True)
class DomainRecallRequest:
    """Model-planned, request-local inputs for one physical memory domain."""

    query: str
    intent_override: dict[str, Any] = field(default_factory=dict)
    followup_queries: tuple[str, ...] | None = None
    evidence_goal: str = "lookup"
    absence_answerable: bool = False

    def __post_init__(self) -> None:
        if not self.query.strip():
            raise ValueError("domain recall query must not be empty")

    @property
    def cache_key(self) -> str:
        payload = {
            "query": " ".join(self.query.casefold().split()),
            "intent": self.intent_override,
            "followup": (
                list(self.followup_queries)
                if self.followup_queries is not None
                else None
            ),
            "evidence_goal": self.evidence_goal,
            "absence_answerable": self.absence_answerable,
        }
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(slots=True, frozen=True)
class MemoryRoute:
    user: bool
    public: bool
    knowledge: bool
    reason: str
    intensity: str = "standard"
    knowledge_write_policy: str = "query_and_answer"
    creative: bool = False


@runtime_checkable
class MemoryPlugin(Protocol):
    """Lifecycle, scoped recall and delivery contract used by the conversation host.

    A store identity must remain stable across restarts of the same store. The
    host binds a delivery to that identity and its original timestamp before
    sending it. Replaying the same delivery ID must be idempotent.
    """

    @property
    def backend_name(self) -> str: ...

    @property
    def storage_identity(self) -> str: ...

    @property
    def supports_documents(self) -> bool: ...

    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    def recorded_at(self) -> str: ...

    async def recall(
        self,
        identity: PlatformIdentity,
        question: str,
        route: MemoryRoute | None = None,
        *,
        session_id: str | None = None,
        original_question: str | None = None,
        allowed_scopes: tuple[str, ...] | None = None,
        knowledge_bases: tuple[str, ...] | None = None,
        **options: Any,
    ) -> RetrievedMemory: ...

    async def stats(
        self,
        identity: PlatformIdentity,
        *,
        session_id: str | None = None,
        knowledge_bases: tuple[str, ...] | None = None,
    ) -> dict[str, Any]: ...

    async def commit_delivered_exchange(
        self,
        identity: PlatformIdentity,
        user_text: str,
        reply_text: str,
        *,
        delivery_id: str,
        session_id: str,
        recorded_at: str,
        clarification_of: tuple[str, str] | None = None,
    ) -> None: ...


_CASUAL_UTTERANCES = {
    "hi",
    "hello",
    "hey",
    "你好",
    "你好呀",
    "早上好",
    "中午好",
    "晚上好",
    "晚安",
    "谢谢",
    "多谢",
    "哈哈",
    "哈哈哈",
}

_EXPLICIT_DEEP_MARKERS = (
    "综合分析",
    "深入分析",
    "彻底分析",
    "完整分析",
    "完整推导",
    "逐步推导",
    "完整论证",
    "深度检索",
    "deep search",
    "comprehensive analysis",
)


def route_memory_query(question: str) -> MemoryRoute:
    """Choose the graph search intensity when a caller has supplied no explicit route."""

    normalized = " ".join(question.casefold().split()).strip("。.!！?？~～ ")
    if not normalized:
        return MemoryRoute(False, False, False, "empty")
    if normalized in _CASUAL_UTTERANCES:
        return MemoryRoute(False, False, False, "casual")
    intensity = (
        "deep"
        if any(marker in normalized for marker in _EXPLICIT_DEEP_MARKERS)
        else "standard"
    )
    return MemoryRoute(
        True,
        True,
        True,
        "model_planner_fallback",
        intensity,
        "evidence_gated",
        False,
    )
