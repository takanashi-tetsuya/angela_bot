"""Layer-one branch exploration, stable hard links, then layer-two diffusion."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from concurrent.futures import wait
from contextlib import nullcontext
import hashlib
import json
import re
import threading

from .concurrency import bounded_call, finish_decisions, submit_decision, validate_concurrency
from .diffusion import spread_activation
from .dag_diffusion import spread_activation_dag
from .navigation import build_navigation
from .policies import FixedPolicy, unit
from .types import EXPLORATION_RELATIONS
from .execution import ExecutionStopped, get_current_execution


def validate_diffusion_options(diffusion_mode='dag', diffusion_hops=None, diffusion_budget=None):
    """Reject obsolete DAG caps before any model navigation can be dispatched."""
    if diffusion_mode not in ('dag', 'legacy'):
        raise ValueError("diffusion_mode must be 'dag' or 'legacy'")
    if diffusion_mode == 'dag':
        if diffusion_hops is not None or diffusion_budget is not None:
            raise ValueError('DAG diffusion has no hops or expansion cap; use diffusion_mode=legacy for bounded replay')
        return None, None
    hops = 4 if diffusion_hops is None else diffusion_hops
    budget = 1000 if diffusion_budget is None else diffusion_budget
    for name, value in (('diffusion_hops', hops), ('diffusion_budget', budget)):
        if type(value) is not int or value < 0:
            raise ValueError(f'{name} must be a nonnegative integer in legacy mode')
    return hops, budget


def normalize_intent(intent):
    aliases = {"等價": "equivalent", "相反": "opposite"}
    names = {name.casefold(): name for name in EXPLORATION_RELATIONS}
    result = aliases.get(intent, names.get(str(intent).casefold()))
    if result is None:
        raise ValueError(f"Choose an explicit intent from {EXPLORATION_RELATIONS}")
    return result


def infer_intent(question):
    """Small transparent lexical baseline, not a trained question encoder."""
    for intent, terms in [("Who", ("誰", "谁", "who")), ("When", ("何時", "何时", "什麼時候", "什么时候", "when")),
                          ("Where", ("哪裡", "哪里", "何處", "何处", "where")),
                          ("Why", ("為何", "为何", "為什麼", "为什么", "why")),
                          ("opposite", ("相反", "opposite"))]:
        if any(term in question.casefold() for term in terms):
            return intent
    return "equivalent"


@dataclass
class ExplorationContext:
    question: str
    intent: str
    current_id: str
    branch_id: str = "root"
    parent_id: str | None = None
    path: list[str] = field(default_factory=list)
    edge_path: list[str] = field(default_factory=list)
    navigation_path: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    candidates: dict[str, float] = field(default_factory=dict)
    evidence: dict[str, dict] = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    activation: float = 1.
    root_seed_id: str = ""

    def fork(self, branch_id, current_id, edge_id, activation, *, navigation=None):
        child = deepcopy(self)
        child.parent_id, child.branch_id = self.branch_id, branch_id
        child.current_id, child.activation = current_id, activation
        child.path.append(current_id)
        if edge_id is not None:
            child.edge_path.append(edge_id)
        if navigation is not None:
            child.navigation_path.append(deepcopy(navigation))
        return child

    def to_dict(self):
        return asdict(self)


class MemoryEngine:
    def __init__(self, store, policy=None, *, concurrency=1):
        self.store, self.policy = store, policy or FixedPolicy()
        self.concurrency = validate_concurrency(concurrency)

    def retrieve(self, question, *, intent=None, seeds=None, scope=None, max_expansions=32,
                 max_branches=16, max_depth=3, candidate_threshold=.5, top_k=10,
                 diffusion_damping=.85, diffusion_mode='dag', diffusion_hops=None, diffusion_budget=None,
                 context=None, execution=None, min_seed_expansions=1, **entry_options):
        """Explore L1 and activate every hardlink of each selected candidate.

        No per-L1-node target limit applies. ``top_k`` limits returned Episodes
        only. DAG diffusion exhausts its finite strongest-path frontier; L1
        exploration and whole-request cancellation retain their own limits.
        """
        if set(entry_options) - {"seed_budget"}:
            raise TypeError("Unknown graph entry option")
        seed_limit = entry_options.get("seed_budget", 4)
        if type(seed_limit) is not int or seed_limit < 1:
            raise ValueError("seed_budget must be a positive integer")
        diffusion_hops, diffusion_budget = validate_diffusion_options(
            diffusion_mode, diffusion_hops, diffusion_budget)
        if not isinstance(question, str) or not question.strip():
            raise ValueError('A nonempty question is required')
        for name, value in (('max_expansions', max_expansions), ('max_branches', max_branches),
                            ('max_depth', max_depth), ('top_k', top_k),
                            ('min_seed_expansions', min_seed_expansions)):
            if isinstance(value, bool) or not isinstance(value, int) or value < (0 if name == 'max_depth' else 1):
                raise ValueError(f'{name} has an invalid exploration budget')
        context = deepcopy(context or {})
        json.dumps(context, allow_nan=False)  # Public branch context never owns execution/SQL objects.
        execution = execution or get_current_execution()
        stop_reason = None

        def checkpoint():
            nonlocal stop_reason
            if execution is not None:
                try:
                    execution.checkpoint()
                except ExecutionStopped as error:
                    stop_reason = stop_reason or error.reason
                    return False
            return stop_reason is None

        candidate_threshold = unit(candidate_threshold, 'candidate_threshold')
        intent = normalize_intent(intent) if intent is not None else infer_intent(question)
        nodes = {node.id: node for node in self.store.index_nodes()}
        entry_method = "explicit_ids" if seeds is not None else "pq16"
        if seeds is None:
            from .pq16 import select_seeds
            seeds = select_seeds(self.store, question, limit=min(seed_limit, max_branches, max_expansions),
                                 scope=scope, exclude_ids=context.get("exclude_entry_ids", ()))
        else:
            seeds = dict(seeds)
        for node_id, strength in seeds.items():
            if node_id not in nodes:
                raise ValueError(f'Unknown layer-one seed: {node_id}')
            if scope is not None and nodes[node_id].scope != scope:
                raise ValueError('Selected seed is outside the requested scope')
            unit(strength, 'seed activation')
        seeds = {key: value for key, value in seeds.items() if value > 0}
        if len(seeds) > max_branches:
            raise ValueError('max_branches must cover all explicitly selected seeds')
        outgoing = build_navigation(nodes, self.store.exploration_edges())
        routing = {}
        if seeds and checkpoint():
            try:
                routing = self.policy.prepare(self.store, seeds, intent)
            except ExecutionStopped as error:
                stop_reason = error.reason
        processed_history = self.store.processed_history() if hasattr(self.store, 'processed_history') else []
        queue, offers, candidates, trace, forks, proposals = [], [], {}, [], [], []
        counter, expansions, workers, branch_limited, depth_limited = 0, 0, 0, False, False
        wave_count, active_decisions, observed_peak = 0, 0, 0
        decision_lock = threading.Lock()
        state_keys, duplicate_paths, cycle_paths, interrupted = set(), [], [], []
        by_seed = {identifier: 0 for identifier in seeds}
        created_by_seed = {identifier: 1 for identifier in seeds}
        quota = min(min_seed_expansions, max_expansions // max(1, len(seeds)),
                    max_branches // max(1, len(seeds)))

        def state_key(ctx):
            # A conservative equivalence: complete branch meaning and legal
            # continuations must agree. Node identity alone is never a key.
            value = ctx.to_dict()
            for key in ('branch_id', 'parent_id'):
                value.pop(key, None)
            for key in ('remaining_expansions', 'remaining_depth', 'remaining_branches'):
                value['data'].pop(key, None)
            value['remaining_depth'] = max_depth - (len(ctx.path) - 1)
            return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                             allow_nan=False, separators=(',', ':')).encode()).hexdigest()

        def decide(row):
            nonlocal active_decisions, observed_peak
            ctx, policy, edges, _ = row
            if execution is not None:
                execution.checkpoint()
            with decision_lock:
                active_decisions += 1
                observed_peak = max(observed_peak, active_decisions)
            try:
                with execution.activate() if execution is not None else nullcontext():
                    return policy.decide(ctx, edges, nodes)
            finally:
                with decision_lock:
                    active_decisions -= 1

        for node_id, strength in sorted(seeds.items()):
            ctx = ExplorationContext(question, intent, node_id, f'seed-{workers}', path=[node_id],
                                     root_seed_id=node_id, activation=float(strength), data=deepcopy(context))
            priority = float(strength)
            state_keys.add(state_key(ctx))
            queue.append((priority, counter, ctx, self.policy.fork()))
            counter += 1
            workers += 1
        while queue and expansions < max_expansions and checkpoint():
            wave, wave_by_seed = [], {identifier: 0 for identifier in seeds}
            while queue and len(wave) < min(self.concurrency, max_expansions - expansions):
                # Every eligible seed receives its basic quota before extra
                # priority expansions within those fair rounds.
                queue.sort(key=lambda row: (by_seed[row[2].root_seed_id] + wave_by_seed[row[2].root_seed_id] >= quota, -row[0], row[1]))
                _, _, ctx, policy = queue.pop(0)
                edges = list(outgoing[ctx.current_id])
                depth = len(ctx.path) - 1
                ctx.data['remaining_expansions'] = max_expansions - expansions - len(wave)
                ctx.data['remaining_depth'] = max_depth - depth
                ctx.data['remaining_branches'] = max_branches - workers
                if processed_history:
                    visible = {ctx.current_id, *(edge.target_id for edge in edges)}
                    ctx.data['processed_history'] = [deepcopy(row) for row in processed_history
                        if visible.intersection(row.get('source_ids', []) + row.get('result_ids', []))]
                wave.append((ctx, policy, edges, depth))
                wave_by_seed[ctx.root_seed_id] += 1
            wave_count += 1
            results, futures, failure = [], [], None
            try:
                for row in wave:
                    if not checkpoint():
                        break
                    if self.concurrency == 1:
                        try:
                            with execution.activate() if execution is not None else nullcontext():
                                results.append(bounded_call(lambda row=row: decide(row), concurrency=1))
                        except ExecutionStopped as error:
                            stop_reason = error.reason
                            results.append(error)
                            break
                    else:
                        with execution.activate() if execution is not None else nullcontext():
                            futures.append(submit_decision(lambda row=row: decide(row), concurrency=self.concurrency))
            except ExecutionStopped as error:
                stop_reason = stop_reason or error.reason
            finally:
                if futures:
                    wait(futures)  # No detached workers or retained contexts.
            # A stopped submission must still preserve all earlier completed
            # sibling results, in dispatch order, before ending the request.
            for future in futures:
                try:
                    results.append(future.result())
                except ExecutionStopped as error:
                    stop_reason = stop_reason or error.reason
                    results.append(error)
                except BaseException as error:
                    failure = failure or error
                    results.append(error)
            if failure is not None:
                raise failure
            for ctx, _, _, _ in wave[len(results):]:
                interrupted.append({"node_id": ctx.current_id, "path": list(ctx.path),
                                    "reason": stop_reason or "not_dispatched"})
            for (ctx, policy, edges, depth), decision in zip(wave, results):
                if isinstance(decision, BaseException):
                    interrupted.append({"node_id": ctx.current_id, "path": list(ctx.path),
                                        "reason": getattr(decision, "reason", type(decision).__name__)})
                    continue
                # Check before commit; preserve completed, valid observations
                # in the partial trace even if another call just hit a limit.
                may_extend = checkpoint()
                validator = getattr(policy, 'validate_decision', None)
                if validator is not None:
                    validator(decision)
                self._validate_decision(decision, edges)
                expansions += 1
                by_seed[ctx.root_seed_id] += 1
                score = ctx.activation * decision.candidate_score
                accepted = decision.matches_goal if decision.matches_goal is not None else score >= candidate_threshold
                if accepted:
                    candidates[ctx.current_id] = max(candidates.get(ctx.current_id, 0.), score)
                    ctx.candidates[ctx.current_id] = score
                permitted = {edge.id: edge for edge in edges}
                event = {'branch_id': ctx.branch_id, 'parent_id': ctx.parent_id, 'root_seed_id': ctx.root_seed_id,
                         'node_id': ctx.current_id, 'path': list(ctx.path), 'entry_depth': depth,
                         'edge_path': list(ctx.edge_path), 'activation': ctx.activation,
                         'navigation_path': deepcopy(ctx.navigation_path),
                         'candidate_score': decision.candidate_score, 'accepted_candidate': accepted,
                         'matches_goal': bool(accepted),
                         'worth_exploring': [permitted[identifier].target_id for identifier in decision.edge_ids],
                         'questionable_edges': deepcopy(decision.questionable_edges),
                         'node_proposals': deepcopy(decision.node_proposals),
                         'selected_edge_ids': list(dict.fromkeys(permitted[identifier].edge_id
                             for identifier in decision.edge_ids if permitted[identifier].edge_id is not None)),
                         'selected_navigation_ids': list(decision.edge_ids),
                         'selected_navigation': [permitted[identifier].to_dict() for identifier in decision.edge_ids],
                         'remaining_expansions': max_expansions - expansions,
                         'commit_after_stop': not may_extend, 'details': decision.details}
                ctx.history.append(deepcopy(event))
                trace.append(event)
                proposals.extend(deepcopy(decision.proposals))
                if not may_extend:
                    continue
                eligible = []
                for edge_rank, edge_id in enumerate(decision.edge_ids):
                    edge = permitted[edge_id]
                    if edge.target_id in ctx.path:
                        cycle_paths.append({'node_id': edge.target_id, 'from_node_id': ctx.current_id,
                                            'path': list(ctx.path), 'navigation_id': edge.id,
                                            'reason': 'same_path_cycle'})
                        continue
                    if depth >= max_depth:
                        depth_limited = True
                        continue
                    activation = ctx.activation * edge.weight * edge.confidence
                    child = ctx.fork('pending', edge.target_id, edge.edge_id, activation, navigation=edge.to_dict())
                    key = state_key(child)
                    if key in state_keys:
                        duplicate_paths.append({'node_id': edge.target_id, 'from_node_id': ctx.current_id,
                                                'navigation_id': edge.id, 'reason': 'equivalent_decision_state'})
                        continue
                    state_keys.add(key)
                    eligible.append((edge_rank, edge, child, key))
                # Score every eligible candidate before branch promotion. This
                # never lets early model ordering consume all branch slots.
                for edge_rank, edge, child, key in eligible:
                    if not checkpoint():
                        break
                    priority = ctx.activation / (edge_rank + 1)
                    offers.append((priority, counter, child, policy, edge))
                    counter += 1
            # All current-wave outputs are committed before promotion. Reserve
            # the basic quota's branch slots for other still-live seed trees.
            while offers and workers < max_branches and checkpoint():
                live = {row[2].root_seed_id for row in queue + offers}
                offers.sort(key=lambda row: (created_by_seed[row[2].root_seed_id] + wave_by_seed[row[2].root_seed_id] >= quota, -row[0], row[1]))
                chosen = None
                for index, row in enumerate(offers):
                    root = row[2].root_seed_id
                    reserve = sum(max(0, quota - created_by_seed[other]) for other in live if other != root)
                    if max_branches - workers > reserve or created_by_seed[root] < quota:
                        chosen = index
                        break
                if chosen is None:
                    break
                priority, sequence, child, policy, edge = offers.pop(chosen)
                child.branch_id = f'branch-{workers}'
                queue.append((priority, sequence, child, policy.fork()))
                forks.append({'branch_id': child.branch_id, 'parent_id': child.parent_id,
                              'root_seed_id': child.root_seed_id, 'node_id': child.current_id,
                              'entry_depth': len(child.path) - 1, 'edge_id': edge.edge_id,
                              'navigation_id': edge.id, 'navigation': edge.to_dict(), 'priority': priority,
                              'inherited_history_length': len(child.history),
                              'inherited_candidate_ids': sorted(child.candidates),
                              'inherited_evidence_ids': sorted(child.evidence)})
                workers += 1
                created_by_seed[child.root_seed_id] += 1
            branch_limited |= bool(offers) and workers >= max_branches
        linked_seeds, used_links, seed_groups = {}, [], {}
        diffusion = {'nodes': [], 'episodes': [], 'seeds': {}, 'expansions': 0,
                     'status': 'budget_exhausted', 'remaining_frontier': 0, 'trace': [],
                     'stop_reason': stop_reason}
        if checkpoint():
            for node_id, score in sorted(candidates.items()):
                if not checkpoint():
                    break
                targets = {}
                for link_number, link in enumerate(self.store.hardlinks(node_id)):
                    if link_number % 128 == 0 and not checkpoint():
                        break
                    key = f'{link.target_kind}:{link.target_id}'
                    linked_seeds[key] = max(linked_seeds.get(key, 0.), score)
                    targets[key] = score
                    used_links.append({**asdict(link), 'activation': score})
                # A cancelled owner remains only in the partial navigation
                # trace; never normalize an incomplete hardlink group.
                if stop_reason:
                    break
                if targets:
                    seed_groups[node_id] = {'score': score, 'targets': sorted(targets),
                                            'full_target_count': len(targets)}
            if checkpoint():
                if diffusion_mode == 'dag':
                    diffusion = spread_activation_dag(self.store, linked_seeds, damping=diffusion_damping,
                                                      seed_groups=seed_groups, checkpoint=checkpoint)
                else:
                    diffusion = spread_activation(self.store, linked_seeds, damping=diffusion_damping,
                                                  max_hops=diffusion_hops, max_expansions=diffusion_budget)
                stop_reason = stop_reason or diffusion.get('stop_reason')
                checkpoint()
        if stop_reason:
            diffusion['stop_reason'] = stop_reason
        limited = bool(queue or offers or stop_reason) or branch_limited or depth_limited or diffusion['status'] != 'complete'
        gaps = [] if seeds else [{'kind': 'missing_concept', 'question': question,
            'detail': 'No eligible L1 entry was selected for this question and scope.'}]
        return {'format_version': 1, 'question': question, 'intent': intent, 'policy': self.policy.name,
                'status': 'budget_exhausted' if stop_reason else 'no_seeds' if not seeds else 'budget_exhausted' if limited else 'complete',
                'stop_reason': stop_reason,
                'seeds': seeds, 'seed_selection': {'selection': entry_method, 'entry_ranking': {'method': entry_method},
                    'index_scan_complete': entry_method == 'pq16' or len(seeds) == len(nodes)},
                'candidates': [{'id': node_id, 'label': nodes[node_id].label, 'score': score}
                    for node_id, score in sorted(candidates.items(), key=lambda x: (-x[1], x[0]))],
                'hardlinks': used_links, 'episodes': diffusion['episodes'][:top_k],
                'exploration': {'expansions': expansions, 'workers_created': workers, 'pending': len(queue) + len(offers) + len(interrupted),
                    'branch_limit_reached': branch_limited, 'depth_limit_reached': depth_limited,
                    'stop_reason': stop_reason, 'configured_concurrency': self.concurrency,
                    'observed_peak_concurrency': observed_peak, 'scheduling': 'fair_seed_priority_waves_v2',
                    'waves': wave_count, 'deduplication_scope': 'decision_state_and_same_path_cycles',
                    'duplicate_paths_skipped': duplicate_paths, 'same_path_cycles_skipped': cycle_paths,
                    'interrupted_states': interrupted,
                    'seed_basic_quota': quota, 'requested_min_seed_expansions': min_seed_expansions,
                    'expansions_by_seed': by_seed, 'branches_by_seed': created_by_seed,
                    'trace': trace, 'forks': forks},
                'diffusion': diffusion, 'routing': routing, 'proposals': proposals, 'gaps': gaps,
                'persistent_memory_modified': False}

    @staticmethod
    def _validate_decision(decision, edges):
        unit(decision.candidate_score, "policy candidate score")
        permitted = {edge.id: edge for edge in edges}
        if (len(set(decision.edge_ids)) != len(decision.edge_ids)
                or any(edge_id not in permitted for edge_id in decision.edge_ids)):
            raise ValueError("Exploration policy selected an edge outside the current outgoing frontier")
        real_edge_ids = {edge.edge_id for edge in edges if edge.edge_id is not None}
        if any(not isinstance(row, dict) or row.get("edge_id") not in real_edge_ids
               for row in decision.questionable_edges):
            raise ValueError("Questionable edges must use real visible exploration edge IDs")

    def apply_index_proposals(self, proposals):
        """Publish sourced *navigation* additions, preserving inference status.

        Querying itself stays read-only. This explicit update does not generate
        concrete facts or a new storage layer. Existing records cannot be
        overwritten by an exploration model's proposal.
        """
        document = {"format_version": 1, **{key: [] for key in (
            "index_nodes", "exploration_edges", "concepts", "episodes", "associations", "hardlinks")}}
        if not isinstance(proposals, list):
            raise ValueError("Index proposals must be an array")
        existing = self.store.export_document()
        for proposal in proposals:
            allowed = {"index_nodes", "exploration_edges", "hardlinks", "evidence_ids", "reason"}
            if not isinstance(proposal, dict) or set(proposal) - allowed:
                raise ValueError("Only layer-one index additions and hardlinks may be proposed")
            evidence = proposal.get("evidence_ids", [])
            if not isinstance(evidence, list) or not evidence or any(not isinstance(item, str) or not item for item in evidence):
                raise ValueError("Index additions require existing Episode evidence IDs")
            for episode_id in evidence:
                self.store.get_episode(episode_id)
            origin = "inference_from_episodes:" + ",".join(sorted(set(evidence)))
            for key in ("index_nodes", "exploration_edges", "hardlinks"):
                additions = proposal.get(key, [])
                if not isinstance(additions, list):
                    raise ValueError("Index proposal arrays are required")
                old_ids = {row["id"] for row in existing[key]}
                for record in additions:
                    if not isinstance(record, dict) or record.get("id") in old_ids:
                        raise ValueError("A proposal must create a new stable ID, never overwrite an existing record")
                    item = deepcopy(record)
                    if key != "hardlinks":
                        item["source"] = origin
                    if key == "exploration_edges":
                        item["status"] = "inferred"
                        if "confidence" not in item:
                            raise ValueError("A proposed exploration edge needs explicit confidence")
                    document[key].append(item)
        self.store.import_document(document)
        return {"applied": {key: len(value) for key, value in document.items() if isinstance(value, list)},
                "edge_status": "inferred", "layers": 2}
