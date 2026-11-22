"""Bounded public recall records; conversation is context, never evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from numbers import Real
from uuid import uuid4


# These limits bound L1 exploration and returned evidence, not L2 propagation.
MODES = {
    'light': dict(max_expansions=16, max_branches=8, max_depth=2, top_k=4),
    'standard': dict(max_expansions=32, max_branches=16, max_depth=3, top_k=10),
    'deep': dict(max_expansions=128, max_branches=32, max_depth=5, top_k=20),
    'max_effort': dict(max_expansions=512, max_branches=64, max_depth=8, top_k=40),
}
MODE_ENTRY_OPTIONS = {
    'light': dict(seed_budget=2, min_seed_expansions=1),
    'standard': dict(seed_budget=4, min_seed_expansions=2),
    'deep': dict(seed_budget=6, min_seed_expansions=2),
    'max_effort': dict(seed_budget=8, min_seed_expansions=2),
}
ROLES = frozenset({'system', 'developer', 'user', 'assistant', 'tool'})
MAX_CONTEXT_MESSAGES = 64
MAX_CONTEXT_CHARACTERS = 65_536
MAX_QUESTION_CHARACTERS = 16_384


def text(value, name, *, maximum=256, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise ValueError(f'{name} must be bounded text')
    return value


def integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{name} must be an integer in {minimum}..{maximum}')
    return value


@dataclass(frozen=True)
class ConversationMessage:
    id: str
    role: str
    content: str
    sequence: int

    def __post_init__(self):
        text(self.id, 'message.id')
        if not isinstance(self.role, str) or self.role not in ROLES:
            raise ValueError('Unknown conversation role')
        text(self.content, 'message.content', maximum=MAX_CONTEXT_CHARACTERS, empty=True)
        integer(self.sequence, 'message.sequence', 0, 2**63 - 1)

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class BudgetLimits:
    time_seconds: float = 120.0
    model_calls: int = 128
    input_characters: int = 2_000_000
    output_characters: int = 250_000
    queue_limit: int = 64
    per_request_concurrency: int = 4
    adjudication_rounds: int = 2
    candidate_limit: int = 24

    def __post_init__(self):
        if (isinstance(self.time_seconds, bool) or not isinstance(self.time_seconds, Real)
                or not math.isfinite(self.time_seconds) or not 0 < self.time_seconds <= 86_400):
            raise ValueError('time_seconds must be finite and in (0, 86400]')
        for name, minimum, maximum in (
                ('model_calls', 0, 10_000), ('input_characters', 0, 100_000_000),
                ('output_characters', 0, 20_000_000), ('queue_limit', 1, 1024),
                ('per_request_concurrency', 1, 32), ('adjudication_rounds', 0, 2),
                ('candidate_limit', 1, 1000)):
            integer(getattr(self, name), name, minimum, maximum)


MODE_BUDGETS = {
    'light': BudgetLimits(time_seconds=90, model_calls=64, candidate_limit=12),
    'standard': BudgetLimits(),
    'deep': BudgetLimits(time_seconds=300, model_calls=384, input_characters=8_000_000,
                         output_characters=1_000_000, candidate_limit=48),
    'max_effort': BudgetLimits(time_seconds=900, model_calls=1536, input_characters=32_000_000,
                               output_characters=4_000_000, candidate_limit=80),
}


@dataclass(frozen=True)
class RecallRequest:
    """One bounded request against an already-authorized pinned store.

    With a release catalog, allowed_scopes are immutable source-block IDs.
    Native stores without a catalog use their existing IndexNode.scope and
    hardlink view. None selects the authorized pinned store; () selects none.
    These selectors never grant access to another user's database.
    """
    # The first five fields retain the original positional API.
    question: str
    mode: str = 'standard'
    visible_context: tuple[str, ...] = ()
    resume_session_id: str | None = None
    learn: bool = False
    request_id: str = field(default_factory=lambda: uuid4().hex)
    session_id: str | None = None
    user_id: str | None = None
    messages: tuple[ConversationMessage, ...] = ()
    allowed_scopes: tuple[str, ...] | None = None
    budget: BudgetLimits | None = None
    display_limit: int | None = None

    def __post_init__(self):
        text(self.question, 'question', maximum=MAX_QUESTION_CHARACTERS)
        if not isinstance(self.mode, str) or self.mode not in MODES:
            raise ValueError('Unknown recall mode')
        if (not isinstance(self.visible_context, tuple)
                or any(not isinstance(value, str) for value in self.visible_context)):
            raise ValueError('visible_context must be a tuple of strings')
        if (not isinstance(self.messages, tuple)
                or any(not isinstance(value, ConversationMessage) for value in self.messages)):
            raise ValueError('messages must be a tuple of ConversationMessage records')
        if len(self.messages) + len(self.visible_context) > MAX_CONTEXT_MESSAGES:
            raise ValueError('Conversation context exceeds its message limit; nothing was truncated')
        if sum(len(value.content) for value in self.messages) + sum(map(len, self.visible_context)) > MAX_CONTEXT_CHARACTERS:
            raise ValueError('Conversation context exceeds its character limit; nothing was truncated')
        if len({value.id for value in self.messages}) != len(self.messages):
            raise ValueError('Conversation message IDs must be unique')
        sequences = [value.sequence for value in self.messages]
        if any(first >= second for first, second in zip(sequences, sequences[1:])):
            raise ValueError('Conversation sequence must be strictly increasing in supplied order')
        text(self.request_id, 'request_id')
        for name in ('session_id', 'user_id'):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if self.allowed_scopes is not None:
            if not isinstance(self.allowed_scopes, tuple) or len(self.allowed_scopes) > 256:
                raise ValueError('allowed_scopes must be a bounded tuple or None')
            for scope in self.allowed_scopes:
                text(scope, 'scope', empty=True)
                if scope and not scope.strip():
                    raise ValueError('A scope cannot contain only whitespace')
            if len(set(self.allowed_scopes)) != len(self.allowed_scopes):
                raise ValueError('allowed_scopes cannot repeat a scope')
        if self.budget is None:
            object.__setattr__(self, 'budget', MODE_BUDGETS[self.mode])
        if not isinstance(self.budget, BudgetLimits):
            raise ValueError('budget must be BudgetLimits')
        if self.display_limit is None:
            object.__setattr__(self, 'display_limit', MODES[self.mode]['top_k'])
        integer(self.display_limit, 'display_limit', 1, 1000)
        if self.budget.candidate_limit < self.display_limit:
            raise ValueError('candidate_limit must be at least display_limit')
        if type(self.learn) is not bool:
            raise ValueError('learn must be boolean')
        if self.resume_session_id is not None or self.learn:
            raise NotImplementedError('Resumable recall and learning are not implemented')

    def permits_scope(self, scope):
        return self.allowed_scopes is None or scope in self.allowed_scopes

    def conversation_context(self):
        return {'messages': [value.to_dict() for value in self.messages],
                'visible_context': list(self.visible_context)}


@dataclass(frozen=True)
class RecallResult:
    status: str
    complete: bool
    snapshot_version: str
    evidence: tuple[dict, ...] = ()
    missing_requirements: tuple[str, ...] = ()
    metrics: dict = field(default_factory=dict)
    trace: dict = field(default_factory=dict)
    session_id: str | None = None
    resumable: bool = False
    requirement_results: tuple[dict, ...] = ()
    request_id: str | None = None
    navigation_version: str | None = None
    answer_support: str = 'unknown'
    exploration_status: str = 'unknown'
    stop_reason: str | None = None
    identity_ambiguities: tuple[dict, ...] = ()
    maintenance_issue_ids: tuple[str, ...] = ()
    supporting_evidence: tuple[dict, ...] = ()
    association_revision: int = 0
    maintenance_capture_id: str | None = None

    def __post_init__(self):
        text(self.status, 'status')
        text(self.snapshot_version, 'snapshot_version', maximum=1024)
        if type(self.complete) is not bool:
            raise ValueError('complete must be boolean')
        if self.resumable is not False:
            raise NotImplementedError('Resumable recall is not implemented')

    def to_dict(self):
        return asdict(self)
