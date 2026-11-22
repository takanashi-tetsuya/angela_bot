"""Branch-local exploration policies; no answer generation or vector retrieval."""

from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field
import json
import math
import os
import selectors
import signal
import subprocess
import time

from .types import EXPLORATION_RELATIONS
from .navigation import semantic_candidate
from .execution import ExecutionStopped, get_current_execution


def model_request(model, payload, *, execution=None):
    """Dispatch once through the request ledger, including wrapped backends."""
    execution = execution or get_current_execution()
    if execution is None:
        return model.request(payload)
    execution.checkpoint()
    current, seen = model, set()
    while id(current) not in seen:
        seen.add(id(current))
        bound_execution = getattr(current, "execution", None)
        if bound_execution is execution:
            return model.request(payload)
        if bound_execution is not None:
            raise ValueError("Model wrapper belongs to another request execution")
        current = getattr(current, "backend", None)
        if current is None:
            break
    return execution.call_model(model, payload, purpose=getattr(model, "purpose", "exploration"))


def unit(value, label):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{label} must be finite in [0,1]")
    return float(value)


@dataclass
class Decision:
    candidate_score: float
    edge_ids: list[str]
    proposals: list[dict] = field(default_factory=list)
    details: dict = field(default_factory=dict)
    matches_goal: bool | None = None
    questionable_edges: list[dict] = field(default_factory=list)
    node_proposals: list[dict] = field(default_factory=list)


def _node_observation_schema(operation, node_id):
    return {"type": "object", "additionalProperties": False,
            "required": ["operation", "node_id", "reason"],
            "properties": {"operation": {"type": "string", "enum": [operation]},
                           "node_id": node_id,
                           "reason": {"type": "string", "minLength": 1}}}


EXPLORATION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["matches_goal", "worth_exploring", "questionable_edges", "node_proposals"],
    "properties": {
        "matches_goal": {"type": "boolean"},
        "worth_exploring": {"type": "array", "items": {"type": "string"}},
        "questionable_edges": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["edge_id", "reason"],
            "properties": {"edge_id": {"type": "string"},
                           "reason": {"type": "string", "minLength": 1}}}},
        "node_proposals": {"type": "array", "items": {"anyOf": [
            _node_observation_schema("add", {"type": "null"}),
            _node_observation_schema("delete", {"type": "string", "minLength": 1}),
        ]}},
    },
}

def exploration_schema(current_node, neighbors, *, node_decision=True):
    """Bind transport selections to this request's actual navigation frontier.

    Inherited paths and recursively supplied structure definitions are context,
    not selectable neighbors. Binding owners remain visible issue targets,
    while only native semantic edges can be flagged as questionable.
    """
    current_id = current_node.get("id") if isinstance(current_node, dict) else getattr(current_node, "id", None)
    if not isinstance(current_id, str) or not current_id or not isinstance(neighbors, list):
        raise ValueError("Exploration schema requires a current node ID and neighbor records")
    targets, edge_ids, visible = set(), set(), {current_id}
    for row in neighbors:
        node = row.get("node") if isinstance(row, dict) else None
        identifier = node.get("id") if isinstance(node, dict) else None
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("Exploration schema requires actual neighbor node IDs")
        targets.add(identifier)
        visible.add(identifier)
        edge = row.get("edge")
        if edge is not None:
            edge_id = edge.get("id") if isinstance(edge, dict) else None
            if not isinstance(edge_id, str) or not edge_id:
                raise ValueError("Exploration schema requires actual semantic edge IDs")
            edge_ids.add(edge_id)
        navigation = row.get("navigation")
        owner_id = navigation.get("owner_id") if isinstance(navigation, dict) else None
        if owner_id is not None:
            if not isinstance(owner_id, str) or not owner_id:
                raise ValueError("Exploration schema requires a valid binding owner ID")
            visible.add(owner_id)
    schema = deepcopy(EXPLORATION_SCHEMA)
    properties = schema["properties"]
    if targets:
        properties["worth_exploring"]["items"]["enum"] = sorted(targets)
    else:
        properties["worth_exploring"]["maxItems"] = 0
    if edge_ids:
        properties["questionable_edges"]["items"]["properties"]["edge_id"]["enum"] = sorted(edge_ids)
    else:
        properties["questionable_edges"]["maxItems"] = 0
    properties["node_proposals"]["items"]["anyOf"][1]["properties"]["node_id"]["enum"] = sorted(visible)
    if not node_decision:
        del properties["matches_goal"]
        schema["required"].remove("matches_goal")
    return schema


