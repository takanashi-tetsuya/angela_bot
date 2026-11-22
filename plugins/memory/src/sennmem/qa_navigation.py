"""Source-rooted, per-item L1 maintenance from immutable answer events.

This entry accepts an empty L1. It deliberately does not loosen the existing
retrieval-observation maintenance contract or modify any second-layer records.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace
import re
import unicodedata

from .answer_growth import (NotDispatchedOutcome, RateLimitedOutcome, UnknownOutcomeError, _model_binding,
                            check_event_scope, digest, semantic_source_pack)
from .maintenance import NavigationSnapshot, _node, _object, apply_plan, plan_schema
from .token_budget import TokenBudgetError
from .bootstrap_windows import check_model_request, partition_source_pack, window_metadata
from .types import (EXPLORATION_RELATIONS, INDEX_KINDS, RECORD_STATUSES,
                    STRUCTURED_INDEX_KINDS, ExplorationEdge, HardLink)


PLAN_PROMPT = (
    'Build or repair reusable L1 navigation for the supplied questions and answer. The answer, gaps, '
    'names and earlier model decisions are triggers, not proof; independently use the supplied published '
    'L2 records and locators. Never create or change Concepts, Episodes or Associations. L1 kinds are '
    'subject-free action (preserve roles, negation and possibility), person, thing, relation, meta_relation '
    'and reusable explanation_pattern. No frequency threshold applies. Exploration relations are '
    'equivalent, opposite, Who, When, Why and Where. Propose at most eight individually identifiable items '
    'using add/delete/merge/split and explicit dependencies. Each add item contains exactly one new node, '
    'one exploration edge, or one hardlink, so a rejected link need not discard an approved definition. '
    'Within the item limit, prefer fewer usable definitions: reserve a separate source-supported hardlink '
    'item for each new node before optional exploration edges. Never invent support to attach a hardlink; '
    'if a definition must remain unlinked, explain that limitation in its reason. '
    'Merge/split are indivisible explicit replacements preserving the union of source hardlink targets; '
    'delete every incident reference explicitly. Change only mutable_node_ids and supplied links. '
    'Before adding a definition, inspect the supplied read_only_reuse_node_ids and reuse a suitable '
    'existing abstraction by adding a new source-supported hardlink. Those definitions are read-only; '
    'do not remove or replace them. Reuse candidates are bounded lexical hints, not an exhaustive semantic '
    'search, and their prior hardlinks are not evidence for the new source. '
    'New hardlinks may target any supplied source Concept/Episode, even without an old hardlink or '
    'Association. A relation node declares ordered participants and direction; a meta_relation uses '
    'relation participants. Set every new node/edge source to the literal "qa-answer": this field is '
    'program-owned provenance metadata, never an L2 endpoint or evidence list. Cite all supporting '
    'L2 target pairs in evidence_refs and hardlink target_kind/target_id. Empty items is valid. '
    'Do not re-propose a recorded merge/split without new source-bound grounds.'
)
REVIEW_PROMPT = (
    'Independently approve or reject this one exact L1 maintenance item using the supplied published '
    'L2 records and locators. The answer and proposer reasoning are not evidence. Review the abstraction '
    'definition separately from hardlinks and exploration edges; an item can be rejected without '
    'rejecting independent items. Dependency items provide proposed structure, never evidence or prior '
    'approval. Require source support, authorized existing L2 endpoints, correct subject-free action '
    'roles/conditions/negation/modality, explicit relation participants and no fabricated concrete facts. '
    'The source field on navigation nodes/edges is program-owned provenance metadata, not an L2 '
    'endpoint or evidence; its stamped value need not occur in source_pack. Validate source binding '
    'through evidence_refs and hardlink target_kind/target_id, using the supplied L2 records. '
    'For deletion require source-bound error or duplication; retrieval disuse is insufficient. '
    'For merge/split require justified identity and complete hardlink allocation. Return only approval '
    'and its source-bound reason; never repair or rewrite the proposal.'
)


def proposal_schema():
    operation = plan_schema()['properties']['operations']['items']
    text = {'type': 'string', 'minLength': 1}
    # A model never chooses publication provenance. Fix the placeholder at the
    # wire boundary so a source cannot become an ambiguous concatenated ID list.
    for node in operation['properties']['nodes']['items']['anyOf']:
        structured = 'participants' in node['properties']
        node['properties']['kind'] = {'type': 'string', 'enum': list(
            STRUCTURED_INDEX_KINDS if structured else
            (kind for kind in INDEX_KINDS if kind not in STRUCTURED_INDEX_KINDS))}
        for field in ('id', 'label'):
            node['properties'][field] = dict(text)
        if structured:
            node['properties']['participants']['minItems'] = 2
            node['properties']['participants']['items']['properties'] = {
                'node_id': dict(text), 'role': dict(text)}
        node['properties']['source'] = {'type': 'string', 'const': 'qa-answer'}
    edge = operation['properties']['edges']['items']['properties']
    for field in ('id', 'source_id', 'target_id'):
        edge[field] = dict(text)
    edge.update(relation={'type': 'string', 'enum': list(EXPLORATION_RELATIONS)},
                status={'type': 'string', 'enum': list(RECORD_STATUSES)},
                source={'type': 'string', 'const': 'qa-answer'},
                weight={'type': 'number', 'minimum': 0, 'maximum': 1},
                confidence={'type': 'number', 'minimum': 0, 'maximum': 1})
    link = operation['properties']['hardlinks']['items']['properties']
    for field in ('id', 'abstract_id', 'target_id'):
        link[field] = dict(text)
    link['target_kind'] = {'type': 'string', 'enum': ['concept', 'episode']}
    return _object({'items': {'type': 'array', 'maxItems': 8, 'items': _object({
        'id': dict(text),
        'depends_on': {'type': 'array', 'items': dict(text)},
        'evidence_refs': {'type': 'array', 'minItems': 1, 'items': _object({
            'target_kind': {'type': 'string', 'enum': ['concept', 'episode']},
            'target_id': dict(text)})},
        'change': operation})}, 'reason': {'type': 'string'}})


def _reuse_terms(text):
    """Cheap multilingual retrieval hints, never an identity or semantic test."""
    text = unicodedata.normalize('NFKC', text).casefold()
    result = set()
    stop = {'the', 'and', 'this', 'that', 'what', 'which', 'does', 'with', 'from', 'have', 'has', 'are'}
    for token in re.findall(r'[a-z0-9_]+|[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+', text):
        if token.isascii():
            if len(token) > 1 and token not in stop:
                result.add(token)
        else:
            result.add(token)
            for width in (2, 3):
                result.update(token[index:index + width] for index in range(len(token) - width + 1))
    return result


def _reuse_candidates(nodes, visible, selected, event, *, limit=8):
    """Return complete, authorized definitions within a bounded lexical shortlist.

    A small authorized catalogue can be shown in full. Larger catalogues need
    positive lexical overlap; omitted candidates remain explicit unknowns.
    Structural participants travel with their definition and consume the cap.
    """
    query = _reuse_terms('\n'.join([*event.questions, event.answer,
        *(row['name'] for row in event.source_pack['concepts'])]))
    ranked = []
    small = len(visible) <= limit
    for identifier in visible - selected:
        node = nodes[identifier]
        description = node.structure['description'] if node.structure else node.description
        terms = _reuse_terms(node.label + '\n' + description)
        score = sum(len(value) for value in query & terms)
        if score or small:
            ranked.append((-score, identifier))
    added, roots = set(), []
    for _, identifier in sorted(ranked):
        closure, pending = set(), [identifier]
        while pending:
            current = pending.pop()
            if current in closure or current not in visible:
                continue
            closure.add(current)
            structure = nodes[current].structure
            if structure:
                references = {row['node_id'] for row in structure['participants']}
                if not references <= visible:
                    closure = None
                    break
                pending.extend(references - closure)
        if closure is None or len((added | closure) - selected) > limit:
            continue
        added.update(closure - selected)
        roots.append(identifier)
    return added, {'strategy': 'lexical_with_small_authorized_catalogue_fallback',
        'limit': limit, 'selected_candidate_ids': roots, 'selected_definition_count': len(added),
        'authorized_catalogue_size': len(visible), 'omitted_definition_count': len(visible - selected - added),
        'catalogue_complete': visible <= selected | added,
        'semantic_search_complete': False}


def navigation_context(snapshot, event, source_view, *, orphan_sources=None):
    """Only complete, authorized, source-rooted L1 neighborhoods are mutable."""
    pack = event.source_pack
    supplied = ({('concept', row['id']) for row in pack['concepts']}
                | {('episode', row['id']) for row in pack['episodes']})
    if not supplied:
        raise ValueError('No published L2 evidence was captured; maintenance is deferred')
    authorized = ({('concept', row.id) for row in source_view.concepts()}
                  | {('episode', row.id) for row in source_view.episodes()})
    if not supplied <= authorized:
        raise ValueError('Answer evidence exceeds the authorized source view')
    nodes = {row.id: row for row in snapshot.index_nodes()}
    links, edges = list(snapshot.hardlinks()), list(snapshot.exploration_edges())
    owners = {}
    for row in links:
        owners.setdefault(row.abstract_id, set()).add((row.target_kind, row.target_id))
    # An approved definition can outlive a rejected hardlink. Its separately
    # verified publication receipt retains source authority for later repair.
    for identifier, targets in (orphan_sources or {}).items():
        if identifier not in owners:
            owners[identifier] = set(targets)
    visible = {key for key, targets in owners.items() if targets and targets <= authorized}
    mutable = {key for key, targets in owners.items() if targets and targets <= supplied}
    # A private/mixed-scope neighbor cannot leak through an incident-edge packet.
    for edge in edges:
        if edge.source_id in mutable and edge.target_id not in visible:
            mutable.discard(edge.source_id)
        if edge.target_id in mutable and edge.source_id not in visible:
            mutable.discard(edge.target_id)
    selected = set(mutable)
    selected_edges = [row for row in edges if row.source_id in mutable or row.target_id in mutable]
    for edge in selected_edges:
        selected.update((edge.source_id, edge.target_id))
    # Structural dependants must be visible to remove or replace their participants.
    changed = True
    while changed:
        changed = False
        for identifier, node in nodes.items():
            references = {p['node_id'] for p in node.structure['participants']} if node.structure else set()
            if identifier in selected or references & mutable:
                if not ({identifier} | references) <= visible:
                    mutable -= references
                    continue
                extra = {identifier} | references
                if not extra <= selected:
                    selected |= extra
                    changed = True
    reusable, reuse_audit = _reuse_candidates(nodes, visible, selected, event)
    selected.update(reusable)
    selected_links = [row for row in links if row.abstract_id in mutable]
    return {'event_id': event.id, 'base_version': event.base_version,
            'navigation_revision': snapshot.version, 'domain': event.domain, 'scopes': event.scopes,
            'questions': event.questions, 'answer': event.answer, 'gaps': event.gaps,
            'source_pack': semantic_source_pack(event, include_associations=False),
            'mutable_node_ids': sorted(mutable),
            'read_only_reuse_node_ids': sorted(reusable - mutable),
            'reuse_candidate_selection': reuse_audit,
            'navigation': {'index_nodes': [asdict(nodes[key]) for key in sorted(selected)],
                           'exploration_edges': [asdict(row) for row in selected_edges],
                           'hardlinks': [asdict(row) for row in selected_links]},
            'history': [row for row in snapshot.processed_history()
                        if set(row['source_ids']) & mutable or set(row['result_ids']) & mutable]}


def _validate_items(proposal, context):
    if (not isinstance(proposal, dict) or set(proposal) != {'items', 'reason'}
            or not isinstance(proposal['reason'], str) or not proposal['reason'].strip()
            or not isinstance(proposal['items'], list) or len(proposal['items']) > 8):
        raise ValueError('Invalid QA navigation proposal')
    allowed_targets = {(kind, row['record']['id'])
        for kind, table in (('concept', 'concepts'), ('episode', 'episodes'))
        for row in context['source_pack'][table]}
    mutable = set(context['mutable_node_ids'])
    allowed_links = {row['id'] for row in context['navigation']['hardlinks']}
    allowed_edges = {row['id'] for row in context['navigation']['exploration_edges']}
    items, previous, creators = [], set(), {}
    visible_nodes = {row['id'] for row in context['navigation']['index_nodes']}
    for item in proposal['items']:
        if (not isinstance(item, dict) or set(item) != {'id', 'depends_on', 'evidence_refs', 'change'}
                or not isinstance(item['id'], str) or not item['id'].strip() or item['id'] in previous
                or not isinstance(item['depends_on'], list)
                or len(set(item['depends_on'])) != len(item['depends_on'])
                or not set(item['depends_on']) <= previous):
            raise ValueError('Proposal IDs must be unique and dependencies earlier in the same proposal')
        if (not isinstance(item['evidence_refs'], list) or not item['evidence_refs']
                or any(not isinstance(ref, dict) or set(ref) != {'target_kind', 'target_id'}
                       or (ref['target_kind'], ref['target_id']) not in allowed_targets
                       for ref in item['evidence_refs'])):
            raise ValueError('Every proposal item requires existing supplied source targets')
        op = item['change']
        required = set(plan_schema()['properties']['operations']['items']['properties'])
        if not isinstance(op, dict) or set(op) != required:
            raise ValueError('Invalid QA navigation operation')
        if not set(op['source_ids']) <= mutable or not set(op['remove_hardlink_ids']) <= allowed_links \
                or not set(op['remove_edge_ids']) <= allowed_edges:
            raise ValueError('QA operation changes hidden or incomplete navigation')
        if any((row['target_kind'], row['target_id']) not in allowed_targets for row in op['hardlinks']):
            raise ValueError('New hardlink target is outside the independently supplied source candidates')
        if op['operation'] == 'add' and sum(len(op[key]) for key in ('nodes', 'edges', 'hardlinks')) != 1:
            raise ValueError('An add item must isolate one definition, edge or hardlink')
        # Validate constructors before allowing a model approval to authorize them.
        links = [HardLink(**row) for row in op['hardlinks']]
        edges = [ExplorationEdge(**row) for row in op['edges']]
        references = {row.abstract_id for row in links}
        for edge in edges:
            references.update((edge.source_id, edge.target_id))
        for row in op['nodes']:
            node = _node(row)
            if node.structure:
                references.update(participant['node_id'] for participant in node.structure['participants'])
        outputs = {row['id'] for row in op['nodes']}
        if not references <= visible_nodes | set(creators) | outputs:
            raise ValueError('Navigation item references an unseen abstract identity')
        needed = {creators[key] for key in references if key in creators}
        if not needed <= set(item['depends_on']):
            raise ValueError('References to proposed nodes require explicit proposal dependencies')
        for key in outputs:
            creators[key] = item['id']
        items.append(item)
        previous.add(item['id'])
    return items


def _review_context(context, item, dependencies):
    """Keep complete cited records and endpoint closures, never text slices."""
    pack = context['source_pack']
    pairs = {(row['target_kind'], row['target_id']) for row in item['evidence_refs']}
    for candidate in [item, *dependencies]:
        change = candidate['change']
        pairs.update((row['target_kind'], row['target_id']) for row in change['hardlinks'])
        sources = set(change['source_ids'])
        pairs.update((row['target_kind'], row['target_id']) for row in context['navigation']['hardlinks']
                     if row['abstract_id'] in sources)
        pairs.update((row['target_kind'], row['target_id']) for row in candidate['evidence_refs'])
    selected = []
    for row in pack['associations']:
        association = row['record']
        if ('concept', association['concept_id']) in pairs or ('episode', association['episode_id']) in pairs:
            selected.append(row)
    for row in selected:
        pairs.update((('concept', row['record']['concept_id']), ('episode', row['record']['episode_id'])))
    projected = {**pack, 'associations': selected,
        'concepts': [row for row in pack['concepts'] if ('concept', row['record']['id']) in pairs],
        'episodes': [row for row in pack['episodes'] if ('episode', row['record']['id']) in pairs]}
    return {**context, 'source_pack': projected}


def _window_event(event, pack):
    return SimpleNamespace(**{key: getattr(event, key) for key in
        ('id', 'base_version', 'domain', 'scopes', 'questions', 'answer', 'gaps')}, source_pack=pack)


def _window_items(items, context, event_id, ordinal):
    """Namespace only newly declared identities, keeping existing graph refs exact."""
    items = deepcopy(items)
    prefix = f'qa-{event_id}-w{ordinal:06d}-'
    existing = {table: {row['id'] for row in context['navigation'][table]}
                for table in ('index_nodes', 'exploration_edges', 'hardlinks')}
    node_ids = {row['id']: prefix + row['id'] for item in items for row in item['change']['nodes']
                if row['id'] not in existing['index_nodes']}
    for item in items:
        item['id'] = f"w{ordinal:06d}-" + item['id']
        item['depends_on'] = [f'w{ordinal:06d}-' + value for value in item['depends_on']]
        for row in item['change']['nodes']:
            row['id'] = node_ids.get(row['id'], row['id'])
            for participant in row.get('participants', ()):
                participant['node_id'] = node_ids.get(participant['node_id'], participant['node_id'])
            # Native serialized structured nodes can carry their participants in description.
            node = _node(row)
            if node.structure and 'participants' not in row:
                from .types import IndexNode
                structure = node.structure
                for participant in structure['participants']:
                    participant['node_id'] = node_ids.get(participant['node_id'], participant['node_id'])
                row['description'] = IndexNode.structured(row['id'], row['label'], row['kind'],
                    participants=structure['participants'], direction=structure['direction'],
                    description=structure['description']).description
        for row in item['change']['edges']:
            if row['id'] not in existing['exploration_edges']:
                row['id'] = prefix + row['id']
            for key in ('source_id', 'target_id'):
                row[key] = node_ids.get(row[key], row[key])
        for row in item['change']['hardlinks']:
            if row['id'] not in existing['hardlinks']:
                row['id'] = prefix + row['id']
            row['abstract_id'] = node_ids.get(row['abstract_id'], row['abstract_id'])
    return items


class QANavigationWorker:
    def __init__(self, queue, repository, planner, reviewer, *, review_concurrency=1):
        if queue.lane != 'l1':
            raise ValueError('QA navigation requires its independent L1 queue')
        if getattr(planner, 'purpose', 'main_extraction') != 'main_extraction' \
                or getattr(reviewer, 'purpose', 'main_review') != 'main_review':
            raise ValueError('QA navigation needs independent main planning and review purposes')
        self.queue, self.repository = queue, repository
        self.planner, self.reviewer = planner, reviewer
        from .review_parallel import validate_review_concurrency
        self.review_concurrency = validate_review_concurrency(review_concurrency)
        self.source_view = None
        self.captured_source_view = None

    def _verify_capture(self, event, base_store):
        """Authenticate the full event against its original immutable source view."""
        event.verify_sources(base_store)
        if self.captured_source_view is not None:
            captured = self.captured_source_view(event)
        else:
            if event.association_revision != 0:
                raise ValueError('Captured Association revision requires an authenticated historical view')
            captured = base_store
        event.verify_sources(captured, check_associations=True)

    @staticmethod
    def _verify_current_evidence(event, source, context):
        # Current L1 packets contain complete C/E facts and no Association facts.
        # A future Association-bearing packet must retain the stronger check.
        event.verify_sources(source, check_associations=bool(context['source_pack']['associations']))

    def _review_item(self, identifier, stage, context, items, position, *, preflight=False):
        item = items[position]
        dependencies = [other for other in items if other['id'] in item['depends_on']]
        request = {'task': 'review_answer_navigation', '_system_prompt': REVIEW_PROMPT,
            '_output_schema': _object({'approved': {'type': 'boolean'}, 'reason': {'type': 'string'}}),
            **{key: value for key, value in _review_context(context, item, dependencies).items()
               if not key.startswith('_') and key != 'task'},
            'item': item, 'dependencies': dependencies}
        if preflight:
            check_model_request(self.reviewer, request)
        return self.queue.step(identifier, stage, request, self.reviewer)

    def _orphan_sources(self, snapshot, event, source):
        linked = {row.abstract_id for row in snapshot.hardlinks()}
        result = {}
        for node in snapshot.index_nodes():
            if node.id in linked or not node.source.startswith('qa-answer:'):
                continue
            try:
                _, event_id, item_id = node.source.split(':', 2)
                previous = self.queue.event(event_id)
                if previous.base_version != event.base_version or previous.domain != event.domain:
                    continue
                publication = self.queue.saved(event_id, 'publication')
                proposed = self.queue.saved(event_id, 'proposal')
                if proposed is None:
                    proposed = self.queue.saved(event_id, 'window_proposals')
                if publication is None or proposed is None:
                    continue
                receipt = publication['response']
                if snapshot.version <= receipt['previous_version'] or not self.repository.matches_publication(
                        base_version=event.base_version, previous_version=receipt['previous_version'],
                        plan=receipt['plan'], review=receipt['review']):
                    continue
                if not any(asdict(_node(raw)) == asdict(node) for operation in receipt['plan']['operations']
                           for raw in operation['nodes']):
                    continue
                item = next(row for row in proposed['response']['items'] if row['id'] == item_id)
                targets = {(row['target_kind'], row['target_id']) for row in item['evidence_refs']}
                original = {(kind, row['id']): row for kind, table in (('concept', 'concepts'), ('episode', 'episodes'))
                            for row in previous.source_pack[table]}
                for kind, identifier in targets:
                    current = (source.get_concept if kind == 'concept' else source.get_episode)(identifier)
                    if asdict(current) != original[(kind, identifier)]:
                        raise ValueError('Approved orphan source changed')
                result[node.id] = targets
            except (KeyError, ValueError, TypeError, StopIteration, UnknownOutcomeError):
                continue
        return result

    def _run_windowed(self, identifier, event, snapshot, source, base_store, context):
        """Finish one complete window, checkpoint it, and publish only after all windows.

        Each window sees the pinned original L1 neighborhood. Previously staged
        definitions are not semantic context, and no cross-window fusion is claimed.
        """
        saved = self.queue.saved(identifier, 'window_manifest')
        models = {'planner': _model_binding(self.planner), 'reviewer': _model_binding(self.reviewer)}
        orphan_sources = self._orphan_sources(snapshot, event, source)
        def request_for(part, ordinal, total):
            selected = navigation_context(snapshot, _window_event(event, part), source,
                                           orphan_sources=orphan_sources)
            selected['window'] = window_metadata(event.source_pack, part, ordinal, total)
            selected['window']['prior_window_definitions_supplied'] = False
            return {'task': 'propose_answer_navigation', '_system_prompt': PLAN_PROMPT,
                    '_output_schema': proposal_schema(), **selected}
        if saved is None:
            count = sum(len(event.source_pack[key]) for key in ('concepts', 'episodes', 'associations'))
            parts = partition_source_pack(event.source_pack,
                lambda part: check_model_request(self.planner, request_for(part, count, count)),
                repeat_episode_ids=[row['id'] for row in event.source_pack['episodes']]
                    if len(event.source_pack['episodes']) == 1 else ())
            manifest = {'version': 1, 'navigation_revision': snapshot.version,
                        'source_pack_sha256': digest(event.source_pack), 'models': models, 'parts': parts}
            self.queue.checkpoint(identifier, 'window_manifest', manifest)
        else:
            manifest = saved['response']
        if (manifest['navigation_revision'] != snapshot.version
                or manifest['source_pack_sha256'] != digest(event.source_pack) or manifest['models'] != models):
            raise ValueError('Windowed navigation head or source changed; no automatic re-proposal')
        parts = manifest['parts']
        results, current = [], snapshot
        for ordinal, part in enumerate(parts):
            stage = f'window-{ordinal:06d}'
            completed = self.queue.saved(identifier, stage + '-result')
            if completed is not None:
                result = completed['response']
                if result['operations']:
                    document = apply_plan(current, {'operations': result['operations'], 'reason': result['reason']})
                    current = NavigationSnapshot(base_store, snapshot.version, event.base_version, document, [])
                results.append(result)
                continue
            request = request_for(part, ordinal, len(parts))
            check_model_request(self.planner, request)
            proposal = self.queue.step(identifier, stage + '-proposal', request, self.planner)
            items = _window_items(_validate_items(proposal, request), request, event.id, ordinal)
            for item in items:
                for record in [*item['change']['nodes'], *item['change']['edges']]:
                    record['source'] = f"qa-answer:{event.id}:{item['id']}"
            accepted, rejected, deferred, reviews, operations = set(), {}, {}, {}, []
            from .review_parallel import ReviewCalls
            with ReviewCalls(len(items), lambda position: self._review_item(identifier,
                    stage + f'-review-{position:03d}', request, items, position, preflight=True),
                    self.review_concurrency) as pending:
                for position, item in enumerate(items):
                    if not set(item['depends_on']) <= accepted:
                        destination = deferred if set(item['depends_on']) & set(deferred) else rejected
                        destination[item['id']] = 'A required proposal was not accepted'
                        continue
                    try:
                        review = pending.get(position,
                            ready=lambda index: set(items[index]['depends_on']) <= accepted)
                    except TokenBudgetError as error:
                        deferred[item['id']] = str(error)
                        continue
                    if (not isinstance(review, dict) or set(review) != {'approved', 'reason'}
                            or type(review['approved']) is not bool or not isinstance(review['reason'], str)
                            or not review['reason'].strip()):
                        raise ValueError('Invalid independent item review')
                    reviews[item['id']] = review
                    if not review['approved']:
                        rejected[item['id']] = review['reason']
                        continue
                    try:
                        document = apply_plan(current, {'operations': [item['change']], 'reason': proposal['reason']})
                    except (KeyError, TypeError, ValueError) as error:
                        rejected[item['id']] = f'Invalid structural dependency: {type(error).__name__}'
                        continue
                    current = NavigationSnapshot(base_store, snapshot.version, event.base_version, document, [])
                    operations.append(item['change'])
                    accepted.add(item['id'])
            result = {'items': items, 'reason': proposal['reason'], 'operations': operations,
                'accepted': sorted(accepted), 'rejected': rejected, 'deferred': deferred, 'reviews': reviews}
            self.queue.checkpoint(identifier, stage + '-result', result)
            results.append(result)
            if ordinal + 1 < len(parts):
                outcome = {'event_id': identifier, 'status': 'window_pending',
                           'completed_windows': ordinal + 1, 'total_windows': len(parts), 'version': snapshot.version}
                self.queue.requeue(identifier, outcome)
                return outcome
        accepted = sorted(key for row in results for key in row['accepted'])
        rejected = {key: value for row in results for key, value in row['rejected'].items()}
        deferred = {key: value for row in results for key, value in row['deferred'].items()}
        operations = [operation for row in results for operation in row['operations']]
        items = [item for row in results for item in row['items']]
        reviews = {key: value for row in results for key, value in row['reviews'].items()}
        reason = 'Independently planned complete source windows; no cross-window semantic fusion.'
        self.queue.checkpoint(identifier, 'window_proposals', {'items': items, 'reason': reason})
        outcome = {'event_id': identifier, 'accepted': accepted, 'rejected': rejected, 'deferred': deferred,
                   'version': snapshot.version, 'completed_windows': len(parts), 'total_windows': len(parts)}
        if operations:
            self._verify_capture(event, base_store)
            if self.source_view is not None:
                source = self.source_view(event)
            self._verify_current_evidence(event, source, context)
            plan = {'operations': operations, 'reason': reason + '\nQA evidence receipt: ' + digest({
                'event_id': event.id, 'source_pack': event.source_pack, 'reviews': reviews})}
            review = {'approved': True, 'reason': 'Independently approved item subset: ' + ','.join(accepted)}
            self.queue.checkpoint(identifier, 'publication', {
                'previous_version': snapshot.version, 'plan': plan, 'review': review})
            outcome['version'] = self.repository.publish(snapshot, plan, review)
        outcome['status'] = 'completed' if accepted or not items else 'deferred' if deferred else 'rejected'
        self.queue.finish(identifier, outcome['status'], outcome)
        return outcome

    def run_once(self, base_store, *, base_version, allowed_scopes=None, domain=None):
        claimed = self.queue.claim()
        if claimed is None:
            return None
        identifier, event = claimed
        try:
            check_event_scope(event, base_version=base_version, allowed_scopes=allowed_scopes, domain=domain)
            self._verify_capture(event, base_store)
            snapshot = self.repository.snapshot(base_store, base_version=base_version)
            if self.source_view is not None:
                source = self.source_view(event)
            elif event.scopes is not None:
                from .maintenance import _source_scope_view
                source = _source_scope_view(snapshot, event.scopes)
            else:
                source = base_store
            # A proved already-committed L1 result is recovered even if the
            # independent Association lane changed a cited edge afterwards.
            event.verify_sources(source)
            prepared = self.queue.saved(identifier, 'publication')
            if prepared is not None:
                proof = prepared['response']
                if self.repository.matches_publication(base_version=base_version,
                        previous_version=proof['previous_version'], plan=proof['plan'], review=proof['review']):
                    result = {'status': 'completed', 'version': proof['previous_version'] + 1,
                              'recovered_publication': True, 'event_id': identifier}
                    self.queue.finish(identifier, 'completed', result)
                    return result
            context = navigation_context(snapshot, event, source,
                orphan_sources=self._orphan_sources(snapshot, event, source))
            self._verify_current_evidence(event, source, context)
            request = {
                'task': 'propose_answer_navigation', '_system_prompt': PLAN_PROMPT,
                '_output_schema': proposal_schema(), **context}
            windowed = self.queue.saved(identifier, 'window_manifest') is not None
            if not windowed:
                try:
                    check_model_request(self.planner, request)
                except TokenBudgetError:
                    windowed = True
            if windowed:
                return self._run_windowed(identifier, event, snapshot, source, base_store, context)
            proposal = self.queue.step(identifier, 'proposal', request, self.planner)
            items = deepcopy(_validate_items(proposal, context))
            for item in items:
                for record in [*item['change']['nodes'], *item['change']['edges']]:
                    record['source'] = f"qa-answer:{event.id}:{item['id']}"
            accepted, rejected, deferred, reviews, operations = set(), {}, {}, {}, []
            current = snapshot
            from .review_parallel import ReviewCalls
            with ReviewCalls(len(items), lambda position: self._review_item(identifier,
                    f'review-{position:03d}', context, items, position), self.review_concurrency) as pending:
                for position, item in enumerate(items):
                    if not set(item['depends_on']) <= accepted:
                        if set(item['depends_on']) & set(deferred):
                            deferred[item['id']] = 'A required proposal was deferred'
                        else:
                            rejected[item['id']] = 'A required proposal was rejected'
                        continue
                    try:
                        review = pending.get(position,
                            ready=lambda index: set(items[index]['depends_on']) <= accepted)
                    except TokenBudgetError as error:
                        deferred[item['id']] = str(error)
                        continue
                    if (not isinstance(review, dict) or set(review) != {'approved', 'reason'}
                            or type(review['approved']) is not bool or not isinstance(review['reason'], str)
                            or not review['reason'].strip()):
                        raise ValueError('Invalid independent item review')
                    reviews[item['id']] = review
                    if not review['approved']:
                        rejected[item['id']] = review['reason']
                        continue
                    try:
                        document = apply_plan(current, {'operations': [item['change']], 'reason': proposal['reason']})
                    except (KeyError, TypeError, ValueError) as error:
                        rejected[item['id']] = f'Invalid structural dependency: {type(error).__name__}'
                        continue
                    current = NavigationSnapshot(base_store, snapshot.version, base_version, document, [])
                    operations.append(item['change'])
                    accepted.add(item['id'])
            result = {'event_id': identifier, 'accepted': sorted(accepted), 'rejected': rejected, 'deferred': deferred,
                      'version': snapshot.version}
            if operations:
                self._verify_capture(event, base_store)
                if self.source_view is not None:
                    source = self.source_view(event)
                self._verify_current_evidence(event, source, context)
                # The existing repository persists plan/review atomically. Bind the exact
                # immutable event and per-item review decisions into that stored plan.
                plan = {'operations': operations, 'reason': proposal['reason'] + '\nQA evidence receipt: '
                        + digest({'event_id': event.id, 'source_pack': event.source_pack, 'reviews': reviews})}
                review = {'approved': True, 'reason': 'Independently approved item subset: ' + ','.join(sorted(accepted))}
                publication = {'previous_version': snapshot.version, 'plan': plan, 'review': review}
                if prepared is not None and prepared['response'] != publication:
                    raise ValueError('Publication head changed after review; no automatic re-proposal')
                self.queue.checkpoint(identifier, 'publication', publication)
                result['version'] = self.repository.publish(snapshot, plan, review)
            result['status'] = 'completed' if accepted or not items else 'deferred' if deferred else 'rejected'
            self.queue.finish(identifier, result['status'], result)
            return result
        except NotDispatchedOutcome as error:
            result = {'event_id': identifier, 'status': 'pending', 'stage': error.stage,
                      'reason': str(error), 'not_dispatched_receipt': error.receipt}
            self.queue.requeue(identifier, result)
            return result
        except RateLimitedOutcome as error:
            result = {'event_id': identifier, 'status': 'rate_limited', 'stage': error.stage,
                      'reason': str(error), 'failure_receipt': error.receipt}
            self.queue.requeue(identifier, result)
            return result
        except TokenBudgetError as error:
            result = {'event_id': identifier, 'status': 'deferred', 'reason': str(error)}
        except UnknownOutcomeError as error:
            result = {'event_id': identifier, 'status': 'uncertain', 'reason': str(error)}
        except Exception as error:
            result = {'event_id': identifier, 'status': 'failed', 'error_type': type(error).__name__}
        self.queue.finish(identifier, result['status'], result)
        return result
