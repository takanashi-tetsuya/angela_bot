"""Offline person entities above immutable, source-bound concepts."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import sqlite3


def register_people(proposals):
    people, owners, parents, members = {}, {}, {}, []

    def root(identifier):
        while parents[identifier] != identifier:
            parents[identifier] = parents[parents[identifier]]
            identifier = parents[identifier]
        return identifier

    for block, proposal in proposals:
        for concept in proposal['concepts']:
            if concept['kind'] != 'person':
                continue
            terms = list(dict.fromkeys([concept['name'], *concept['aliases']]))
            if any(not isinstance(term, str) or not term.strip() for term in terms):
                raise ValueError('Person names and aliases must be nonblank strings')
            matches = sorted({root(owners[term]) for term in terms if term in owners})
            if matches:
                identifier = matches[0]
                for duplicate in matches[1:]:
                    parents[duplicate] = identifier
                    people[identifier]['terms'] = list(dict.fromkeys(
                        people[identifier]['terms'] + people.pop(duplicate)['terms']))
            else:
                identifier = len(parents) + 1
                parents[identifier] = identifier
                people[identifier] = {'name': concept['name'], 'terms': [], 'first_block': block,
                                      'first_concept': concept['id']}
            people[identifier]['terms'] = list(dict.fromkeys(people[identifier]['terms'] + terms))
            members.append({'block': block, 'concept': concept['id'], 'entity_id': identifier,
                            'matched_terms': [term for term in terms if term in owners],
                            'original': concept})
            for term in terms:
                owners[term] = identifier
    for member in members:
        member['entity_id'] = root(member['entity_id'])
    return people, members


def experiment(workflow, output):
    workflow, output = Path(workflow).resolve(), Path(output).resolve()
    if output == workflow or output.is_relative_to(workflow) or workflow.is_relative_to(output):
        raise ValueError('Experiment must be outside the live workflow')
    output.mkdir(parents=True, exist_ok=False)
    snapshots = output / 'inputs'
    snapshots.mkdir()
    state_bytes = (workflow / 'state.json').read_bytes()
    state = json.loads(state_bytes)
    (output / 'state_snapshot.json').write_bytes(state_bytes)
    inputs, excluded, proposals = [], {}, []
    for block, receipt in sorted(state['blocks'].items()):
        if receipt['status'] != 'completed':
            excluded[receipt['status']] = excluded.get(receipt['status'], 0) + 1
            continue
        directory = Path(receipt['legacy_path']) if 'legacy_path' in receipt else workflow / receipt['output']
        directory = directory.resolve()
        if 'legacy_path' not in receipt and not directory.is_relative_to(workflow):
            raise ValueError('Receipt escapes workflow')
        report = json.loads((directory / 'report.json').read_text())
        if not report.get('success') or not report.get('memory_published'):
            raise ValueError('Completed receipt is not published')
        data = (directory / 'proposal.json').read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if receipt['files'].get('proposal.json') != digest:
            raise ValueError('Proposal hash differs from completed receipt')
        target = snapshots / (block + '.json')
        target.write_bytes(data)
        inputs.append({'block': block, 'sha256': digest, 'source': str(directory / 'proposal.json')})
        proposals.append((block, json.loads(target.read_bytes())))
    people, members = register_people(proposals)
    mapping = {(m['block'], m['concept']): f"entity:{m['entity_id']}" for m in members}
    associations = []
    concepts = []
    sources = {row['block']: row['source'] for row in inputs}
    for block, proposal in proposals:
        known = {c['id'] for c in proposal['concepts']}
        for concept in proposal['concepts']:
            concepts.append({'id': block + ':' + concept['id'], 'source_block': block,
                'source_concept': concept['id'], 'source': sources[block], 'original': concept})
        for stage in proposal['stages']:
            for link in stage.get('links', []):
                if link['concept_id'] not in known:
                    raise ValueError('Association points to missing source concept')
                associations.append({'episode_id': block + ':' + stage['id'],
                    'concept_id': block + ':' + link['concept_id'],
                    'entity_id': mapping.get((block, link['concept_id'])),
                    'source_block': block, 'source_episode': stage['id'],
                    'source_concept': link['concept_id'], 'source': sources[block], 'evidence': link['evidence']})
    (output / 'associations.json').write_text(json.dumps(associations, ensure_ascii=False, indent=2))
    (output / 'concepts.json').write_text(json.dumps(concepts, ensure_ascii=False, indent=2))
    (output / 'entities.json').write_text(json.dumps([
        {'id': f'entity:{identifier}', **person,
         'concept_ids': [m['block'] + ':' + m['concept'] for m in members if m['entity_id'] == identifier]}
        for identifier, person in people.items()], ensure_ascii=False, indent=2))
    with sqlite3.connect(output / 'people.sqlite') as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript("""CREATE TABLE entities(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            first_block TEXT NOT NULL, first_concept TEXT NOT NULL);
            CREATE TABLE names(name TEXT PRIMARY KEY, entity_id INTEGER NOT NULL REFERENCES entities(id));
            CREATE TABLE concepts(id TEXT PRIMARY KEY, source_block TEXT NOT NULL,
            source_concept TEXT NOT NULL, source TEXT NOT NULL, original_json TEXT NOT NULL);
            CREATE TABLE entity_members(concept_id TEXT PRIMARY KEY REFERENCES concepts(id),
            entity_id INTEGER NOT NULL REFERENCES entities(id), matched_terms_json TEXT NOT NULL);
            CREATE TABLE associations(id INTEGER PRIMARY KEY, episode_id TEXT NOT NULL,
            concept_id TEXT NOT NULL REFERENCES concepts(id), source_block TEXT NOT NULL,
            source_episode TEXT NOT NULL, source_concept TEXT NOT NULL,
            source TEXT NOT NULL, evidence_json TEXT NOT NULL);
            CREATE VIEW entity_associations AS SELECT m.entity_id, a.* FROM associations a
            JOIN entity_members m ON m.concept_id=a.concept_id;""")
        for identifier, person in people.items():
            db.execute('INSERT INTO entities VALUES(?,?,?,?)',
                       (identifier, person['name'], person['first_block'], person['first_concept']))
            db.executemany('INSERT INTO names VALUES(?,?)', [(term, identifier) for term in person['terms']])
        db.executemany('INSERT INTO concepts VALUES(?,?,?,?,?)',
                       [(c['id'], c['source_block'], c['source_concept'], c['source'],
                         json.dumps(c['original'], ensure_ascii=False)) for c in concepts])
        db.executemany('INSERT INTO entity_members VALUES(?,?,?)',
                       [(m['block'] + ':' + m['concept'], m['entity_id'],
                         json.dumps(m['matched_terms'], ensure_ascii=False)) for m in members])
        db.executemany('INSERT INTO associations VALUES(NULL,?,?,?,?,?,?,?)',
                       [(a['episode_id'], a['concept_id'], a['source_block'], a['source_episode'],
                         a['source_concept'], a['source'], json.dumps(a['evidence'], ensure_ascii=False))
                        for a in associations])
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Entity/concept/association foreign key integrity failed')
    with (output / 'people.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow(['entity_id', 'name', 'aliases', 'source_concepts', 'first_block', 'first_concept'])
        counts = {}
        for member in members:
            counts[member['entity_id']] = counts.get(member['entity_id'], 0) + 1
        for identifier, p in people.items():
            writer.writerow([identifier, p['name'], json.dumps([t for t in p['terms'] if t != p['name']],
                              ensure_ascii=False), counts[identifier], p['first_block'], p['first_concept']])
    report = {'mode': 'copy-only-person-entity-layer-v2', 'input_blocks': len(inputs),
              'person_concepts': len(members), 'entities': len(people), 'all_concepts': len(concepts),
              'concepts_removed': 0, 'grouped_repetitions': len(members) - len(people), 'associations': len(associations), 'excluded_receipts': excluded,
              'live_import_complete': state.get('status') == 'completed',
              'inputs': inputs, 'model_calls': 0,
              'limitations': ['Exact shared names may group distinct people into one entity.',
                              'Associations retain concept targets; entity lookup is a join, not a full memory-store graph import.']}
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return {key: value for key, value in report.items() if key != 'inputs'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workflow', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(experiment(args.workflow, args.output), ensure_ascii=False, indent=2))
