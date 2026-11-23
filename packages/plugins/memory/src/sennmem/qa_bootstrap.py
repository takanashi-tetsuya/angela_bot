"""Resumable ordered Episode questions, with independent ordinal workers.

Source order is supplied explicitly by the import catalog. This is a source-
anchored initialization exercise, not an evaluation of unaided recall quality.
Complete records stream through bounded windows. An indivisible record blocks
the Episode instead of being truncated or skipped.
"""
from __future__ import annotations

from contextlib import closing
from copy import copy
from dataclasses import asdict
import json
import sqlite3

from .answer_growth import (AnswerRecord, GrowthQueue, NotDispatchedOutcome, RateLimitedOutcome, UnknownOutcomeError, _initialize, _model_binding,
                            canonical, digest, semantic_source_pack)
from .maintenance import _object
from .token_budget import TokenBudgetError
from .bootstrap_windows import check_model_request, partition_source_pack, window_metadata


QUESTION_PROMPT = (
    'Read this complete published Episode summary and ask one to three short, useful questions '
    'about what it says. Questions may concern actions, participants, conditions, causes, locations '
    'or reusable descriptions. Do not answer, invent missing details, extract graph records, or '
    'request a minimum number of abstract nodes. Return only the questions.'
)
ANSWER_PROMPT = (
    'Answer the supplied questions together using only the supplied published L2 records and '
    'source locators. This initialization includes its source Episode explicitly; it is not an '
    'unaided retrieval test. Cite only supplied concept/episode target pairs, retain negation, '
    'conditions and uncertainty, and record unanswered questions as gaps. Answer text is a '
    'retrieval trigger, never new source proof. Do not propose or modify graph records.'
)


def question_schema():
    return _object({'questions': {'type': 'array', 'minItems': 1, 'maxItems': 3,
                                  'items': {'type': 'string'}}})


def answer_schema():
    return _object({'answer': {'type': 'string'}, 'unknown': {'type': 'boolean'},
        'support_refs': {'type': 'array', 'items': _object({
            'target_kind': {'type': 'string', 'enum': ['concept', 'episode']},
            'target_id': {'type': 'string'}})},
        'gaps': {'type': 'array', 'items': _object({'question': {'type': 'string'}, 'reason': {'type': 'string'}})}})


def _answer_packet(anchor, questions, candidate_selection=None, window=None):
    if window is not None and candidate_selection is not None:
        visible = {row['id'] for row in anchor.source_pack['concepts']}
        candidate_selection = {**candidate_selection,
            'selected_ids': [identifier for identifier in candidate_selection['selected_ids'] if identifier in visible]}
    request = {'task': 'answer_bootstrap_questions', '_system_prompt': ANSWER_PROMPT,
        '_output_schema': answer_schema(), 'questions': questions,
        'source_pack': semantic_source_pack(anchor, include_associations=False),
        **({'candidate_selection': candidate_selection} if candidate_selection is not None else {})}
    if window is not None:
        request['source_window'] = {**window,
            'question_ids': [digest({'window': window['id'], 'ordinal': i, 'question': question})
                             for i, question in enumerate(questions)]}
        request['_system_prompt'] += (' This is one complete-record source window. Other windows may contain '
            'additional evidence; do not infer global absence or completeness from this window.')
    return request


