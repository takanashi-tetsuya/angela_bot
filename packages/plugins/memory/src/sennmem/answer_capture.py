"""Persist the source view used by an answer before its final text is known.

Captures are not learning events. Only a finalized answer fans out to the two
independent maintenance queues. Conversation text never becomes source proof.
"""
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def source_locator(provenance, citations, scopes=()):
    """Bind original locators without re-sending their quoted source prose."""
    def positions(value):
        if isinstance(value, list):
            return [positions(row) for row in value]
        if isinstance(value, dict):
            fields = {'record', 'language', 'line_start', 'line_end', 'xpath', 'path', 'source_sha256',
                      'tei_sha256', 'start_record', 'end_record', 'original_id', 'block'}
            return {key: item for key, item in value.items() if key in fields}
        return value
    provenance = provenance or {}
    return {'block': provenance.get('block'), 'original_id': provenance.get('original_id'),
            'provenance_sha256': hashlib.sha256(_json(provenance).encode()).hexdigest(),
            'citations_sha256': hashlib.sha256(_json(citations).encode()).hexdigest(),
            'positions': {key: positions(value) for key, value in citations.items()} if isinstance(citations, dict)
                         else positions(citations), 'scopes': list(scopes)}


class AnswerCapture:
    def __init__(self, path, coordinator, *, candidate_limit=16):
        if type(candidate_limit) is not int or not 0 <= candidate_limit <= 64:
            raise ValueError('candidate_limit must be in 0..64')
        self.path, self.coordinator, self.candidate_limit = Path(path), coordinator, candidate_limit
        from .sidecar import validate_existing_sidecar, stamp_sidecar
        schema = {'captures': {'id', 'payload'}, 'answers': {'capture_id', 'answer_hash', 'event_id'}}
        validate_existing_sidecar(self.path, schema)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''CREATE TABLE IF NOT EXISTS captures(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS answers(capture_id TEXT PRIMARY KEY,answer_hash TEXT NOT NULL,
                    event_id TEXT NOT NULL);''')
        self.path.chmod(0o600)
        stamp_sidecar(self.path, schema)

    def capture(self, request, store, evidence, *, base_version, navigation_revision,
                association_revision, domain, gaps, source_resolver=None):
        episodes, concepts, associations, locators = {}, {}, {}, {}
        if getattr(store, 'release_binding', None) is not None:
            locators['release_binding'] = dict(store.release_binding)
        for row in evidence:
            episode = store.get_episode(row['episode_id'])
            episodes[episode.id] = asdict(episode)
            locators['episode:' + episode.id] = source_locator(
                row.get('provenance'), row.get('source_citations', {}), row.get('scopes', []))
            for association in row['associations']:
                associations[association['id']] = association
                concept = store.get_concept(association['concept_id'])
                concepts[concept.id] = asdict(concept)
        # Cheap candidate selection is only a search hint. It never authorizes
        # a new link: each candidate retains its complete source-bound record.
        haystack = request.question + '\n' + '\n'.join(row['summary'] for row in episodes.values())
        candidates = []
        for concept in store.concepts():
            if concept.id not in concepts and concept.name.strip() and concept.name in haystack:
                candidates.append(concept)
        candidates.sort(key=lambda row: (-len(row.name), row.id))
        for concept in candidates[:self.candidate_limit]:
            concepts[concept.id] = asdict(concept)
        for identifier in concepts:
            provenance = source_resolver('concepts', identifier) if source_resolver is not None else None
            original = (provenance or {}).get('original_id')
            metadata = (provenance or {}).get('metadata', {})
            citations = metadata.get('citations', {})
            selected = {original: citations.get(original, [])} if isinstance(citations, dict) else {}
            compact = ({**provenance, 'metadata': {'source': metadata.get('source', {}), 'citations': selected}}
                       if provenance else None)
            locators['concept:' + identifier] = source_locator(compact, selected,
                [provenance['block']] if provenance else [])
        payload = {'base_version': base_version, 'domain': domain,
            'scopes': None if request.allowed_scopes is None else list(request.allowed_scopes),
            'navigation_revision': navigation_revision, 'association_revision': association_revision,
            'request_id': request.request_id, 'user_id': request.user_id, 'question': request.question,
            'source_pack': {'concepts': list(concepts.values()), 'episodes': list(episodes.values()),
                            'associations': list(associations.values()), 'locators': locators},
            'gaps': [value if isinstance(value, dict) else {'reason': value} for value in gaps] + ([{
                'reason': 'candidate_limit', 'omitted_count': len(candidates) - self.candidate_limit}]
                if len(candidates) > self.candidate_limit else [])}
        encoded = _json(payload)
        identifier = hashlib.sha256(encoded.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT OR IGNORE INTO captures VALUES(?,?)', (identifier, encoded))
        return identifier

    def finalize(self, capture_id, answer, *, domain, user_id=None):
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError('Final answer must be nonempty text')
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT payload FROM captures WHERE id=?', (capture_id,)).fetchone()
        if row is None or hashlib.sha256(row[0].encode()).hexdigest() != capture_id:
            raise ValueError('Missing or altered answer source capture')
        payload = json.loads(row[0])
        if payload['domain'] != domain or payload['user_id'] != user_id:
            raise ValueError('Answer capture belongs to another domain or user')
        from .answer_growth import AnswerRecord
        event = AnswerRecord.create(base_version=payload['base_version'], domain=domain,
            scopes=payload['scopes'], navigation_revision=payload['navigation_revision'],
            association_revision=payload['association_revision'], questions=[payload['question']],
            answer=answer, source_pack=payload['source_pack'], gaps=payload['gaps'], origin='answer')
        digest = hashlib.sha256(answer.encode()).hexdigest()
        # Persist one final-text binding before fanout. If interrupted, the same
        # final answer can repair fanout without creating a second event.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT answer_hash,event_id FROM answers WHERE capture_id=?', (capture_id,)).fetchone()
            if old is not None and old != (digest, event.id):
                raise ValueError('A finalized answer cannot be replaced by a later draft')
            db.execute('INSERT OR IGNORE INTO answers VALUES(?,?,?)', (capture_id, digest, event.id))
        return self.coordinator.submit(event)