EXPLORATION_PROMPT = (
    "Candidate membership: compare the current abstract node with the exploration goal; "
    "return matches_goal as a boolean indicating whether its meaning supports answering any "
    "requested part of the question. True includes the current node in the L1 target list for later "
    "hardlink activation of existing L2 records. It does not decide whether to continue exploring: "
    "worth_exploring independently selects successor nodes, including when matches_goal is true. "
    "A candidate need not answer the whole question, combine "
    "all requested parts, or establish facts from L2. "
    "Neighbor selection: order visible neighboring node IDs worth exploring for the goal; "
    "return worth_exploring as an array. "
    "Edge assessment: identify questionable visible exploration edges and their reasons; "
    "return questionable_edges as an array. "
    "Node assessment: return node_proposals as an array of operation, node_id and reason. "
    "For a possible addition use operation add and node_id null, explaining the missing abstraction; "
    "for possible removal use operation delete and an existing visible node_id, explaining the concern. "
    "Each array may be empty. Return exactly these four fields, in the stated order, with no extra reason field. "
    "Neighbors are L1 walk candidates: semantic_edge may be walked forward or reverse while its "
    "original semantic endpoints and relation remain unchanged; reverse walking asserts no reversed fact. "
    "A structural_binding is a relation owner's participant definition with a role and direction, "
    "not a semantic exploration edge. Only real edge.id values may appear in questionable_edges. "
    "A structural binding concern may justify suggesting removal of its visible owner node; "
    "do not report binding IDs as edges. Addition/removal suggestions are advisory observations only; "
    "do not supply new node IDs, graph records, merge/split instructions or executable changes. "
    "Candidate membership, neighbor selection, edge assessment and node assessment are independent outputs. "
    "Multiple edges create independent child explorers inheriting this context. "
    "A child inherits its own branch path and context. A node on that same path cannot be entered again; "
    "another branch may assess the same node with different inherited context and remaining depth. "
    "Prior reviewed merge/split marks indicate lower suspicion absent strong new grounds, "
    "but never prohibit flagging another change. "
    "No hardlinks or L2 facts are accessed during this L1 exploration. Suggestions are observations "
    "for separate large-model planning/review, never direct writes or final answers."
)


