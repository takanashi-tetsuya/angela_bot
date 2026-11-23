"""Versioned, program-owned inventory of model tasks and validation boundaries.

Request-specific JSON Schema remains next to its task implementation: IDs and
dependency closures are bound there. This registry describes that wire contract
for operators and training exports; it never turns a successful reply into gold.
Unknown tasks are deliberately unclassified instead of being guessed by name.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json


REGISTRY_VERSION = 'sennmem-model-contracts-v1'


def _task(task, version, category, purposes, inputs, outputs, validation, authority,
          *, active=True):
    return {'task': task, 'contract_version': version, 'category': category,
            'purposes': list(purposes), 'input_fields': inputs, 'output_fields': outputs,
            'validation': validation, 'source_authority': authority, 'active': active,
            'normal_output_is_ground_truth': False}


_L2 = 'Only supplied published L2 records with exact IDs, hashes and source locators are source proof.'
_L1 = 'Visible L1 definitions are navigation context, never proof of concrete L2 facts.'
_CONTRACTS = {row['task']: row for row in (
    _task('ask_episode_questions', 'episode-questions-v1', 'initialization.question_generation',
          ('question_generation',),
          {'episode': 'One complete, published Episode ID and summary.'},
          {'questions': 'Array of one to three nonempty question strings.'},
          ['Strict schema; nonempty questions; duplicate questions removed mechanically.',
           'Checkpoint binds original Episode order, source, prompts and model configuration.'],
          'Episode summary is the question source; questions are triggers, not evidence.'),
    _task('answer_bootstrap_questions', 'bootstrap-answer-v1', 'initialization.source_answer',
          ('main_extraction',),
          {'questions': 'Questions from one Episode initialization item.',
           'source_pack': 'Complete authorized published L2 records and exact locators.'},
          {'answer': 'Source-grounded answer text.', 'unknown': 'Boolean: some requested answer is unavailable.',
           'support_refs': 'Array of supplied target_kind/target_id pairs.',
           'gaps': 'Array of question/reason objects identifying unanswered requested questions.'},
          ['Strict schema and exact supplied target IDs.',
           'Unknown answers require explicit question-bound gaps; answer is never new source proof.'], _L2),
    _task('explore_two_layer_memory', 'l1-node-exploration-v1', 'retrieval.node_exploration',
          ('exploration', 'lightweight'),
          {'current_node': 'Current complete L1 abstract node.',
           'neighbors': 'Visible neighboring nodes with semantic edges or structural bindings.',
           'context': 'This branch question, inherited path and bounded context.'},
          {'matches_goal': 'Boolean: include current node in the L1 target list for later hardlink activation.',
           'worth_exploring': 'Ordered visible neighboring abstract-node IDs to explore independently of matches_goal.',
           'questionable_edges': 'Array of visible semantic edge_id/reason observations.',
           'node_proposals': 'Array of operation/add-or-delete, node_id and reason observations; add uses null, delete uses a visible ID.'},
          ['Exactly four fields; actual JSON booleans; arrays may be empty.',
           'Dynamic schema and runtime require role-correct visible IDs; no binding IDs masquerade as edges.',
           'Target inclusion and continuation are independent; observations never authorize graph writes.'], _L1),
    _task('assess_exploration_frontier', 'l1-frontier-assessment-v1', 'retrieval.frontier_assessment',
          ('exploration', 'lightweight'),
          {'current_node': 'Current complete L1 node and inherited branch context.',
           'neighbors': 'One complete fragment of an oversized frontier; records are not truncated.'},
          {'worth_exploring': 'Ordered visible neighboring node IDs.',
           'questionable_edges': 'Array of visible semantic edge_id/reason observations.',
           'node_proposals': 'Array of advisory add/null or delete/visible-ID operation objects with reasons.'},
          ['Exactly three array fields; no target-membership decision in a fragment.',
           'Same visibility and advisory-only validation as node exploration.',
           'Program combines arrays, then obtains one separate current-node boolean decision.'], _L1),
    _task('propose_answer_navigation', 'answer-navigation-plan-v1', 'maintenance.l1_proposal',
          ('main_extraction',),
          {'questions': 'Captured questions, final answer and observed gaps as triggers.',
           'source_pack': 'Complete source-bound L2 records.',
           'navigation': 'Source-rooted mutable L1 neighborhood and reviewed change history.'},
          {'items': 'At most eight id/depends_on/evidence_refs/change items; change is add/delete/merge/split.',
           'reason': 'Proposal basis or reason for no changes.'},
          ['Every item cites supplied L2 target pairs and explicit dependencies.',
           'Add contains exactly one node, edge or hardlink; merge/split preserve complete source allocation.',
           'No L2 writes; independent items are reviewed and published separately.'], _L2),
    _task('review_answer_navigation', 'answer-navigation-review-v1', 'maintenance.l1_review',
          ('main_review',),
          {'item': 'One exact L1 item with complete dependency closure and independent L2 evidence.'},
          {'approved': 'Boolean approving this exact item.',
           'reason': 'Source-bound approval or rejection reason.'},
          ['Strict boolean schema; reviewer cannot repair or rewrite the proposal.',
           'Only approved items with approved dependencies survive structural/source checks and versioned publication.'], _L2),
    _task('plan_answer_associations', 'answer-association-plan-v1', 'maintenance.association_proposal',
          ('main_extraction',),
          {'source_pack': 'Authorized complete existing Concepts, Episodes and relevant Associations.',
           'questions': 'Final answer/questions/gaps are triggers only.'},
          {'operations': 'At most eight id/operation/association/association_id/reason_code/reason/source_refs objects.',
           'reason': 'Source-bound plan basis or reason for no changes.'},
          ['Only add/delete between existing Concept/Episode IDs.',
           'Add must be supported membership; deletion needs unsupported membership, wrong referent or a retained duplicate.',
           'No Concept/Episode/L1 writes; each operation has independent review.'], _L2),
    _task('review_answer_association', 'answer-association-review-v1', 'maintenance.association_review',
          ('main_review',),
          {'operation': 'One exact Association operation and complete endpoint/source closure.'},
          {'id': 'Unchanged operation ID.', 'approved': 'Boolean approving this exact operation.',
           'reason': 'Independent source-bound verdict.', 'source_refs': 'Exact supplied source references.'},
          ['Exact operation ID and source reference validation; no proposal repair.',
           'Independent Association sidecar revision and compare-and-swap publication.'], _L2),
    _task('plan_recall_requirements', 'recall-requirements-v1', 'retrieval.requirement_planning',
          ('main_extraction',),
          {'question': 'Question and role-preserving conversation for reference resolution only.'},
          {'requirements': 'Distinct nonempty id/text answer requirements.'},
          ['Explicit planning call only; strict schema and unique IDs.',
           'No answer, hidden premise or evidence generation.'], 'Conversation clarifies questions, never source proof.'),
    _task('adjudicate_recall_evidence', 'recall-evidence-adjudication-v1', 'retrieval.evidence_review',
          ('main_review',),
          {'requirements': 'Exact requested requirement IDs.',
           'evidence': 'Authorized Episode source_text with exact source locators.'},
          {'items': 'One requirement_id/status/quotes/reason judgment per requirement.',
           'identity_ambiguities': 'Source-bound group/episode/entity ambiguity observations.',
           'issues': 'Source-bound identity_ambiguity/evidence_conflict/other observations.'},
          ['Status is supported/insufficient/conflict/refuted; exact quoted spans/offsets/locators required.',
           'Every requirement exactly once; conflict requires distinct quotations.',
           'Structural validity and model approval do not establish semantic ground truth.'],
          'Only supplied Episode source_text proves an answer; navigation and summaries do not.'),
    _task('l1_batch_propose', 'l1-batch-propose-v2', 'initialization.l1_batch_proposal',
          ('main_extraction',),
          {'window': 'One planned window of complete published L2 semantic fields, including seeded Concept descriptions.',
           'source_units': 'Program-owned record/hash/field/value inventory; every field remains independently auditable.',
           'nodes': 'Reuse candidates plus every node hardlinked to the window, with structural participants.'},
          {'source_coverage': 'Every source unit has exact-quote facets represented by items or explicit deferred/not-indexable reasons.',
           'witnesses': 'A source-bound witness for every proposed hardlink, navigation link and structural participant.',
           'items': 'At most 48 new abstractions or reused nodes, each naming episode/concept/node references.',
           'uncovered': 'Episodes no item covers, each with a reason.'},
          ['Request-specific schema enumerates every wire reference; the prompt carries a short signature '
           'and the complete schema validates the reply locally.',
           'The program assigns every node, hardlink and edge ID and checks the additive plan with the '
           'navigation commit rules.',
           'Each Episode is covered or listed uncovered, never both. The 48-item bound is a transport bound, not completeness.',
           'Source unit claims are exhaustive by ID; exact quotes and link-local episode bindings are checked mechanically. '
           'This does not establish exhaustive semantic decomposition.',
           'Tier 0 language, name and dead-end findings are review warnings, never rejections or rewrites.'], _L2),
    _task('l1_batch_review', 'l1-batch-review-v2', 'initialization.l1_batch_review',
          ('main_review',),
          {'window': 'The exact window DATA the proposer saw.',
           'proposal': 'Proposal items as references, without proposer rationale, and their Tier 0 warnings.'},
          {'verdicts': 'Exactly one verdict per item: approval, generality, cited window records, a one-sentence '
                       'reason and, on approval, unsupported links to drop.',
           'coverage_verdicts': 'Exactly one independent source-side judgement per assigned unit, with quoted missing facets.',
           'witness_verdicts': 'Exactly one semantic judgement per assigned link witness; unsupported links must be dropped or rejected.'},
          ['Request-specific schema with mutually exclusive approval and rejection shapes; an approval cites '
           'at least one window record.',
           'Generality must fit the item kind; drops name only links the item has; a reused node cannot '
           'lose every link.',
           'Dependency groups share a review part; parts cover every item and source unit exactly once. Empty proposals still receive source-side review.',
           'The program excludes rejected items, structures whose participants did not survive, dropped links '
           'and edges to removed nodes; it never repairs or rewrites the proposal.',
           'Rejections and coverage gaps are normal warnings, never rerolls.'], _L2),
    _task('l1_canonicalize', 'sennmem-l1-canonicalize-v1', 'initialization.l1_canonicalization',
          ('main_extraction',),
          {'pairs': 'Bounded disjoint same-kind/scope abstract-node candidates; similarity only nominates pairs.',
           'sources': 'Complete direct L2 target dependency closure, original record hashes and semantic fields.',
           'context': 'Complete selected definitions, participants and incident navigation links.'},
          {'decisions': 'One same_definition/keep_distinct/uncertain decision per pair with cited L2 records.'},
          ['Identity kinds are excluded. Structured participants and direction must match.',
           'Positive decisions require direct L2 evidence from both nodes and a separate independent review.',
           'Input overflow fails before dispatch; no source truncation or threshold-based merge.'], _L2),
    _task('l1_canonicalize_review', 'sennmem-l1-canonicalize-review-v1', 'initialization.l1_canonicalization_review',
          ('main_review',),
          {'pairs': 'Exact proposed equivalence pairs and original definitions.',
           'sources': 'The same complete source-bound L2 semantic context.'},
          {'verdicts': 'Exactly one independent boolean approval per proposed equivalence with source evidence.'},
          ['Only independently approved pairs merge; keep all concrete L2 hardlink targets.',
           'Deterministic rewrites preserve participants and provenance, validate native graph invariants, '
           'and reject new cycles introduced by a merge.',
           'The original ledger is retained; every remapped node/link ID remains auditable.'], _L2),
    _task('plan_navigation_changes', 'observation-navigation-plan-v1', 'legacy.maintenance.l1_proposal',
          ('main_extraction',), {'observations': 'Source-bound retrieval observations and mutable L1 closure.'},
          {'operations': 'Explicit add/delete/merge/split operation array.', 'reason': 'Plan basis.'},
          ['Existing reviewed navigation contract; disabled when answer-growth maintenance is configured.'], _L2, active=False),
    _task('review_navigation_changes', 'observation-navigation-review-v1', 'legacy.maintenance.l1_review',
          ('main_review',), {'plan': 'Exact observation-driven plan plus original source evidence.'},
          {'approved': 'Boolean approving the exact plan.', 'reason': 'Independent reason.'},
          ['Strict approval schema and source/version publication checks.'], _L2, active=False),
    _task('review_reusable_explanation', 'legacy-explanation-review-v1', 'legacy.extraction.explanation_review',
          ('main_review',), {'candidates': 'Published Concept groups and complete source context batches.'},
          {'decisions': 'Each candidate_id/reusable boolean/reason exactly once.'},
          ['Historical exhaustive builder only; no frequency filter in answer-growth initialization.'], _L2, active=False),
)}


def contract_for(task):
    """Return detached metadata; unknown task names have no implied contract."""
    value = _CONTRACTS.get(task) if isinstance(task, str) else None
    return deepcopy(value) if value is not None else None


def registered_contracts():
    return tuple(deepcopy(_CONTRACTS[name]) for name in sorted(_CONTRACTS))


def contract_metadata(task, schema=None):
    """Bind a known task to the exact request-specific schema without secrets."""
    value = contract_for(task)
    if value is None:
        return None
    value['registry_version'] = REGISTRY_VERSION
    if schema is not None:
        if not isinstance(schema, dict):
            raise ValueError('An output schema must be an object')
        encoded = json.dumps(schema, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode()
        value['output_schema_sha256'] = hashlib.sha256(encoded).hexdigest()
    return value
