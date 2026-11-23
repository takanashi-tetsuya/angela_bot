"""Reviewed person separations, expressed only in immutable L2 Concept IDs.

Names are deliberately absent from the matching rule. A builder must test the
whole proposed member union, including an existing group's members, before an
alias bridge joins two groups. Unallocated or overlapping members stay pending.
"""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _member_signature(concept, associations, episodes):
    if not associations or any(not row.get('source_text', '').strip() or not row.get('source', '').strip()
                               for row in episodes):
        raise ValueError('Person inheritance requires related original Episode text and associations')
    value = {'concept': concept, 'associations': sorted(associations, key=lambda row: row['id']),
             'episodes': sorted(episodes, key=lambda row: row['id'])}
    return hashlib.sha256(_json(value).encode()).hexdigest()


def source_pack_member_signatures(pack, member_ids):
    concepts = {row['record']['id']: row['record'] for row in pack['concepts']}
    episodes = {row['record']['id']: row['record'] for row in pack['episodes']}
    result = {}
    for identifier in sorted(set(member_ids)):
        associations = [row for row in pack['associations'] if row['concept_id'] == identifier]
        result[identifier] = _member_signature(concepts[identifier], associations,
            [episodes[key] for key in sorted({row['episode_id'] for row in associations})])
    return result


class ValidatedIdentityConstraints:
    """One build's explicit, source-verified inheritance of old decisions."""
    def __init__(self, decisions, base_versions):
        self.decisions, self.base_versions = decisions, tuple(base_versions)
        self.revision = hashlib.sha256(_json(sorted((row['base_version'], row['id'],
            hashlib.sha256(_json({key: value for key, value in row.items() if key != 'id'}).encode()).hexdigest())
            for row in decisions)).encode()).hexdigest()
        self.profiles, self.pending = {}, set()
        for row in decisions:
            for group, members in enumerate(row['groups']):
                for identifier in members:
                    self.profiles.setdefault(identifier, []).append((row['id'], group))
            self.pending.update(item['target_id'] for item in row['pending'] if item['target_kind'] == 'concept')
        self.profiles = {key: tuple(sorted(value)) for key, value in self.profiles.items()}

    def is_forbidden_union(self, member_ids):
        members = set(member_ids)
        return any(sum(bool(members.intersection(group)) for group in row['groups']) >= 2 for row in self.decisions)