class EpisodeBootstrap:
    def __init__(self, path, questioner, answerer, coordinator, *, episode_order=None,
                 source_locator=None, candidate_concepts=None):
        if getattr(questioner, 'purpose', 'lightweight') not in ('question_generation', 'lightweight'):
            raise ValueError('Episode questions must use the configured question_generation purpose (legacy: lightweight)')
        self.path = _initialize(path, {'state': {'id', 'binding', 'cursor'},
            'outcomes': {'ordinal', 'episode_id', 'event_id', 'status', 'outcome'}}, '''
            CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY,binding TEXT NOT NULL,cursor INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS outcomes(ordinal INTEGER PRIMARY KEY,episode_id TEXT NOT NULL,
                event_id TEXT,status TEXT NOT NULL,outcome TEXT NOT NULL);
            ''')
        self.queue = GrowthQueue(str(self.path) + '.calls.sqlite', lane='bootstrap')
        self.questioner, self.answerer, self.coordinator = questioner, answerer, coordinator
        self.episode_order = (tuple(episode_order) if episode_order is not None and not callable(episode_order)
                              else episode_order)
        self.source_locator = source_locator
        self.candidate_concepts = candidate_concepts
        self._order_cache_key, self._ordered_ids, self._order_digest = None, None, None

    def prepare_order(self, store, episode_order=None):
        """Validate the shared immutable order once before creating worker forks."""
        from .graph_cache import source_identity
        self.episode_order = self._order(store, episode_order)
        self._order_cache_key = (id(self.episode_order), getattr(store, 'graph_version', None), source_identity(store))
        return self.episode_order

    def fork(self):
        """One queue owner per worker; immutable order/models stay shared.

        A fork must stay with the same Episode through its source windows.
        Neither this object nor a fork is intended for simultaneous run_once calls.
        """
        worker = copy(self)
        worker.queue = GrowthQueue(self.queue.path, lane='bootstrap')
        worker._recovery_ordinal = None
        return worker

    def pending_ordinals(self, *, retry_deferred=False):
        """Ascending bounded-scheduler inputs, including partial/throttled Episodes.

        Completed out-of-order rows are excluded. Historical deferred rows below
        the existing cursor are opt-in and still require their normal proof gate.
        """
        if self._ordered_ids is None:
            raise ValueError('Prepare the immutable Episode order before scheduling workers')
        if type(retry_deferred) is not bool:
            raise ValueError('retry_deferred must be an explicit boolean')
        with closing(sqlite3.connect(self.path)) as db:
            state = db.execute('SELECT cursor FROM state WHERE id=1').fetchone()
            outcomes = dict(db.execute('SELECT ordinal,status FROM outcomes'))
        cursor = 0 if state is None else state[0]
        pending = {ordinal for ordinal in range(cursor, len(self._ordered_ids))
                   if outcomes.get(ordinal) != 'completed'}
        if retry_deferred:
            pending.update(ordinal for ordinal, status in outcomes.items() if status == 'deferred')
        return tuple(sorted(pending))

    def _order(self, store, explicit):
        order = explicit if explicit is not None else self.episode_order
        from .graph_cache import source_identity
        key = (id(order), getattr(store, 'graph_version', None), source_identity(store))
        if isinstance(order, tuple) and key == self._order_cache_key:
            guard = getattr(store, 'assert_unchanged', None)
            if guard is not None:
                guard()
            return self._ordered_ids
        if callable(order):
            order = order(store)
        if order is None:
            raise ValueError('Bootstrap needs explicit original Episode order from its source catalog')
        order = list(order)
        if any(not isinstance(key, str) or not key for key in order) or len(set(order)) != len(order):
            raise ValueError('Bootstrap Episode order must have unique nonempty IDs')
        visible = {row.id for row in store.episodes()}
        if set(order) != visible:
            raise ValueError('Explicit bootstrap order must cover exactly the authorized Episode set')
        self._order_cache_key, self._ordered_ids, self._order_digest = key, tuple(order), digest(order)
        return self._ordered_ids

    def run_once(self, store, *, base_version, domain='default', scopes=None,
                 navigation_revision=0, association_revision=0, episode_order=None, retry_deferred=False,
                 ordinal=None):
        if type(retry_deferred) is not bool:
            raise ValueError('retry_deferred must be an explicit boolean')
        self._recovery_ordinal = None
        order = self._order(store, episode_order)
        if ordinal is not None and (type(ordinal) is not int or not 0 <= ordinal < len(order)):
            raise ValueError('Explicit Episode ordinal must belong to the original ordered source')
        binding = canonical({'contract': 'episode-question-bootstrap-v1', 'base_version': base_version,
                             'domain': domain, 'scopes': None if scopes is None else sorted(scopes),
                             'episode_order_sha256': self._order_digest, 'episode_count': len(order),
                             'question_prompt': QUESTION_PROMPT,
                             'answer_prompt': ANSWER_PROMPT,
                             'question_model': _model_binding(self.questioner),
                             'answer_model': _model_binding(self.answerer)})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute('SELECT binding,cursor FROM state WHERE id=1').fetchone()
            if state is None:
                db.execute('INSERT INTO state VALUES(1,?,0)', (binding,))
                cursor = 0
            else:
                if state[0] != binding:
                    raise ValueError('Bootstrap source/order/prompt contract changed; reuse is forbidden')
                cursor = state[1]
            if ordinal is not None:
                cursor = ordinal
        if retry_deferred:
            recovery = self._select_deferred_recovery(ordinal=ordinal)
            if recovery is not None:
                cursor = self._recovery_ordinal = recovery
        if cursor == len(order):
            return None
        with closing(sqlite3.connect(self.path)) as db:
            completed = db.execute("SELECT episode_id,outcome FROM outcomes WHERE ordinal=? AND status='completed'",
                                   (cursor,)).fetchone()
        if completed is not None:
            if completed[0] != order[cursor]:
                raise ValueError('Completed Episode ordinal differs from the immutable source order')
            return json.loads(completed[1])
        episode = store.get_episode(order[cursor])
        graph = getattr(store, 'diffusion_graph', None)
        associations = (list(graph.episode_associations.get(episode.id, ())) if graph is not None else
                        [row for row in store.associations() if row.episode_id == episode.id])
        concept_ids = {row.concept_id for row in associations}
        # This optional program-owned retrieval supplies additional existing candidates;
        # a model cannot invent endpoint IDs by returning them in answer text.
        candidate_selection, selection_gaps = None, []
        if self.candidate_concepts is not None:
            extra = self.candidate_concepts(store, episode)
            if isinstance(extra, dict):
                if (set(extra) != {'selected_ids', 'omitted_ids', 'scope', 'semantic_search_complete'}
                        or any(not isinstance(extra[key], list) or any(not isinstance(value, str) or not value
                            for value in extra[key]) for key in ('selected_ids', 'omitted_ids'))
                        or len(set(extra['selected_ids'])) != len(extra['selected_ids'])
                        or set(extra['selected_ids']) & set(extra['omitted_ids'])
                        or not isinstance(extra['scope'], str) or not extra['scope']
                        or extra['semantic_search_complete'] is not False):
                    raise ValueError('Invalid bounded bootstrap candidate selection')
                candidate_selection = extra
                concept_ids.update(extra['selected_ids'])
                if extra['omitted_ids']:
                    selection_gaps.append({'reason': 'bootstrap_extra_candidate_limit',
                        'omitted_concept_ids': list(extra['omitted_ids']), 'scope': extra['scope']})
            else:
                concept_ids.update(extra)
        concepts = [store.get_concept(identifier) for identifier in sorted(concept_ids)]
        locators = {'episode:' + episode.id: {'source': episode.source}}
        if self.source_locator is not None:
            locators.update(self.source_locator(store, episode, concepts))
        pack = {'episodes': [asdict(episode)], 'concepts': [asdict(row) for row in concepts],
                'associations': [asdict(row) for row in associations], 'locators': locators}
        anchor = AnswerRecord.create(base_version=base_version, domain=domain, scopes=scopes,
            navigation_revision=0, association_revision=0, questions=['Source-anchored Episode initialization'],
            answer='', source_pack=pack, origin='bootstrap-anchor:' + digest({'order': self._order_digest, 'ordinal': cursor}))
        anchor.verify_sources(store)
        self.queue.submit(anchor)
        prior = self.queue.status(anchor.id)
        if prior['status'] not in ('pending', 'running'):
            # Publication/fanout and the cursor live in different files. A crash
            # between them recovers the durable result, never another model call.
            if prior['status'] == 'completed':
                self._advance(cursor, episode.id, prior['outcome'])
            return prior['outcome']
        # One source window per invocation keeps the existing two-call budget.
        # The same worker may continue its still-owned parent; another process
        # must use the queue's normal dead-owner recovery.
        with closing(sqlite3.connect(self.queue.path)) as db:
            owner = db.execute('SELECT owner FROM jobs WHERE id=?', (anchor.id,)).fetchone()[0]
        claimed = ((anchor.id, anchor) if prior['status'] == 'running' and owner == self.queue.owner
                   else self.queue.claim(job_id=anchor.id))
        if claimed is None:
            return {'status': 'busy', 'ordinal': cursor, 'episode_id': episode.id}
        job_id, claimed_event = claimed
        if job_id != anchor.id:
            raise ValueError('Bootstrap claim does not match its requested Episode ordinal')
        try:
            captured = self.queue.saved(job_id, 'captured_revisions')
            revisions = (captured['response'] if captured is not None else self.queue.checkpoint(
                job_id, 'captured_revisions', {'navigation_revision': navigation_revision,
                                             'association_revision': association_revision}))
            question_request = {
                'task': 'ask_episode_questions', '_system_prompt': QUESTION_PROMPT,
                '_output_schema': question_schema(),
                'episode': {'id': episode.id, 'summary': episode.summary}}
            check_model_request(self.questioner, question_request)
            questions = self.queue.step(job_id, 'questions', question_request, self.questioner)
            if (not isinstance(questions, dict) or set(questions) != {'questions'}
                    or not isinstance(questions['questions'], list) or not 1 <= len(questions['questions']) <= 3
                    or any(not isinstance(q, str) or not q.strip() for q in questions['questions'])):
                raise ValueError('Question generation must return one to three complete questions')
            questions = list(dict.fromkeys(q.strip() for q in questions['questions']))
            window_plan = self.queue.saved(job_id, 'answer_window_plan')
            if window_plan is None:
                full_request = _answer_packet(anchor, questions, candidate_selection)
                try:
                    check_model_request(self.answerer, full_request)
                    parts = [pack]
                except TokenBudgetError:
                    # Plan complete dependency closures before sending any
                    # answer window. The conservative ordinal/total reserve
                    # is replaced by actual values and checked again below.
                    maximum = max(1, sum(len(pack[key]) for key in ('concepts', 'episodes', 'associations')))
                    def fits(part):
                        value = anchor.to_dict()
                        value['source_pack'] = part
                        child = AnswerRecord.from_dict(value)
                        meta = window_metadata(pack, part, maximum, maximum)
                        return check_model_request(self.answerer, _answer_packet(child, questions, candidate_selection, meta))
                    parts = partition_source_pack(pack, fits, repeat_episode_ids=[episode.id])
                    window_plan = {'response': self.queue.checkpoint(job_id, 'answer_window_plan', {
                        'parent_source_pack_sha256': digest(pack), 'windows': parts})}
            if window_plan is not None:
                plan = window_plan['response']
                if plan['parent_source_pack_sha256'] != digest(pack):
                    raise ValueError('Bootstrap source window plan changed since its checkpoint')
                parts = plan['windows']
                completed = []
                for window_number in range(len(parts)):
                    saved = self.queue.saved(job_id, f'window-{window_number:06d}-result')
                    if saved is None:
                        break
                    completed.append(saved['response'])
                if len(completed) == len(parts):
                    result = self._complete_windows(job_id, cursor, episode.id, questions, completed)
                    self._advance(cursor, episode.id, result)
                    return result
                window_number = len(completed)
                child_pack = parts[window_number]
                meta = window_metadata(pack, child_pack, window_number, len(parts))
                child_value = anchor.to_dict()
                child_value['source_pack'] = child_pack
                child_anchor = AnswerRecord.from_dict(child_value)
                answer_request = _answer_packet(child_anchor, questions, candidate_selection, meta)
                answer_stage = f'window-{window_number:06d}-answer'
            else:
                child_pack, child_anchor, meta = pack, anchor, None
                answer_request, answer_stage = _answer_packet(anchor, questions, candidate_selection), 'answer'
            check_model_request(self.answerer, answer_request)
            reply = self.queue.step(job_id, answer_stage, answer_request, self.answerer)
            if (not isinstance(reply, dict) or set(reply) != {'answer', 'unknown', 'support_refs', 'gaps'}
                    or not isinstance(reply['answer'], str) or type(reply['unknown']) is not bool
                    or not isinstance(reply['support_refs'], list) or not isinstance(reply['gaps'], list)):
                raise ValueError('Invalid source-anchored answer')
            allowed = {(kind, row['id']) for kind, table in (('episode', 'episodes'), ('concept', 'concepts'))
                       for row in child_pack[table]}
            if any(not isinstance(ref, dict) or set(ref) != {'target_kind', 'target_id'}
                   or (ref['target_kind'], ref['target_id']) not in allowed for ref in reply['support_refs']):
                raise ValueError('Answer cited an endpoint outside its source packet')
            if any(not isinstance(gap, dict) or set(gap) != {'question', 'reason'}
                   or gap['question'] not in questions or not isinstance(gap['reason'], str)
                   or not gap['reason'].strip() for gap in reply['gaps']):
                raise ValueError('Answer gaps must reference supplied questions with explicit reasons')
            if not reply['unknown'] and (not reply['answer'].strip() or not reply['support_refs']):
                raise ValueError('A known answer needs text and supplied evidence references')
            if reply['unknown'] and not reply['gaps']:
                raise ValueError('An unknown answer must preserve an explicit question-bound gap')
            child_anchor.verify_sources(store)
            event = AnswerRecord.create(base_version=base_version, domain=domain, scopes=scopes,
                navigation_revision=revisions['navigation_revision'], association_revision=revisions['association_revision'],
                questions=questions, answer=reply['answer'], source_pack=child_pack,
                gaps=[*reply['gaps'], *selection_gaps,
                      *([{'reason': 'bootstrap_source_window', **meta}] if meta is not None else [])],
                origin='episode-bootstrap' if meta is None else 'episode-bootstrap-window:' + meta['id'])
            # Durable immutable event first; each maintenance lane can independently
            # recover an interrupted fanout without re-asking or re-answering.
            result = {'status': 'completed', 'episode_id': episode.id, 'ordinal': cursor,
                      'questions': questions, 'unknown': reply['unknown'],
                      **self.coordinator.submit(event)}
            if meta is not None:
                result['window'] = meta
                self.queue.checkpoint(job_id, f'window-{window_number:06d}-result', result)
                completed.append(result)
                if len(completed) < len(parts):
                    pending = {**result, 'status': 'window_pending'}
                    self.queue.requeue(job_id, pending)
                    return pending
                result = self._complete_windows(job_id, cursor, episode.id, questions, completed)
            else:
                self.queue.finish(job_id, 'completed', result)
        except NotDispatchedOutcome as error:
            result = {'status': 'pending', 'episode_id': episode.id, 'ordinal': cursor,
                      'stage': error.stage, 'reason': str(error)}
            if error.receipt is not None:
                result['not_dispatched_receipt'] = error.receipt
            self.queue.requeue(job_id, result)
        except RateLimitedOutcome as error:
            result = {'status': 'rate_limited', 'episode_id': episode.id, 'ordinal': cursor,
                      'stage': error.stage, 'reason': str(error)}
            if error.receipt is not None:
                result['rate_limit_receipt'] = error.receipt
            self.queue.requeue(job_id, result)
        except TokenBudgetError as error:
            result = {'status': 'failed', 'episode_id': episode.id, 'ordinal': cursor,
                      'error_type': type(error).__name__, 'reason': str(error), 'source_not_skipped': True}
            self.queue.finish(job_id, 'failed', result)
        except UnknownOutcomeError as error:
            result = {'status': 'uncertain', 'episode_id': episode.id, 'ordinal': cursor, 'reason': str(error)}
            self.queue.finish(job_id, 'uncertain', result)
        except Exception as error:
            result = {'status': 'failed', 'episode_id': episode.id, 'ordinal': cursor,
                      'error_type': type(error).__name__}
            self.queue.finish(job_id, 'failed', result)
        if result['status'] == 'completed':
            self._advance(cursor, episode.id, result)
        return result

    def _complete_windows(self, job_id, cursor, episode_id, questions, completed):
        result = {**completed[-1], 'status': 'completed', 'episode_id': episode_id, 'ordinal': cursor,
            'questions': questions, 'unknown': any(row['unknown'] for row in completed),
            'maintenance_event_ids': [row['event_id'] for row in completed],
            'source_windows': [row['window'] for row in completed]}
        self.queue.finish(job_id, 'completed', result)
        return result

    def _select_deferred_recovery(self, *, ordinal=None):
        """Explicitly reopen only proven pre-dispatch input-overflow jobs.

        The original outcome and failed request remain immutable audit data.
        A response/output failure or unknown dispatch is never a retry source.
        """
        self._recovery_path = _initialize(str(self.path) + '.recoveries.sqlite', {
            'recoveries': {'ordinal', 'event_id', 'prior_outcome', 'status'}}, '''
            CREATE TABLE IF NOT EXISTS recoveries(ordinal INTEGER PRIMARY KEY,event_id TEXT NOT NULL,
                prior_outcome TEXT NOT NULL,status TEXT NOT NULL);''')
        with closing(sqlite3.connect(self._recovery_path)) as db:
            active = db.execute("SELECT ordinal,event_id FROM recoveries WHERE status='running'"
                + ('' if ordinal is None else ' AND ordinal=?') + ' ORDER BY ordinal LIMIT 1',
                () if ordinal is None else (ordinal,)).fetchone()
        if active is not None:
            # Recover a crash after archiving but before reopening the known
            # pre-dispatch job. Never reset failed/uncertain window calls.
            with closing(sqlite3.connect(self.queue.path)) as db, db:
                db.execute("UPDATE jobs SET status='pending',owner=NULL,outcome=NULL WHERE id=? AND status='deferred'",
                           (active[1],))
            return active[0]
        with closing(sqlite3.connect(self.path)) as db:
            candidates = db.execute("SELECT ordinal,outcome FROM outcomes WHERE status='deferred'"
                + ('' if ordinal is None else ' AND ordinal=?') + ' ORDER BY ordinal',
                () if ordinal is None else (ordinal,)).fetchall()
        for ordinal, prior_outcome in candidates:
            origin = 'bootstrap-anchor:' + digest({'order': self._order_digest, 'ordinal': ordinal})
            with closing(sqlite3.connect(self.queue.path)) as db:
                candidate = next(((identifier, encoded) for identifier, encoded in db.execute(
                    "SELECT id,event FROM jobs WHERE status='deferred'")
                    if AnswerRecord(encoded).origin == origin), None)
                if candidate is None:
                    continue
                identifier, _ = candidate
                failures = db.execute("SELECT stage,request,error_type FROM steps WHERE job_id=? AND status='failed'",
                                      (identifier,)).fetchall()
            if not failures:
                continue
            proven = True
            for stage, encoded_request, error_type in failures:
                if error_type != 'TokenBudgetError' or stage not in {'questions', 'answer'}:
                    proven = False
                    break
                request = json.loads(encoded_request)
                model = self.questioner if stage == 'questions' else self.answerer
                if request['model'] != _model_binding(model):
                    proven = False
                    break
                try:
                    check_model_request(model, request['payload'])
                except TokenBudgetError:
                    pass
                else:
                    proven = False
                    break
            if not proven:
                continue
            # Commit the old outcome audit before changing the queue claim.
            with closing(sqlite3.connect(self._recovery_path)) as db, db:
                db.execute('INSERT OR IGNORE INTO recoveries VALUES(?,?,?,?)',
                           (ordinal, identifier, prior_outcome, 'running'))
                saved = db.execute('SELECT event_id,prior_outcome,status FROM recoveries WHERE ordinal=?',
                                   (ordinal,)).fetchone()
                if saved != (identifier, prior_outcome, 'running'):
                    raise ValueError('Deferred recovery audit differs from the original outcome')
            with closing(sqlite3.connect(self.queue.path)) as db, db:
                db.execute("UPDATE jobs SET status='pending',owner=NULL,outcome=NULL WHERE id=? AND status='deferred'",
                           (identifier,))
            return ordinal
        return None

    def _advance(self, cursor, episode_id, result):
        if not isinstance(result, dict):
            raise ValueError('A completed bootstrap task has no durable outcome')
        if self._recovery_ordinal == cursor:
            with closing(sqlite3.connect(self._recovery_path)) as audit:
                archived = audit.execute('SELECT prior_outcome FROM recoveries WHERE ordinal=?', (cursor,)).fetchone()
            if archived is None:
                raise ValueError('Recovered outcome requires its original deferred audit')
            result['recovered_input_overflow'] = {'prior_outcome': json.loads(archived[0]),
                'audit_path': str(self._recovery_path)}
            with closing(sqlite3.connect(self.path)) as db, db:
                changed = db.execute('UPDATE outcomes SET event_id=?,status=?,outcome=? WHERE ordinal=? AND episode_id=?',
                    (result.get('event_id'), result['status'], canonical(result), cursor, episode_id)).rowcount
                if changed != 1:
                    raise ValueError('Recovered outcome lost its original Episode row')
            with closing(sqlite3.connect(self._recovery_path)) as audit, audit:
                audit.execute("UPDATE recoveries SET status='completed' WHERE ordinal=?", (cursor,))
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT cursor FROM state WHERE id=1').fetchone()[0]
            expected = (episode_id, result.get('event_id'), result['status'], canonical(result))
            db.execute('INSERT OR IGNORE INTO outcomes VALUES(?,?,?,?,?)', (cursor, *expected))
            saved = db.execute('SELECT episode_id,event_id,status,outcome FROM outcomes WHERE ordinal=?', (cursor,)).fetchone()
            if saved != expected:
                raise ValueError('Completed Episode ordinal already has a different durable outcome')
            # Later completions are durable immediately, but cannot move the
            # sequential cursor over a failed, busy or partly answered Episode.
            while db.execute("SELECT 1 FROM outcomes WHERE ordinal=? AND status='completed'", (current,)).fetchone():
                current += 1
            db.execute('UPDATE state SET cursor=? WHERE id=1', (current,))

    def outcomes(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT outcome FROM outcomes ORDER BY ordinal')]