def validate_exploration_response(value, payload, *, node_decision=True):
    """Validate the canonical wire result without changing any graph records.

    JSON Schema supplies the same visible-ID bounds to providers. This check is
    also mandatory for command backends and test transports that bypass schema
    enforcement. Arrays are independent of target inclusion.
    """
    required = {"worth_exploring", "questionable_edges", "node_proposals"}
    if node_decision:
        required.add("matches_goal")
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("Exploration model must return exactly the canonical decision fields")
    if node_decision and type(value["matches_goal"]) is not bool:
        raise ValueError("matches_goal must be a boolean")
    neighbors = payload["neighbors"]
    visible_nodes = {row["node"]["id"] for row in neighbors}
    visible_edges = {row["edge"]["id"] for row in neighbors if row.get("edge") is not None}
    visible_owners = {row["navigation"]["owner_id"] for row in neighbors
                      if isinstance(row.get("navigation"), dict) and row["navigation"].get("owner_id")}
    targets = value["worth_exploring"]
    if not isinstance(targets, list) or any(not isinstance(item, str) for item in targets):
        raise ValueError("worth_exploring must contain neighbor node IDs")
    if not set(targets) <= visible_nodes:
        raise ValueError("Exploration selected a node outside the current outgoing frontier: visible neighboring IDs only")
    questionable = value["questionable_edges"]
    if not isinstance(questionable, list):
        raise ValueError("questionable_edges must be an array")
    seen = set()
    for row in questionable:
        if (not isinstance(row, dict) or set(row) != {"edge_id", "reason"}
                or not isinstance(row["edge_id"], str) or row["edge_id"] not in visible_edges
                or row["edge_id"] in seen or not isinstance(row["reason"], str) or not row["reason"].strip()):
            raise ValueError("Questionable edges require unique visible edges (visible edge IDs) and nonempty reasons")
        seen.add(row["edge_id"])
    suggestions = value["node_proposals"]
    if not isinstance(suggestions, list):
        raise ValueError("node_proposals must be an array")
    visible = visible_nodes | visible_owners | {payload["current_node"]["id"]}
    for row in suggestions:
        if (not isinstance(row, dict) or set(row) != {"operation", "node_id", "reason"}
                or not isinstance(row["reason"], str) or not row["reason"].strip()
                or row["operation"] not in ("add", "delete")
                or (row["operation"] == "add" and row["node_id"] is not None)
                or (row["operation"] == "delete" and
                    (not isinstance(row["node_id"], str) or row["node_id"] not in visible))):
            raise ValueError("Node proposals require add with null, or delete with a visible node ID, and a reason")
    return value


class FixedPolicy:
    """Explicit relation-following baseline, with equivalent bridges allowed."""
    name = "fixed_relation_baseline"

    def fork(self):
        return copy(self)

    def prepare(self, store, seeds, intent):
        return {}

    def decide(self, context, edges, nodes):
        relevant = [edge for edge in edges if edge.relation in {context.intent, "equivalent"}
                    or getattr(edge, "kind", None) == "structural_binding"]
        relevant.sort(key=lambda edge: (-float(edge.relation == context.intent),
                                       -edge.weight * edge.confidence, edge.id))
        return Decision(1., [edge.id for edge in relevant], details={"policy": self.name})


