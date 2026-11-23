"""Optional model-guided L1 traversal after native PQ16 entry selection."""
from copy import deepcopy

from .concurrency import validate_concurrency
from .exploration import MemoryEngine
from .policies import CommandPolicy
from .types import ExplorationEdge, HardLink, IndexNode


_BOOKKEEPING_PROFILE = 'bounded-navigation-bookkeeping-v1'
_BOOKKEEPING_KEYS = frozenset({'prior_search', 'exclude_entry_ids', 'allowed_scopes',
                              'navigation_bookkeeping'})
_PRIOR_ARRAY_COUNTS = {
    'entry_node_ids_seen': 'entry_nodes_seen_count',
    'catalog_directory_ids_seen': 'catalog_directories_seen_count',
    'selected_directory_ids': 'selected_directories_count',
    'excluded_entry_ids': 'excluded_entries_count',
    'unscanned_scopes': 'unscanned_scope_count',
    'pages_visited': 'entry_pages_visited_count',
    'catalog_pages_visited': 'catalog_pages_visited_count',
    'requirements': 'requirement_count',
}
_PRIOR_COUNTERS = ('index_count', 'page_count', 'entry_page_count',
                   'selected_directory_node_count', 'unscanned_node_count',
                   'configured_seed_budget', 'configured_catalog_budget', 'alias_record_count')
_PRIOR_FLAGS = ('catalog_scan_complete', 'index_scan_complete', 'unknown',
                'budget_exhausted', 'supplemental_search')


def _count(value):
    return value if type(value) is int and 0 <= value <= 2 ** 63 - 1 else None


def _model_context(context):
    """Project bookkeeping only; semantic context and current records stay whole.

    Complete ID/range sets remain owned by the caller and seed-selection trace.
    The projection has a fixed set of bounded numeric/boolean fields, is
    idempotent, and never serializes prior-search bookkeeping into model text.
    """
    result = {key: deepcopy(value) for key, value in context.items() if key not in _BOOKKEEPING_KEYS}
    if not _BOOKKEEPING_KEYS.intersection(context):
        return result
    existing = context.get('navigation_bookkeeping', {})
    existing = existing if isinstance(existing, dict) else {}
    prior = context.get('prior_search', existing.get('prior_search_counts', {}))
    prior = prior if isinstance(prior, dict) else {}
    counters = {}
    for field in _PRIOR_COUNTERS:
        value = _count(prior.get(field))
        if value is not None:
            counters[field] = value
    for field, counter in _PRIOR_ARRAY_COUNTS.items():
        array = prior.get(field)
        value = len(array) if isinstance(array, (list, tuple, dict)) else _count(prior.get(counter))
        if value is not None:
            counters[counter] = value
    for field in _PRIOR_FLAGS:
        if type(prior.get(field)) is bool:
            counters[field] = prior[field]
    summary = {'profile': _BOOKKEEPING_PROFILE, 'navigation_only': True,
               'is_evidence': False, 'prior_search_counts': counters}
    if 'exclude_entry_ids' in context:
        value = context['exclude_entry_ids']
        summary['excluded_entry_count'] = len(value) if isinstance(value, (list, tuple, dict)) else 0
    elif _count(existing.get('excluded_entry_count')) is not None:
        summary['excluded_entry_count'] = existing['excluded_entry_count']
    if 'allowed_scopes' in context:
        value = context['allowed_scopes']
        summary['scope_restricted'] = value is not None
        summary['allowed_scope_count'] = len(value) if isinstance(value, (list, tuple, dict)) else None
    else:
        if type(existing.get('scope_restricted')) is bool:
            summary['scope_restricted'] = existing['scope_restricted']
        if 'allowed_scope_count' in existing and existing['allowed_scope_count'] is None:
            summary['allowed_scope_count'] = None
        elif _count(existing.get('allowed_scope_count')) is not None:
            summary['allowed_scope_count'] = existing['allowed_scope_count']
    result['navigation_bookkeeping'] = summary
    return result


class _BranchModel:
    def __init__(self, backend):
        self.backend = backend
        self.accounts_wire_calls = getattr(backend, "accounts_wire_calls", False)
        self.purpose = getattr(backend, "purpose", "exploration")

    def request(self, payload):
        result = {key: deepcopy(value) for key, value in payload.items() if key != 'context'}
        context = payload.get('context')
        if isinstance(context, dict) and isinstance(context.get('data'), dict):
            result['context'] = {key: deepcopy(value) for key, value in context.items() if key != 'data'}
            result['context']['data'] = _model_context(context['data'])
        elif 'context' in payload:
            result['context'] = deepcopy(context)
        return self.backend.request(result)


class CompositePolicy:
    """The model chooses graph edges and assesses whether a visited node matches the goal."""
    name = "model_exploration_controller"

    def __init__(self, model, *, concurrency=1):
        if not callable(getattr(model, "request", None)):
            raise ValueError("An explicit model.request backend is required")
        self.model = model
        self.concurrency = validate_concurrency(concurrency)
        self.command = CommandPolicy(_BranchModel(model))

    def capabilities(self):
        return {"execution_policy": self.name, "entry_ranking": "pq16",
                "model_assisted_seeds": False, "model_candidate_selection": True,
                "model_edge_selection": True, "automatic_index_write": False,
                "l2_access_during_exploration": False, "structural_binding_navigation": True,
                "reverse_edge_navigation": True, "exploration_concurrency": self.concurrency}

    def fork(self):
        child = CompositePolicy(self.model, concurrency=self.concurrency)
        child.command = self.command.fork()
        child.command.model = _BranchModel(self.model)
        if hasattr(self, "_store"):
            child._store = self._store
        return child

    def prepare(self, store, seeds, intent):
        self._store = store
        self.command.prepare(store, seeds, intent)
        return {"policy": self.name}

    def decide(self, context, edges, nodes):
        decision = self.command.decide(context, edges, nodes)
        decision.details['policy'] = self.name
        return decision

    def validate_decision(self, decision):
        # Called during the engine's ordered main-thread commit. Worker threads
        # use frozen L1 records only, never a SQLite connection.
        decision.proposals = self._proposals(decision.proposals, self._store)

    @staticmethod
    def _proposals(proposals, store):
        if not isinstance(proposals, list):
            raise ValueError('proposals must be an array')
        allowed = {'index_nodes', 'exploration_edges', 'hardlinks', 'evidence_ids', 'reason'}
        for proposal in proposals:
            if not isinstance(proposal, dict) or set(proposal) - allowed:
                raise ValueError('Only L1 navigation proposals are allowed; never L2 facts')
            evidence = proposal.get('evidence_ids', [])
            if not isinstance(evidence, list) or not evidence:
                raise ValueError('Proposals require existing Episode evidence_ids')
            for identifier in evidence:
                store.get_episode(identifier)
            for key, cls in [('index_nodes', IndexNode), ('exploration_edges', ExplorationEdge),
                             ('hardlinks', HardLink)]:
                rows = proposal.get(key, [])
                if not isinstance(rows, list):
                    raise ValueError('Proposal additions must be arrays')
                for row in rows:
                    cls(**row)
        return deepcopy(proposals)

    def retrieve(self, store, question, *, context=None, **options):
        trace = MemoryEngine(store, self, concurrency=self.concurrency).retrieve(
            question, context=context, **options)
        trace["snapshot_version"] = (context or {}).get("snapshot_version")
        trace["execution_policy"] = self.capabilities()
        return trace


def build_controller(model, *, concurrency=1):
    return CompositePolicy(model, concurrency=concurrency)