class IdentityConstraints:
    def __init__(self, path, *, base_version=None):
        self.path = Path(path)
        self.base_version = base_version
        expected = {'separations': {'id', 'base_version', 'navigation_version', 'groups_json',
                                    'pending_json', 'provenance_json', 'digest'}}
        from .sidecar import validate_existing_sidecar, stamp_sidecar
        validate_existing_sidecar(self.path, expected)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS separations('
                       'id TEXT PRIMARY KEY, base_version TEXT NOT NULL, navigation_version INTEGER NOT NULL,'
                       'groups_json TEXT NOT NULL, pending_json TEXT NOT NULL, provenance_json TEXT NOT NULL,'
                       'digest TEXT NOT NULL)')
        self.path.chmod(0o600)
        stamp_sidecar(self.path, expected)

    def _base(self, base_version):
        value = self.base_version if base_version is None else base_version
        if not isinstance(value, str) or not value:
            raise ValueError('Identity constraints require an explicit immutable base_version')
        if self.base_version is not None and value != self.base_version:
            raise ValueError('Identity constraints belong to a different base_version')
        return value

    def attach(self, db, *, navigation_path):
        if self.path.resolve() == Path(navigation_path).resolve():
            raise ValueError('Identity constraints require their own sidecar')
        # SQLite's super-journal makes these two DELETE-mode files commit as
        # one transaction. WAL cannot provide that guarantee across databases.
        if db.execute('PRAGMA main.journal_mode').fetchone()[0].lower() != 'delete':
            raise ValueError('Atomic identity publication requires DELETE journal mode')
        db.execute('ATTACH DATABASE ? AS identity_rules', (str(self.path.resolve()),))
        if db.execute('PRAGMA identity_rules.journal_mode').fetchone()[0].lower() != 'delete':
            raise ValueError('Atomic identity publication requires DELETE journal mode')

    def record_separation(self, *, decision_id, base_version=None, navigation_version,
                          groups, pending=(), provenance, db=None):
        base = self._base(base_version)
        if not isinstance(decision_id, str) or not decision_id:
            raise ValueError('A separation needs a stable decision ID')
        if type(navigation_version) is not int or navigation_version < 1:
            raise ValueError('A separation needs its published navigation version')
        if not isinstance(groups, list) or any(not isinstance(row, list) for row in groups):
            raise ValueError('Separation groups must contain Concept member ID arrays')
        flat = [item for group in groups for item in group]
        if any(not isinstance(item, str) or not item for item in flat) or len(flat) != len(set(flat)):
            raise ValueError('Known separation groups must have disjoint Concept IDs')
        groups = sorted([sorted(group) for group in groups if group])
        if not isinstance(pending, (list, tuple)) or not isinstance(provenance, dict) or not provenance:
            raise ValueError('Separation needs explicit pending members and reviewed provenance')
        if any(not isinstance(item, dict) or item.get('target_kind') not in ('concept', 'episode')
               or not isinstance(item.get('target_id'), str) or not item['target_id'] for item in pending):
            raise ValueError('Pending identity members need an explicit Concept/Episode kind and stable target ID')
        document = {'base_version': base, 'navigation_version': navigation_version,
                    'groups': groups, 'pending': deepcopy(list(pending)), 'provenance': deepcopy(provenance)}
        encoded = _json(document)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        values = (decision_id, base, navigation_version, _json(groups), _json(document['pending']),
                  _json(provenance), digest)
        def insert(connection, table):
            old = connection.execute(f'SELECT digest FROM {table} WHERE id=?', (decision_id,)).fetchone()
            if old is not None:
                if old[0] != digest:
                    raise ValueError('A separation decision ID cannot be rebound to different evidence')
                return
            connection.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?,?,?)', values)
        if db is None:
            with sqlite3.connect(self.path) as connection:
                connection.execute('BEGIN IMMEDIATE')
                insert(connection, 'separations')
        else:
            insert(db, 'identity_rules.separations')
        return decision_id

    def decisions(self, *, base_version=None):
        base = self._base(base_version)
        with sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            rows = db.execute('SELECT id,navigation_version,groups_json,pending_json,provenance_json,digest '
                              'FROM separations WHERE base_version=? ORDER BY navigation_version,id', (base,))
            result = []
            for row in rows:
                document = {'base_version': base, 'navigation_version': row[1], 'groups': json.loads(row[2]),
                            'pending': json.loads(row[3]), 'provenance': json.loads(row[4])}
                if hashlib.sha256(_json(document).encode()).hexdigest() != row[5]:
                    raise ValueError('Identity separation digest mismatch')
                result.append({'id': row[0], **document})
            return result

    def is_forbidden_union(self, member_ids, *, base_version=None):
        members = set(member_ids)
        if any(not isinstance(item, str) or not item for item in members):
            raise ValueError('Identity union requires nonempty Concept IDs')
        return any(sum(bool(members.intersection(group)) for group in row['groups']) >= 2
                   for row in self.decisions(base_version=base_version))

    def pending_memberships(self, *, base_version=None):
        return [{'decision_id': row['id'], 'members': row['pending']} for row in
                self.decisions(base_version=base_version) if row['pending']]

    def validate_member_universe(self, store, *, base_versions):
        """Explicit lineage is necessary and source equality is checked, not assumed.

        ID equality alone never inherits a semantic identity decision. Even a
        same-lineage rebuild checks each affected Concept plus every related
        Association and original Episode field against its reviewed source pack.
        Legacy ID-only decisions fail closed instead of claiming this guarantee.
        """
        if (not isinstance(base_versions, (list, tuple)) or not base_versions
                or any(not isinstance(value, str) or not value for value in base_versions)
                or len(base_versions) != len(set(base_versions))):
            raise ValueError('Identity rebuild needs explicit unique constraint_base_versions lineage')
        decisions = [row for base in base_versions for row in self.decisions(base_version=base)]
        with sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            if not decisions and db.execute('SELECT 1 FROM separations LIMIT 1').fetchone() is not None:
                raise ValueError('Selected identity lineage contains no reviewed decisions; supply the original '
                                 'constraint_base_versions rather than the new database hash')
        if any(item['target_kind'] == 'episode' for row in decisions for item in row['pending']):
            raise ValueError('Person separation has unresolved Episode-only memberships; '
                             'explicit Concept membership review is required before rebuilding')
        members = {identifier for row in decisions for group in row['groups'] for identifier in group}
        members.update(item['target_id'] for row in decisions for item in row['pending'] if item['target_kind'] == 'concept')
        associated = {key: [] for key in members}
        for row in store.associations():
            if row.concept_id in associated:
                associated[row.concept_id].append(asdict(row))
        current = {}
        for identifier in sorted(members):
            try:
                concept = asdict(store.get_concept(identifier))
                episodes = [asdict(store.get_episode(key)) for key in sorted(
                    {row['episode_id'] for row in associated[identifier]})]
            except KeyError as error:
                raise ValueError('Inherited person separation has a missing current Concept/Episode') from error
            current[identifier] = _member_signature(concept, associated[identifier], episodes)
        for row in decisions:
            proof = row['provenance'].get('member_source_signatures')
            required = {identifier for group in row['groups'] for identifier in group}
            required.update(item['target_id'] for item in row['pending'] if item['target_kind'] == 'concept')
            if not isinstance(proof, dict) or not required <= set(proof):
                raise ValueError('Inherited person decision lacks reviewed member source signatures; explicit review required')
            if any(proof[key] != current[key] for key in required):
                raise ValueError('Inherited person member source changed; ID/alias equality cannot reuse the decision')
        return ValidatedIdentityConstraints(decisions, base_versions)

    @contextmanager
    def publication_guard(self, *, base_versions, expected_revision):
        """Keep a verified constraint snapshot stable until L1's commit ends."""
        with sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.execute('BEGIN')
            rows = db.execute('SELECT id,base_version,navigation_version,groups_json,pending_json,'
                              'provenance_json,digest FROM separations').fetchall()
            selected = []
            for row in rows:
                if row[1] not in base_versions:
                    continue
                document = {'base_version': row[1], 'navigation_version': row[2],
                            'groups': json.loads(row[3]), 'pending': json.loads(row[4]),
                            'provenance': json.loads(row[5])}
                if hashlib.sha256(_json(document).encode()).hexdigest() != row[6]:
                    raise ValueError('Identity separation digest mismatch')
                selected.append((row[1], row[0], row[6]))
            revision = hashlib.sha256(_json(sorted(selected)).encode()).hexdigest()
            if revision != expected_revision:
                raise ValueError('Identity constraints changed after index planning; rebuild is required')
            yield