class JSONCommandModel:
    """A local model adapter: one JSON request on stdin, one JSON object out.

    The caller supplies an argv list explicitly. No shell or environment-file
    discovery is used. The adapter is suitable for a user's own inference CLI.
    """
    def __init__(self, command, *, timeout=60., max_input_bytes=2_000_000,
                 max_output_bytes=2_000_000, max_stderr_bytes=64_000):
        if not isinstance(command, list) or not command or any(not isinstance(x, str) or not x for x in command):
            raise ValueError("Model command must be a nonempty JSON array of argv strings")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Model timeout must be positive")
        for name, value in (('max_input_bytes', max_input_bytes), ('max_output_bytes', max_output_bytes),
                            ('max_stderr_bytes', max_stderr_bytes)):
            if type(value) is not int or value < 1:
                raise ValueError(f'{name} must be a positive integer')
        self.command, self.timeout = list(command), float(timeout)
        self.max_input_bytes, self.max_output_bytes, self.max_stderr_bytes = (
            max_input_bytes, max_output_bytes, max_stderr_bytes)

    @staticmethod
    def _stop_process_group(process):
        # The command is always a new session. Terminate all same-group pipe
        # owners, including children left behind by a completed leader.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=1.)
        except subprocess.TimeoutExpired:
            # Never turn process cleanup into an unbounded request wait.
            pass

    def _execute(self, request, execution):
        process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        selector = None
        output, errors, sent = bytearray(), bytearray(), 0
        deadline, drain_deadline = time.monotonic() + self.timeout, None
        streams = {'stdin': process.stdin, 'stdout': process.stdout, 'stderr': process.stderr}

        def close(name):
            stream = streams[name]
            try:
                selector.unregister(stream)
            except KeyError:
                pass
            stream.close()

        try:
            selector = selectors.DefaultSelector()
            for name, stream in streams.items():
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_WRITE if name == 'stdin' else selectors.EVENT_READ, name)
            while True:
                if execution is not None:
                    execution.checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.command, self.timeout, output=bytes(output), stderr=bytes(errors))
                if execution is not None:
                    remaining = min(remaining, execution.remaining_seconds())
                    if remaining <= 0:
                        execution.checkpoint()
                        raise ExecutionStopped('time_limit')
                if process.poll() is not None and drain_deadline is None:
                    self._stop_process_group(process)
                    drain_deadline = time.monotonic() + .1
                    if not process.stdin.closed:
                        close('stdin')
                if drain_deadline is not None:
                    if not selector.get_map() or time.monotonic() >= drain_deadline:
                        break
                    remaining = min(remaining, max(0., drain_deadline - time.monotonic()))
                for key, _ in selector.select(min(.05, remaining)):
                    name = key.data
                    if name == 'stdin':
                        try:
                            sent += os.write(key.fd, memoryview(request)[sent:sent + 65_536])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            close(name)
                            continue
                        if sent == len(request):
                            close(name)
                    else:
                        target, maximum = ((output, self.max_output_bytes) if name == 'stdout'
                                           else (errors, self.max_stderr_bytes))
                        try:
                            chunk = os.read(key.fd, min(65_536, maximum - len(target) + 1))
                        except BlockingIOError:
                            continue
                        if not chunk:
                            close(name)
                        else:
                            target.extend(chunk)
                            if len(target) > maximum:
                                raise ValueError(f'Model {name} exceeds its byte limit')
            if execution is not None:
                execution.checkpoint()
            if process.returncode:
                raise RuntimeError(f'Model command failed with exit code {process.returncode}')
            return bytes(output)
        finally:
            self._stop_process_group(process)
            if selector is not None:
                selector.close()
            for stream in streams.values():
                stream.close()

    def request(self, payload):
        request = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(request) > self.max_input_bytes:
            raise ValueError('Model stdin exceeds its byte limit')
        execution = get_current_execution()
        if execution is not None:
            execution.checkpoint()
        output = self._execute(request, execution)
        try:
            def finite_float(text):
                number = float(text)
                if not math.isfinite(number):
                    raise ValueError("Nonfinite model value")
                return number
            value = json.loads(output.decode('utf-8'), parse_float=finite_float,
                               parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
        except (json.JSONDecodeError, ValueError) as error:
            raise ValueError("Model must emit exactly one finite JSON object") from error
        if not isinstance(value, dict):
            raise ValueError("Model response must be a JSON object")
        return value


def _node_record(node, aliases=None):
    record = asdict(node)
    names = (aliases or {}).get(node.id, ())
    if names:
        record["aliases"] = list(names)
    return record


def _structural_context(nodes, roots, aliases=None):
    """Complete L1 definitions needed to interpret these particular records."""
    identifiers, pending = set(), list(roots)
    while pending:
        structure = nodes[pending.pop()].structure
        if structure is None:
            continue
        for participant in structure['participants']:
            target = participant['node_id']
            if target not in identifiers:
                identifiers.add(target)
                pending.append(target)
    return [_node_record(nodes[identifier], aliases) for identifier in sorted(identifiers)]


class CommandPolicy:
    """A user-provided exploration model with explicit inherited context."""
    name = "command_exploration_model"

    def __init__(self, model):
        self.model = model
        self.aliases = {}

    def fork(self):
        return copy(self)

    def prepare(self, store, seeds, intent):
        getter = getattr(store, "index_aliases", None)
        self.aliases = deepcopy(getter()) if callable(getter) else {}
        return {"policy": self.name}

    def decide(self, context, edges, nodes):
        edges = [semantic_candidate(edge, context.current_id) for edge in edges]
        neighbors = [{**edge.neighbor_record(nodes),
                      "node": _node_record(nodes[edge.target_id], self.aliases),
                      "structural_context": _structural_context(nodes, [edge.target_id], self.aliases)}
                     for edge in edges]
        value = model_request(self.model, {
            "task": "explore_two_layer_memory",
            "instruction": EXPLORATION_PROMPT,
            "context": context.to_dict(),
            "current_node": _node_record(nodes[context.current_id], self.aliases),
            # Each neighbor is self-contained for bounded frontier batching;
            # unrelated neighbors' definitions must not inflate the indivisible
            # current-node/final-decision context.
            "neighbors": neighbors,
            "structural_context": _structural_context(nodes, [context.current_id], self.aliases),
            "allowed_relations": list(EXPLORATION_RELATIONS),
            "_output_schema": exploration_schema(asdict(nodes[context.current_id]), neighbors),
            "output_contract": {"matches_goal": "boolean", "worth_exploring": ["neighbor node ID"],
                                "questionable_edges": [{"edge_id": "visible edge ID", "reason": "why questionable"}],
                                "node_proposals": [{"operation": "add or delete",
                                                    "node_id": "null for add, visible ID for delete",
                                                    "reason": "advisory observation only"}]},
        })
        validate_exploration_response(value, {
            "current_node": asdict(nodes[context.current_id]), "neighbors": neighbors}, node_decision=True)
        targets = value["worth_exploring"]
        # The model selects nodes, not individual parallel walks. Choose the
        # strongest valid walk mechanically, independent of storage/input
        # order; role bindings win ties without creating semantic assertions.
        selection_rule = "maximum_weight_times_confidence_then_structural_binding_then_stable_id"
        best_walk = {}
        for edge in edges:
            rank = (-edge.weight * edge.confidence, edge.kind != "structural_binding", edge.id)
            if edge.target_id not in best_walk or rank < best_walk[edge.target_id][0]:
                best_walk[edge.target_id] = rank, edge.id
        by_target = {identifier: value[1] for identifier, value in best_walk.items()}
        if any(identifier not in by_target for identifier in targets):
            raise ValueError("Exploration model selected a node outside the current outgoing frontier")
        # Repeated legal selections are the same navigation request. Validate
        # every raw ID first, then preserve the model's first-occurrence order.
        targets = list(dict.fromkeys(targets))
        questionable = value["questionable_edges"]
        suggestions = value["node_proposals"]
        details = {"policy": self.name, "model_contract": "l1-node-exploration-v1",
                   "navigation_selection_rule": selection_rule}
        if getattr(value, 'execution_metrics', None) is not None:
            details['execution_metrics'] = dict(value.execution_metrics)
        return Decision(float(value["matches_goal"]), [by_target[identifier] for identifier in targets],
                        details=details,
                        matches_goal=value["matches_goal"], questionable_edges=questionable,
                        node_proposals=suggestions)

    def suggest_missing(self, question, intent, store):
        """Give a configured model an index-gap task using existing L2 items."""
        episodes = store.episodes()
        value = model_request(self.model, {
            "task": "suggest_missing_index_concepts", "question": question, "intent": intent,
            "instruction": "No abstract-name entry matched. Propose only missing/disambiguated L1 concepts, "
                           "exploration edges and stable hardlinks supported by these existing Episodes. "
                           "Return {proposals:[...]}; do not create facts, Episodes or a third layer.",
            "index_nodes": [asdict(node) for node in store.index_nodes()[:20]],
            "episodes": [{"id": episode.id, "summary": episode.summary, "source": episode.source}
                         for episode in episodes[:20]],
            "episode_count": len(episodes), "visible_episode_limit": 20,
            "allowed_relations": list(EXPLORATION_RELATIONS),
        })
        if set(value) != {"proposals"} or not isinstance(value["proposals"], list) or any(not isinstance(x, dict) for x in value["proposals"]):
            raise ValueError("Missing-index model must return only a proposals array")
        return value["proposals"]
