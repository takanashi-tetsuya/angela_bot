"""Restrict evidence through immutable provenance, independently of L1 edits."""
from .graph_cache import CachedStore, build_graph, get_graph


class ScopedStore(CachedStore):
    def __init__(self, base, scopes, *, catalog=None, provenance_base=None):
        self.scopes = frozenset(scopes)
        nodes = {row.id: row for row in base.index_nodes()}
        links = list(base.hardlinks())
        if catalog is not None:
            rows = []
            if self.scopes:
                marks = ','.join('?' for _ in self.scopes)
                rows = catalog.execute('SELECT table_name,global_id FROM row_ids WHERE block IN (' + marks + ')',
                                       tuple(sorted(self.scopes))).fetchall()
            visible_concepts = {row[1] for row in rows if row[0] == 'concepts'}
            visible_episodes = {row[1] for row in rows if row[0] == 'episodes'}
            allowed = {('concept', key) for key in visible_concepts} | {('episode', key) for key in visible_episodes}
        else:
            # Scope authority belongs to the immutable native source graph,
            # never a reviewed (and therefore editable) L1 overlay. Application
            # leases pass their original native base explicitly. Direct callers
            # may use a NavigationSnapshot, whose base is pinned and read-only.
            anchor = provenance_base
            if anchor is None:
                from .maintenance import NavigationSnapshot
                anchor = base._base if isinstance(base, NavigationSnapshot) else base
            initial = {row.id for row in anchor.index_nodes() if row.scope in self.scopes}
            allowed = {(row.target_kind, row.target_id) for row in anchor.hardlinks() if row.abstract_id in initial}
            visible_concepts = {key for kind, key in allowed if kind == 'concept'}
            visible_episodes = {key for kind, key in allowed if kind == 'episode'}
            for row in anchor.associations():
                if row.concept_id in visible_concepts:
                    visible_episodes.add(row.episode_id)
            allowed |= {('episode', key) for key in visible_episodes}
        owners = {}
        for row in links:
            owners.setdefault(row.abstract_id, set()).add((row.target_kind, row.target_id))
        # Mixed-scope definitions are conservatively omitted, rather than
        # exposing a definition supported partly by forbidden source blocks.
        visible = {key for key, targets in owners.items() if targets and targets <= allowed}
        if catalog is None:
            # An orphan source node remains visible only if its stable identity
            # was in the immutable scope anchor. A new L1 scope label grants no
            # authority, nor can a mixed forbidden target be hidden by that label.
            visible |= {key for key in initial if key in nodes and not owners.get(key)}
        while True:
            invalid = {key for key in visible if nodes[key].structure and any(
                row['node_id'] not in visible for row in nodes[key].structure['participants'])}
            if not invalid:
                break
            visible -= invalid
        self._nodes = {key: row for key, row in nodes.items() if key in visible}
        self._links = tuple(row for row in links if row.abstract_id in visible
                            and (row.target_kind, row.target_id) in allowed)
        self._edges = tuple(row for row in base.exploration_edges()
                            if row.source_id in visible and row.target_id in visible)
        self._concepts = tuple(row for row in base.concepts() if row.id in visible_concepts)
        self._episodes = tuple(row for row in base.episodes() if row.id in visible_episodes)
        self._associations = tuple(row for row in base.associations()
                                   if row.concept_id in visible_concepts and row.episode_id in visible_episodes)
        self._base = base
        version = getattr(base, 'graph_version', None)
        self.graph_version = ('scoped', version, tuple(sorted(self.scopes))) if version is not None else None
        self.diffusion_graph = get_graph(self, self.graph_version) if self.graph_version is not None else build_graph(self)

    def index_nodes(self):
        return tuple(self._nodes.values())

    def get_index_node(self, identifier):
        return self._nodes[identifier]

    def exploration_edges(self):
        return self._edges

    def hardlinks(self, abstract_id=None):
        return tuple(row for row in self._links if abstract_id is None or row.abstract_id == abstract_id)

    def concepts(self):
        return self._concepts

    def episodes(self):
        return self._episodes

    def associations(self):
        return self._associations