def person_split_separations(snapshot, plan, result):
    """Derive reviewed partitions from explicit hardlink allocation, never aliases."""
    before = snapshot.navigation_document()
    nodes = {row['id']: row for row in before['index_nodes']}
    links = {row['id']: row for row in before['hardlinks']}
    final_nodes = {row['id']: row for row in result['index_nodes']}
    final_links = result['hardlinks']
    decisions = []
    for ordinal, operation in enumerate(plan['operations']):
        source_ids = operation['source_ids']
        if (operation['operation'] == 'split' and len(source_ids) == 1
                and nodes.get(source_ids[0], {}).get('kind') == 'person'):
            children = {row['id'] for row in operation['nodes'] if row['kind'] == 'person'
                        and final_nodes.get(row['id'], {}).get('kind') == 'person'}
            source_targets = {(row['target_kind'], row['target_id']) for row in links.values()
                              if row['abstract_id'] == source_ids[0]}
            groups = {identifier: [] for identifier in children}
            pending = []
            for kind, identifier in sorted(source_targets):
                allocated = {row['abstract_id'] for row in final_links
                             if row['abstract_id'] in children and row['target_kind'] == kind
                             and row['target_id'] == identifier}
                if kind == 'concept' and len(allocated) == 1:
                    groups[next(iter(allocated))].append(identifier)
                else:
                    pending.append({'target_kind': kind, 'target_id': identifier,
                                    'candidate_node_ids': sorted(allocated),
                                    'reason': 'No unique explicit Concept allocation'})
            decisions.append({'ordinal': ordinal, 'source_ids': source_ids,
                              'groups': [groups[key] for key in sorted(groups)], 'pending': pending})
        for identifier in source_ids:
            nodes.pop(identifier, None)
        nodes.update({row['id']: row for row in operation['nodes']})
        for identifier in operation['remove_hardlink_ids']:
            links.pop(identifier, None)
        links.update({row['id']: row for row in operation['hardlinks']})
    return decisions
