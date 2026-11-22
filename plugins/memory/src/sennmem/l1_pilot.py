"""Pilot checks for the P5 commit driver (docs/l1_initialization_redesign.md section 7).

``pilot_report`` computes, from a driver state, the gates of section 7.4 that a
program can decide and the measurements used to set the full-run limits.
``audit_sample`` draws the fixed-seed human audit of Q4 and Q5 and writes the
sheets; ``audit_score`` scores them once they are filled in. ``preflight``
checks a run's inputs and host before it starts.

None of these takes the driver lock, writes into the state or calls a model.
The report may embed node texts that no wave stored yet, through the local
embedding server, only when it is given that client.
"""
from __future__ import annotations

import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import time
from types import SimpleNamespace

from .answer_growth import digest
from .l1_driver import (CONTRACT, EXPORT_CONTRACT, LEGACY_EXPORT_CONTRACT, STAGES, DriverState, _sha, _transport_report, chained_plans,
                        extend_document)

REPORT_CONTRACT = 'sennmem-l1-pilot-report-v1'
AUDIT_CONTRACT = 'sennmem-l1-audit-sample-v1'
CORPUS_EPISODES = 12280
# Plan B enforces no visible request budget; a request above the window data budget is flagged instead.
VISIBLE_LIMIT = 12000
GATES = {'H1': {'model_mismatch': 0, 'over_visible_limit': 0},
         'H2': {'blocked': 0, 'recoveries': 2},
         'H3': {'format_failures': 2, 'truncated': 0},
         'H4': {'tool_failure_share': .05},
         'H6': {'memory_peak_bytes': 4 * 2**30},
         'H7': {'extrapolated_tokens': 86_000_000},
         'Q1': {'japanese_share': .98},
         'Q2': {'hardlinks_per_linked_node': 1.5, 'dead_ends': 0},
         'Q3': {'coverage_gap_share': .10},
         'Q4': {'paraphrase_share': .20, 'wrong_hardlink_share': .05, 'missed_reuse_share': .15},
         'Q5': {'agreement': .90}}
FORMAT_FAILURES = ('proposal_transport_invalid', 'proposal_invalid', 'review_transport_invalid', 'review_invalid')
TOOL_FAILURES = ('tool_call', 'unexpected_turns')
DUPLICATE_SIMILARITY = .85
RATE_WINDOW_SECONDS = 600
LOG_NAME = 'driver.runtime.log'
NODE_COLUMNS = ('id', 'node_id', 'kind', 'label', 'hardlinks', 'episode_paraphrase', 'wrong_hardlinks',
                'missed_reuse', 'note')
VERDICT_COLUMNS = ('id', 'window', 'item', 'kind', 'label', 'model_verdict', 'agree', 'note')
YES, NO = frozenset({'yes', 'y', '1', '是'}), frozenset({'no', 'n', '0', '否'})


def bound_sources(binding):
    """The window plan, seed and release a driver state is bound to, hash-checked again."""
    from .l1_reuse_index import load_seed
    from .l1_seed import _ReleaseTargets
    from .l1_windows import load_window_plan, verified_release

    paths = binding['sources']
    release, release_binding = verified_release(paths['release'])
    plan, windows = load_window_plan(paths['plan'])
    document, entities, _ = load_seed(paths['seed']['seed'], release_binding['manifest_sha256'])
    if (release_binding['manifest_sha256'] != binding['release_manifest_sha256']
            or plan['windows_sha256'] != binding['windows_sha256']
            or digest(document) != binding['seed_document_sha256']):
        raise ValueError('The bound release, window plan or seed changed since the run started')
    return SimpleNamespace(release=release, windows=windows, seed=document, entities=entities,
                           targets=_ReleaseTargets(release))


class _Run:
    """One driver state read without its lock: windows, steps and the replayed commit log."""

    def __init__(self, state_dir, sources=None):
        self.state = DriverState(state_dir)
        self.root, self.binding = self.state.root, self.state.binding
        self.sources = sources if sources is not None else bound_sources(self.binding)
        read = self.state._read
        self.plan_windows = {window['id']: window for window in self.sources.windows}
        self.windows = {}
        for ordinal, identifier, wave, status, outcome, candidates in read(
                'SELECT ordinal, id, wave, status, outcome, candidates FROM windows ORDER BY ordinal'):
            self.windows[identifier] = {'ordinal': ordinal, 'id': identifier, 'wave': wave, 'status': status,
                                        'outcome': json.loads(outcome) if outcome else None,
                                        'candidates': json.loads(candidates) if candidates else None,
                                        'episodes': self.plan_windows[identifier]['episodes']}
        rows = read('SELECT seq, window, plan, chain_sha256, result FROM commits ORDER BY seq')
        bind_result = self.binding['contract'] == CONTRACT
        self.plans, self.head = chained_plans(rows if bind_result else [row[:4] for row in rows],
                                              dict(read('SELECT key, value FROM meta'))['genesis'],
                                              bind_result=bind_result)
        self.commits = [{'seq': seq, 'window': window, 'plan': plan, 'result': json.loads(result)}
                        for (seq, window, _, _, result), plan in zip(rows, self.plans)]
        self.steps = [{'window': window, 'stage': stage, 'status': status, 'dispatches': dispatches,
                       'request': json.loads(request), 'response': json.loads(response) if response else None}
                      for window, stage, status, dispatches, request, response in read(
                          'SELECT window, stage, status, dispatches, request, response FROM steps '
                          'ORDER BY window, stage')]
        self.refs = {step['window']: step['request']['refs'] for step in self.steps if step['stage'] == 'propose'}
        self.seed_ids = {row['id'] for row in self.sources.seed['index_nodes']}
        self.new_nodes = {}
        for commit in self.commits:
            wave = self.windows[commit['window']]['wave']
            for operation in commit['plan']['operations']:
                for node in operation['nodes']:
                    self.new_nodes[node['id']] = {'node': node, 'window': commit['window'], 'seq': commit['seq'],
                                                  'wave': wave}

    def document(self):
        return extend_document(self.sources.seed, self.plans, self.sources.targets)


def _japanese(text):
    from .l1_name_evaluation import _HANGUL
    from .l1_reuse_index import KANA_KANJI

    return bool(KANA_KANJI.search(text)) and not _HANGUL.search(text)


def _share(part, whole):
    return round(part / whole, 6) if whole else None


def _spread(values):
    values = sorted(value for value in values if type(value) in (int, float) and math.isfinite(value))
    if not values:
        return None
    rank = lambda share: values[max(0, math.ceil(share * len(values)) - 1)]
    return {'count': len(values), 'p50': rank(.5), 'p90': rank(.9), 'max': values[-1], 'sum': round(sum(values), 3)}


def _usage_total(usage):
    if type(usage.get('total_tokens')) is int:
        return usage['total_tokens']
    return sum(usage.get(key, 0) for key in ('input_tokens', 'output_tokens') if type(usage.get(key)) is int)


def _calls(run, tokenizer):
    """(calls, attempts): one row per dispatch directory and per transport attempt."""
    from .l1_propose import request_tokens

    calls, attempts = [], []
    for step in run.steps:
        stage = 'review' if step['stage'].startswith('review') else 'propose'
        visible = request_tokens(step['request'], tokenizer)
        for number in range(1, step['dispatches'] + 1):
            workdir = (run.root / 'calls' / step['window'] / step['stage'] / f'dispatch-{number:03d}').resolve()
            report = _transport_report(workdir / 'run_report.json')
            rows = [row for row in (report or {}).get('attempts', ()) if isinstance(row, dict)]
            usage = (report or {}).get('usage') or {}
            calls.append({'window': step['window'], 'stage': stage, 'step': step['stage'], 'workdir': str(workdir),
                          'report': report is not None, 'success': bool(report) and report.get('success') is True,
                          'error_kind': (report or {}).get('error_kind'), 'visible_tokens': visible,
                          'usage': usage, 'elapsed_seconds': (report or {}).get('elapsed_seconds'),
                          'attempts': len(rows)})
            for index, row in enumerate(rows, 1):
                attempts.append({'key': (str(workdir), index), 'stage': stage, 'error_kind': row.get('error_kind'),
                                 'rate_limited': row.get('rate_limited') is True, 'visible_tokens': visible,
                                 'exit_forced': row.get('exit_forced_after_result') is True,
                                 'usage': row.get('usage') if isinstance(row.get('usage'), dict) else {}})
    return calls, attempts


def _timestamp(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M:%S,%f').timestamp()


def _throttles(run, attempts):
    """Each rate-limited attempt with the calls on the wire and the input rate of the 10 minutes before it."""
    log = run.root / (LOG_NAME + '.jsonl')
    throttled = [row for row in attempts if row['rate_limited']]
    if not throttled:
        return {'count': 0, 'events': [], 'log': log.is_file()}
    if not log.is_file():
        return {'count': len(throttled), 'events': None, 'log': False}
    by_key = {row['key']: row for row in attempts}
    active, finished, events = set(), [], []
    for line in log.read_text(encoding='utf-8').splitlines():
        try:
            row = json.loads(line)
            name, fields = row['event'], row['fields']
            moment = _timestamp(row['timestamp'])
        except (ValueError, KeyError, TypeError):
            continue
        if name == 'process.started':
            active.clear()  # A killed process never logged the end of its attempts.
        if name not in {'model.attempt.start', 'model.attempt.done'}:
            continue
        key = (str(fields.get('path')), fields.get('attempt'))
        if name == 'model.attempt.start':
            active.add(key)
            continue
        attempt = by_key.get(key)
        if attempt is not None and attempt['rate_limited']:
            recent = [row for when, row in finished if moment - RATE_WINDOW_SECONDS < when <= moment]
            minutes = RATE_WINDOW_SECONDS / 60
            events.append({'stage': attempt['stage'], 'active': len(active | {key}),
                           'visible_tokens_per_minute': round(sum(row['visible_tokens'] for row in recent) / minutes),
                           'input_tokens_per_minute': round(sum(row['usage'].get('input_tokens', 0)
                                                                for row in recent) / minutes)})
        active.discard(key)
        if attempt is not None:
            finished.append((moment, attempt))
    return {'count': len(throttled), 'events': events, 'log': True}


def _limits_advice(throttles):
    """Section 7.3: the limits of the first full-run segment."""
    if not throttles['count']:
        return {'rule': 'no_429', 'initial': 4, 'maximum': 8,
                'then': 'maximum 16 when segment 1 also has no 429'}
    if not throttles['events']:
        return {'rule': '429_without_log', 'note': 'the runtime log is missing; c and R cannot be measured'}
    concurrency = min(row['active'] for row in throttles['events'])
    rate = min(row['visible_tokens_per_minute'] for row in throttles['events'])
    return {'rule': '429', 'concurrency': concurrency, 'visible_tokens_per_minute': rate,
            'maximum': max(1, concurrency - 1), 'tokens_per_minute': int(.7 * rate) or None}


def _unit_records(paths):
    rows = []
    for path in paths:
        values = dict(line.split('=', 1) for line in Path(path).read_text(encoding='utf-8').splitlines()
                      if '=' in line)
        peak = values.get('MemoryPeak', '').strip()
        rows.append({'file': str(Path(path).absolute()), 'memory_peak_bytes': int(peak) if peak.isdigit() else None,
                     'result': values.get('Result', '').strip() or None,
                     'exec_main_status': values.get('ExecMainStatus', '').strip() or None})
    return rows


def _export_check(run, export, document):
    from .l1_windows import read_artifact
    from .maintenance import _navigation

    directory = read_artifact(export, EXPORT_CONTRACT if run.binding['contract'] == CONTRACT
                              else LEGACY_EXPORT_CONTRACT)
    meta = json.loads((directory / 'driver.json').read_bytes())
    exported = json.loads((directory / 'document.json').read_bytes())
    try:
        valid = digest(_navigation(exported, run.sources.targets)) == digest(exported)
    except ValueError:
        valid = False
    return {'path': str(directory), 'chain': meta['chain_sha256'] == run.head,
            'commits': meta['commits'] == len(run.plans),
            'document': digest(exported) == meta['document_sha256'] == digest(document), 'navigation': valid}


def _replay(run):
    """Each stored wave base against the replayed log, then the full document."""
    bases = run.state._read('SELECT number, base_seq, base_sha256 FROM waves ORDER BY base_seq, number')
    document, applied, mismatched = run.sources.seed, 0, []
    for number, base_seq, base_sha in bases:
        document = extend_document(document, run.plans[applied:base_seq], run.sources.targets)
        applied = base_seq
        if digest(document) != base_sha:
            mismatched.append(number)
    document = extend_document(document, run.plans[applied:], run.sources.targets)
    return document, {'wave_bases': len(bases), 'mismatched_waves': mismatched}


def _vectors(run, nodes, embedder):
    """Unit vectors of each node's definition text; missing ones are embedded only with a client."""
    import numpy as np

    texts = {node_id: (f'{row["node"]["label"]}：{row["node"]["description"]}'
                       if row['node'].get('description', '').strip() else row['node']['label'])
             for node_id, row in nodes.items()}
    stored = dict(run.state._read('SELECT sha256, vector FROM vectors'))
    vectors = {node_id: np.frombuffer(stored[_sha(text)], dtype=np.float32) for node_id, text in texts.items()
               if _sha(text) in stored}
    missing = [node_id for node_id in texts if node_id not in vectors]
    if missing and embedder is not None:
        client, identity = embedder
        if identity != run.binding['index']['embedding']:
            raise ValueError('The embedding client differs from the model the run is bound to')
        vectors.update(zip(missing, client.embed([texts[node_id] for node_id in missing])))
        missing = []
    return {node_id: vector / (np.linalg.norm(vector) or 1.) for node_id, vector in vectors.items()}, missing


def _duplicates(run, embedder):
    """Same-wave, same-kind new node pairs at or above ``DUPLICATE_SIMILARITY``."""
    import numpy as np

    vectors, missing = _vectors(run, run.new_nodes, embedder)
    groups = {}
    for node_id, row in run.new_nodes.items():
        if node_id in vectors:
            groups.setdefault((row['wave'], row['node']['kind']), []).append(node_id)
    pairs, involved = 0, set()
    for members in groups.values():
        if len(members) < 2:
            continue
        matrix = np.stack([vectors[node_id] for node_id in members])
        similar = np.triu(matrix @ matrix.T >= DUPLICATE_SIMILARITY, k=1)
        pairs += int(similar.sum())
        for left, right in zip(*np.nonzero(similar)):
            involved.update((members[left], members[right]))
    return {'threshold': DUPLICATE_SIMILARITY, 'pairs': pairs, 'nodes_in_pairs': len(involved),
            'share_of_new_nodes': _share(len(involved), len(run.new_nodes)), 'unembedded_nodes': len(missing),
            'p6_before_full_run': (len(involved) > .1 * len(run.new_nodes)) if not missing else None}


def _gate(passed, **values):
    return {'passed': passed, **values}


def pilot_report(state_dir, *, export=None, unit_records=(), audit=None, embedder=None, sources=None):
    """Section 7.4 gates and measurements of one driver state; reads only and calls no model."""
    from .token_budget import load_tokenizer

    run = _Run(state_dir, sources)
    settings = run.binding['settings']
    windows = list(run.windows.values())
    statuses = {}
    for window in windows:
        statuses[window['status']] = statuses.get(window['status'], 0) + 1
    settled = [window for window in windows if window['status'] != 'pending']
    committed = [window for window in windows if window['status'] == 'committed']
    failures = {}
    for window in windows:
        if window['status'] == 'failed':
            failures[window['outcome']['kind']] = failures.get(window['outcome']['kind'], 0) + 1
    tokenizer = load_tokenizer('l1-pilot-report', 'tiktoken:o200k_base')
    calls, attempts = _calls(run, tokenizer)
    kinds = {}
    for row in attempts:
        if row['error_kind'] is not None:
            kinds[row['error_kind']] = kinds.get(row['error_kind'], 0) + 1
    gates = {}

    visible = {stage: _spread([step['visible_tokens'] for step in calls if step['stage'] == stage])
               for stage in STAGES}
    over = sorted({(row['window'], row['step']) for row in calls if row['visible_tokens'] > VISIBLE_LIMIT})
    gates['H1'] = _gate(kinds.get('model_mismatch', 0) == 0 and not over, model_mismatch=kinds.get('model_mismatch', 0),
                        over_visible_limit=len(over), visible_limit=VISIBLE_LIMIT,
                        over_visible_steps=[list(row) for row in over],
                        note='Plan B has no visible budget check; requests above the window data budget are counted')

    blocked = run.state.blocked()
    recoveries = [{'number': number, 'window': window, 'stage': stage, 'decision': decision,
                   'reason': json.loads(record)['reason']}
                  for number, window, stage, decision, record in run.state._read(
                      'SELECT number, window, stage, decision, record FROM recoveries ORDER BY number')]
    gates['H2'] = _gate(not blocked and len(recoveries) <= GATES['H2']['recoveries'], blocked=len(blocked),
                        recoveries=recoveries)

    format_failures = sum(failures.get(kind, 0) for kind in FORMAT_FAILURES)
    inspect = [row['workdir'] for row in calls if row['error_kind'] == 'invalid_output']
    gates['H3'] = _gate(False if format_failures > GATES['H3']['format_failures'] else
                        True if not format_failures else None,
                        format_failures=format_failures, by_kind={kind: failures.get(kind, 0)
                                                                  for kind in FORMAT_FAILURES},
                        truncated='not_applicable' if not format_failures else 'manual',
                        inspect_raw_replies=inspect,
                        note='truncation is judged from the raw replies of the listed dispatches')

    tools = sum(kinds.get(kind, 0) for kind in TOOL_FAILURES)
    share = _share(tools, len(attempts))
    gates['H4'] = _gate(None if share is None else share <= GATES['H4']['tool_failure_share'],
                        tool_failures=tools, attempts=len(attempts), tool_failure_share=share)

    document, replay = _replay(run)
    export_check = _export_check(run, export, document) if export is not None else None
    gates['H5'] = _gate(None if export_check is None else
                        not replay['mismatched_waves'] and all(value for key, value in export_check.items()
                                                               if key != 'path'),
                        **replay, export=export_check,
                        note=None if export_check else 'run l1-driver export into a new directory and pass --export')

    records = _unit_records(unit_records)
    peaks = [row['memory_peak_bytes'] for row in records]
    gates['H6'] = _gate(None if not records else
                        False if any(row['result'] == 'oom-kill' for row in records)
                        or any(peak is not None and peak > GATES['H6']['memory_peak_bytes'] for peak in peaks) else
                        None if None in peaks else True,
                        memory_peak_bytes=max((peak for peak in peaks if peak is not None), default=None),
                        unit_records=records)

    episodes = sum(len(window['episodes']) for window in settled)
    tokens = sum(_usage_total(row['usage']) for row in attempts)
    per_episode = tokens / episodes if episodes else None
    extrapolated = round(per_episode * CORPUS_EPISODES) if per_episode is not None else None
    gates['H7'] = _gate(None if extrapolated is None else extrapolated <= GATES['H7']['extrapolated_tokens'],
                        tokens=tokens, settled_episodes=episodes,
                        tokens_per_episode=round(per_episode, 1) if per_episode is not None else None,
                        extrapolated_tokens=extrapolated, corpus_episodes=CORPUS_EPISODES)

    labels = [row['node']['label'] for row in run.new_nodes.values()]
    japanese = sum(map(_japanese, labels))
    gates['Q1'] = _gate(None if not labels else japanese / len(labels) >= GATES['Q1']['japanese_share'],
                        new_nodes=len(labels), japanese=japanese, japanese_share=_share(japanese, len(labels)),
                        other_labels=[label for label in labels if not _japanese(label)][:50])

    links = {node_id: 0 for node_id in run.new_nodes}
    reused = hardlinks = 0
    created = set(run.seed_ids)
    for commit in run.commits:
        operations = commit['plan']['operations']
        fresh = {node['id'] for operation in operations for node in operation['nodes']}
        for operation in operations:
            for link in operation['hardlinks']:
                hardlinks += 1
                reused += link['abstract_id'] in created and link['abstract_id'] not in fresh
                if link['abstract_id'] in links:
                    links[link['abstract_id']] += 1
        created |= fresh
    segments = {}
    for node_id, count in links.items():
        segment = 'warmup' if run.new_nodes[node_id]['wave'] < settings['warmup'] else 'parallel'
        if count:
            segments.setdefault(segment, []).append(count)
    mean = lambda counts: round(sum(counts) / len(counts), 3) if counts else None
    linked = [count for count in links.values() if count]
    dead_ends = sum(1 for commit in run.commits for row in commit['result']['warnings']
                    if row['code'] == 'abstract_dead_end')
    gates['Q2'] = _gate(None if not linked else mean(linked) >= GATES['Q2']['hardlinks_per_linked_node']
                        and dead_ends == 0,
                        hardlinks_per_linked_node=mean(linked), linked_nodes=len(linked),
                        unlinked_nodes=len(links) - len(linked), dead_ends=dead_ends,
                        by_segment={key: {'linked_nodes': len(value), 'hardlinks_per_linked_node': mean(value)}
                                    for key, value in sorted(segments.items())})

    gap = sum(len(commit['result']['coverage']['coverage_gap']) for commit in run.commits)
    claimed = sum(len(set(commit['result']['coverage']['covered']) | set(commit['result']['coverage']['coverage_gap']))
                  for commit in run.commits)
    uncovered = sum(len(commit['result']['coverage']['uncovered']) for commit in run.commits)
    gates['Q3'] = _gate(None if not claimed else gap / claimed <= GATES['Q3']['coverage_gap_share'],
                        coverage_gap=gap, claimed_episodes=claimed, coverage_gap_share=_share(gap, claimed),
                        uncovered=uncovered, committed_episodes=sum(len(window['episodes']) for window in committed))

    scored = audit_score(audit) if audit is not None else None
    gates['Q4'] = scored['Q4'] if scored else _gate(None, note='run audit-sample, fill nodes.csv, pass --audit')
    gates['Q5'] = scored['Q5'] if scored else _gate(None, note='run audit-sample, fill verdicts.csv, pass --audit')

    items = [row for commit in run.commits for row in commit['result']['items']]
    findings = {}
    for commit in run.commits:
        for row in commit['result']['findings']:
            findings[row['code']] = findings.get(row['code'], 0) + 1
    status = {key: sum(1 for row in items if row['status'] == key)
              for key in ('approved', 'rejected', 'excluded_by_dependency')}
    approved = [row for row in items if row['status'] == 'approved']
    committed_episodes = sum(len(window['episodes']) for window in committed)
    throttles = _throttles(run, attempts)
    dispatch = [json.loads(summary).get('dispatch') for (summary,) in run.state._read(
        'SELECT summary FROM invocations WHERE summary IS NOT NULL ORDER BY number')]
    dispatch = [row for row in dispatch if isinstance(row, dict)]
    measured = {
        'calls': {stage: {'calls': sum(1 for row in calls if row['stage'] == stage),
                          'successful': sum(1 for row in calls if row['stage'] == stage and row['success']),
                          'visible_tokens': visible[stage],
                          **{key: _spread([row['usage'].get(key) for row in calls
                                           if row['stage'] == stage and row['success']])
                             for key in ('input_tokens', 'output_tokens', 'thinking_tokens')},
                          'elapsed_seconds': _spread([row['elapsed_seconds'] for row in calls
                                                      if row['stage'] == stage and row['success']])}
                  for stage in STAGES},
        'attempts': {'total': len(attempts), 'error_kinds': dict(sorted(kinds.items())),
                     'rate_limited': throttles['count'],
                     'exit_forced': sum(1 for row in attempts if row['exit_forced'])},
        'throttles': throttles,
        'dispatch': {'peak_active': max((row.get('peak_active', 0) for row in dispatch), default=None),
                     'throttles': sum(row.get('throttles', 0) for row in dispatch),
                     'invocations': len(dispatch)},
        'items': {'total': len(items), **status, 'per_committed_episode': _share(len(items), committed_episodes),
                  'approval_rate': _share(status['approved'], len(items)),
                  'episode_specific_rejections': sum(1 for row in items if row['status'] == 'rejected'
                                                     and row['generality'] == 'episode_specific'),
                  'episode_specific_rejection_rate': _share(
                      sum(1 for row in items if row['status'] == 'rejected'
                          and row['generality'] == 'episode_specific'), len(items))},
        'tier0_findings': {code: {'count': count, 'per_item': _share(count, len(items))}
                           for code, count in sorted(findings.items())},
        'reuse': {'hardlinks': hardlinks, 'to_existing_nodes': reused, 'rate': _share(reused, hardlinks),
                  'approved_existing_node_items': sum(1 for row in approved if not row['new']),
                  'approved_existing_node_share': _share(sum(1 for row in approved if not row['new']),
                                                         len(approved))},
        'duplicates': _duplicates(run, embedder),
    }
    hard = [gates[key]['passed'] for key in ('H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'H7')]
    quality = [gates[key]['passed'] for key in ('Q1', 'Q2', 'Q3', 'Q4', 'Q5')]
    verdict = lambda values: False if False in values else None if None in values else True
    return {'contract': REPORT_CONTRACT, 'state': str(run.root), 'generated_at': time.time(),
            'chain_sha256': run.head, 'commits': len(run.plans), 'models': run.binding['models'],
            'settings': settings, 'windows': {'planned': len(windows), **statuses, 'failures': failures},
            'hard_gates_passed': verdict(hard), 'quality_gates_passed': verdict(quality),
            'undecided': [key for key, value in gates.items() if value['passed'] is None],
            'gates': gates, 'thresholds': GATES, 'measured': measured,
            'full_run_limits': _limits_advice(throttles)}


# Audit -----------------------------------------------------------------------------------------------------

def _allocate(groups, total):
    """Per-kind sample sizes: proportional by largest remainder, at least one per non-empty kind."""
    sizes = {kind: len(members) for kind, members in groups.items() if members}
    total = min(total, sum(sizes.values()))
    if total < len(sizes):
        return {kind: 1 for kind in sorted(sizes, key=lambda kind: (-sizes[kind], kind))[:total]}
    allocation = {kind: 1 for kind in sizes}
    rest, capacity = total - len(sizes), {kind: size - 1 for kind, size in sizes.items()}
    weight = sum(capacity.values())
    if rest and weight:
        exact = {kind: rest * capacity[kind] / weight for kind in sizes}
        for kind in sizes:
            allocation[kind] += min(capacity[kind], int(exact[kind]))
        order = sorted(sizes, key=lambda kind: (-(exact[kind] - int(exact[kind])), kind))
        while sum(allocation.values()) < total:
            for kind in order:
                if allocation[kind] < sizes[kind] and sum(allocation.values()) < total:
                    allocation[kind] += 1
    return allocation


def _bigrams(text):
    return {text[index:index + 2] for index in range(len(text) - 1)} or {text}


def _release_texts(release, episodes, concepts):
    from .l1_windows import _readonly

    with _readonly(Path(release) / 'memory.sqlite') as db:
        def lookup(sql, keys):
            keys, found = sorted(keys), {}
            for start in range(0, len(keys), 500):
                part = keys[start:start + 500]
                found.update(db.execute(sql.format(','.join('?' * len(part))), part).fetchall())
            return found
        return (lookup('SELECT id, summary FROM episodes WHERE id IN ({})', episodes),
                lookup('SELECT id, name FROM concepts WHERE id IN ({})', concepts))


def audit_sample(state_dir, output, *, seed, nodes=50, approved=20, rejected=20, sources=None):
    """Draw the Q4/Q5 audit with a fixed seed into a new directory; nothing in the state changes."""
    output = Path(output).absolute()
    run = _Run(state_dir, sources)
    if output.exists() or output.is_relative_to(run.root):
        raise ValueError('The audit output must be a new directory outside the driver state')
    if type(seed) is not int or any(type(value) is not int or value < 0 for value in (nodes, approved, rejected)):
        raise ValueError('The audit needs an integer seed and nonnegative sample sizes')
    document = run.document()
    labels = {row['id']: row for row in document['index_nodes']}
    links, edges = {}, {}
    for row in document['hardlinks']:
        links.setdefault(row['abstract_id'], []).append(row)
    for row in document['exploration_edges']:
        edges.setdefault(row['source_id'], []).append(('out', row))
        edges.setdefault(row['target_id'], []).append(('in', row))
    generator = random.Random(seed)
    groups = {}
    for node_id in sorted(run.new_nodes):
        groups.setdefault(run.new_nodes[node_id]['node']['kind'], []).append(node_id)
    chosen = []
    for kind, size in sorted(_allocate(groups, nodes).items()):
        chosen += generator.sample(groups[kind], size)
    chosen.sort(key=lambda node_id: (run.new_nodes[node_id]['node']['kind'], run.windows[
        run.new_nodes[node_id]['window']]['ordinal'], node_id))
    items = {}
    for commit in run.commits:
        for row in commit['result']['items']:
            items[(commit['window'], row['ref'])] = (row, commit)
    proposals = {(step['window'], row['ref']): row for step in run.steps
                 if step['stage'] == 'propose' and step['response'] for row in step['response']['items']}
    flagged = {(commit['window'], row['item']) for commit in run.commits for row in commit['result']['findings']}
    yes = sorted(key for key, (row, _) in items.items() if row['status'] == 'approved')
    no = sorted(key for key, (row, _) in items.items() if row['status'] == 'rejected')
    picked = generator.sample(yes, min(approved, len(yes)))
    first = sorted(key for key in no if key in flagged)
    picked += generator.sample(first, min(rejected, len(first)))
    rest = sorted(key for key in no if key not in flagged)
    picked += generator.sample(rest, min(rejected - min(rejected, len(first)), len(rest)))
    episode_ids, concept_ids = set(), set()
    for node_id in chosen:
        for row in links.get(node_id, ()):
            (episode_ids if row['target_kind'] == 'episode' else concept_ids).add(row['target_id'])
    for key in picked:
        for target in items[key][0]['evidence']:
            (episode_ids if target['target_kind'] == 'episode' else concept_ids).add(target['target_id'])
        episode_ids.update(run.refs[key[0]]['episodes'].values())
    summaries, names = _release_texts(run.sources.release, episode_ids, concept_ids)

    def target(row):
        text = summaries.get(row['target_id']) if row['target_kind'] == 'episode' else names.get(row['target_id'])
        return {'target_kind': row['target_kind'], 'target_id': row['target_id'], 'text': text}

    sample_nodes = []
    for number, node_id in enumerate(chosen, 1):
        entry = run.new_nodes[node_id]
        node = entry['node']
        others = [row for row in document['index_nodes'] if row['id'] != node_id and row['kind'] == node['kind']]
        grams = _bigrams(node['label'])
        neighbours = sorted(others, key=lambda row: (-len(grams & _bigrams(row['label']))
                                                     / len(grams | _bigrams(row['label'])), row['id']))[:5]
        candidates = run.windows[entry['window']]['candidates'] or {}
        offered = [row['node_id'] for row in candidates.get('exact', ())] + [
            row['node_id'] for picks in candidates.get('candidates', {}).values() for row in picks]
        sample_nodes.append({
            'id': f'N{number:03d}', 'node_id': node_id, 'kind': node['kind'], 'label': node['label'],
            'description': node.get('description', ''), 'window': entry['window'], 'wave': entry['wave'],
            'hardlinks': [target(row) for row in links.get(node_id, ())],
            'edges': [{'direction': direction, 'relation': row['relation'],
                       'other': labels[row['target_id' if direction == 'out' else 'source_id']]['label']}
                      for direction, row in edges.get(node_id, ())],
            'offered_candidates': [{'node_id': key, 'label': labels[key]['label'], 'kind': labels[key]['kind']}
                                   for key in dict.fromkeys(offered) if key in labels],
            'lexical_neighbours': [{'node_id': row['id'], 'label': row['label']} for row in neighbours]})
    sample_verdicts = []
    for number, key in enumerate(picked, 1):
        row, commit = items[key]
        proposal = proposals.get(key, {})
        sample_verdicts.append({
            'id': f'V{number:03d}', 'window': key[0], 'item': key[1], 'node_id': row['node_id'], 'new': row['new'],
            'kind': proposal.get('kind', labels.get(row['node_id'], {}).get('kind')),
            'label': proposal.get('label', labels.get(row['node_id'], {}).get('label')),
            'description': proposal.get('description'), 'model_verdict': row['status'],
            'generality': row['generality'], 'reason': row['reason'],
            'findings': [finding for finding in commit['result']['findings'] if finding['item'] == key[1]],
            'evidence': [target(value) for value in row['evidence']],
            'window_episodes': [{'ref': ref, 'summary': summaries.get(episode)}
                                for ref, episode in run.refs[key[0]]['episodes'].items()]})
    sample = {'contract': AUDIT_CONTRACT, 'state': str(run.root), 'chain_sha256': run.head, 'seed': seed,
              'sizes': {'nodes': nodes, 'approved': approved, 'rejected': rejected},
              'nodes': sample_nodes, 'verdicts': sample_verdicts}
    sample['sample_sha256'] = digest({key: value for key, value in sample.items()})
    output.mkdir(parents=True)
    _write(output / 'sample.json', json.dumps(sample, ensure_ascii=False, indent=1) + '\n')
    _write(output / 'nodes.csv', _csv(NODE_COLUMNS, [
        {'id': row['id'], 'node_id': row['node_id'], 'kind': row['kind'], 'label': row['label'],
         'hardlinks': len(row['hardlinks'])} for row in sample_nodes]))
    _write(output / 'verdicts.csv', _csv(VERDICT_COLUMNS, [
        {key: row[key] for key in ('id', 'window', 'item', 'kind', 'label', 'model_verdict')}
        for row in sample_verdicts]))
    _write(output / 'nodes.md', _nodes_sheet(sample_nodes))
    _write(output / 'verdicts.md', _verdicts_sheet(sample_verdicts))
    return {'output': str(output), 'nodes': len(sample_nodes), 'verdicts': len(sample_verdicts),
            'approved': sum(1 for row in sample_verdicts if row['model_verdict'] == 'approved'),
            'rejected_with_findings': sum(1 for row in sample_verdicts
                                          if row['model_verdict'] == 'rejected' and row['findings']),
            'sample_sha256': sample['sample_sha256']}


def _write(path, text):
    with path.open('x', encoding='utf-8', newline='') as stream:
        stream.write(text)


def _csv(columns, rows):
    import io

    stream = io.StringIO()
    writer = csv.DictWriter(stream, columns, lineterminator='\n')
    writer.writeheader()
    for row in rows:
        writer.writerow({column: row.get(column, '') for column in columns})
    return stream.getvalue()


def _nodes_sheet(rows):
    lines = ['# 新節點抽查（Q4）', '',
             '在 nodes.csv 填三欄：', '',
             '- `episode_paraphrase`：yes／no。節點只是把某個 Episode 換句話說，不能重用。',
             '- `wrong_hardlinks`：0 到硬鏈接數。連到的 Episode 或 Concept 不支持這個節點的條數。',
             '- `missed_reuse`：yes／no。明顯應該重用既有節點；在 `note` 寫出是哪一個。', '']
    for row in rows:
        lines += [f'## {row["id"]} {row["label"]}（{row["kind"]}）', '', f'- 定義：{row["description"]}',
                  f'- 節點：`{row["node_id"]}`，窗口 `{row["window"]}`，第 {row["wave"] + 1} 波', '', '硬鏈接：', '']
        lines += [f'{number}. {link["target_kind"]}：{link["text"] or link["target_id"]}'
                  for number, link in enumerate(row['hardlinks'], 1)] or ['（無）']
        lines += ['', '邊：', '']
        lines += [f'- {edge["direction"]} {edge["relation"]}：{edge["other"]}' for edge in row['edges']] or ['（無）']
        lines += ['', '提案時給的既有節點：', '']
        lines += [f'- {item["label"]}（{item["kind"]}）' for item in row['offered_candidates']] or ['（無）']
        lines += ['', '標籤最相近的同種類節點：', '']
        lines += [f'- {item["label"]}' for item in row['lexical_neighbours']] or ['（無）']
        lines.append('')
    return '\n'.join(lines)


def _verdicts_sheet(rows):
    lines = ['# 審核判定抽查（Q5）', '',
             '在 verdicts.csv 的 `agree` 填 yes／no：你是否同意審核模型的判定。理由寫在 `note`。', '']
    for row in rows:
        lines += [f'## {row["id"]} {row["label"]}（{row["kind"]}）：{row["model_verdict"]}', '',
                  f'- 定義：{row["description"]}', f'- 窗口 `{row["window"]}`，項目 `{row["item"]}`，'
                  f'{"新節點" if row["new"] else "既有節點"}，generality {row["generality"]}',
                  f'- 審核理由：{row["reason"]}']
        if row['findings']:
            lines.append('- Tier 0 警告：' + '、'.join(finding['code'] for finding in row['findings']))
        lines += ['', '審核引用的證據：', '']
        lines += [f'- {item["target_kind"]}：{item["text"] or item["target_id"]}' for item in row['evidence']] \
            or ['（無）']
        lines += ['', '窗口的 Episode：', '']
        lines += [f'- {item["ref"]}：{item["summary"]}' for item in row['window_episodes']]
        lines.append('')
    return '\n'.join(lines)


def _answer(value, field, row):
    text = (value or '').strip().lower()
    if not text:
        return None
    if text in YES:
        return True
    if text in NO:
        return False
    raise ValueError(f'{row}: {field} must be yes or no, not {value!r}')


def _sheet(path, columns, expected):
    with path.open(encoding='utf-8', newline='') as stream:
        rows = list(csv.DictReader(stream))
    if not rows or tuple(rows[0]) != columns or [row['id'] for row in rows] != expected:
        raise ValueError(f'{path.name} must keep its columns and rows exactly as written')
    return rows


def audit_score(sample_dir):
    """Q4 and Q5 from the filled sheets; blank answers leave the gate undecided."""
    directory = Path(sample_dir)
    sample = json.loads((directory / 'sample.json').read_bytes())
    recorded = sample.pop('sample_sha256', None)
    if sample.get('contract') != AUDIT_CONTRACT or digest(sample) != recorded:
        raise ValueError('sample.json is not an unchanged audit sample')
    hardlinks = {row['id']: len(row['hardlinks']) for row in sample['nodes']}
    nodes = _sheet(directory / 'nodes.csv', NODE_COLUMNS, list(hardlinks))
    verdicts = _sheet(directory / 'verdicts.csv', VERDICT_COLUMNS, [row['id'] for row in sample['verdicts']])
    blank, paraphrase, missed, wrong = [], 0, 0, 0
    for row in nodes:
        answers = [_answer(row['episode_paraphrase'], 'episode_paraphrase', row['id']),
                   _answer(row['missed_reuse'], 'missed_reuse', row['id'])]
        count = row['wrong_hardlinks'].strip()
        if count and (not count.isdigit() or int(count) > hardlinks[row['id']]):
            raise ValueError(f'{row["id"]}: wrong_hardlinks must be 0..{hardlinks[row["id"]]}')
        if None in answers or not count:
            blank.append(row['id'])
            continue
        paraphrase += answers[0]
        missed += answers[1]
        wrong += int(count)
    agree = {'approved': [0, 0], 'rejected': [0, 0]}
    for row, entry in zip(verdicts, sample['verdicts']):
        answer = _answer(row['agree'], 'agree', row['id'])
        if answer is None:
            blank.append(row['id'])
            continue
        agree[entry['model_verdict']][0] += answer
        agree[entry['model_verdict']][1] += 1
    done = not blank
    linked = sum(hardlinks.values())
    rates = {'paraphrase_share': _share(paraphrase, len(nodes)), 'wrong_hardlink_share': _share(wrong, linked),
             'missed_reuse_share': _share(missed, len(nodes))}
    # A sample without hardlinks has no wrong ones.
    q4 = _gate(None if not done or not nodes else all(rates[key] <= GATES['Q4'][key] for key in rates
                                                      if rates[key] is not None),
               nodes=len(nodes), hardlinks=linked, **rates)
    agreed = sum(value[0] for value in agree.values())
    judged = sum(value[1] for value in agree.values())
    q5 = _gate(None if not done or not judged else agreed / judged >= GATES['Q5']['agreement'],
               verdicts=len(verdicts), agreement=_share(agreed, judged),
               by_model_verdict={key: _share(*value) for key, value in agree.items()})
    return {'sample_sha256': recorded, 'complete': done, 'blank': blank, 'Q4': q4, 'Q5': q5}


# Preflight -------------------------------------------------------------------------------------------------

def _ancestors():
    pids, pid = {os.getpid()}, os.getpid()
    while pid > 1:
        try:
            pid = int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        pids.add(pid)
    return pids


def _competitors():
    """Other agy, sennmem or tei_memory processes; the read-only log viewer is ignored."""
    found, mine = [], _ancestors()
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) in mine:
            continue
        try:
            argv = (entry / 'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        argv = [part.decode('utf-8', 'replace') for part in argv if part]
        if not argv:
            continue
        modules = [argv[index + 1] for index, part in enumerate(argv[:-1]) if part == '-m']
        program = Path(argv[0]).name
        if program == 'agy' or any(part.endswith('/agy') for part in argv[1:2]):
            found.append({'pid': int(entry.name), 'program': 'agy'})
        elif any(re.fullmatch(r'(sennmem|tei_memory)(\..+)?', module) and module != 'tei_memory.log'
                 for module in modules):
            found.append({'pid': int(entry.name), 'program': program, 'module': modules[0]})
    return found


def _units():
    import subprocess

    try:
        listed = subprocess.run(['systemctl', '--user', 'list-units', '--state=active', '--no-legend', '--plain',
                                 'sennmem*'], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError):
        return None
    return [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]


def _check(checks, name, run):
    try:
        result = run()
    except Exception as error:  # Every failed check is reported; none stops the others.
        checks[name] = {'passed': False, 'error': f'{type(error).__name__}: {error}'}
    else:
        checks[name] = result


def preflight(state_dir, paths, model_config, *, settings, embedding_state_dir, stop_file=None,
              min_free_bytes=20 * 2**30):
    """Checks before ``l1-driver run``; creates nothing and calls no model."""
    from . import l1_driver
    from .embedding import LlamaServer, _endpoint, _port_open, embedding_settings, file_sha256
    from .l1_reuse_index import _embedding_identity

    state = Path(state_dir).absolute()
    checks, inputs = {}, {}

    def load():
        inputs['value'] = l1_driver.load_inputs(*paths)
        value = inputs['value']
        return {'passed': True, 'windows': len(value.windows), 'release_manifest_sha256':
                value.release_manifest_sha256, 'windows_sha256': value.windows_sha256}
    _check(checks, 'inputs', load)

    def models():
        identities = {}
        for key, stage in STAGES.items():
            model = l1_driver.StageModel(model_config, stage)
            provider = next(row for row in model_config['provider'] if row['name'] == model.identity['provider'])
            executable = shutil.which(provider['executable'])
            identities[key] = {**model.identity, 'executable': executable}
        runnable = all(row['executable'] and os.access(row['executable'], os.X_OK) for row in identities.values())
        return {'passed': runnable, 'stages': identities}
    _check(checks, 'models', models)

    def embedding():
        config = embedding_settings(model_config)
        status = LlamaServer(config, embedding_state_dir).status()
        result = {'running': status['running'], 'healthy': status['healthy'], 'base_url': status['base_url']}
        if status['running']:
            model_sha256 = status.get('model_sha256')
            result['passed'] = status['healthy']
        else:
            missing = [key for key in ('server', 'model_path') if not Path(config[key]).is_file()]
            busy = _port_open(*_endpoint(config))
            result.update(missing=missing, port_in_use=busy)
            result['passed'] = not missing and not busy
            model_sha256 = file_sha256(config['model_path']) if not missing else None
        if 'value' in inputs and model_sha256 is not None:
            identity = _embedding_identity(config, {'model_sha256': model_sha256})
            result['matches_index'] = identity == inputs['value'].seed_index.binding['embedding']
            result['passed'] = result['passed'] and result['matches_index']
        return result
    _check(checks, 'embedding', embedding)

    def disk():
        probe = state
        while not probe.exists():
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        return {'passed': free >= min_free_bytes, 'free_bytes': free, 'required_bytes': min_free_bytes}
    _check(checks, 'disk', disk)

    def processes():
        found = _competitors()
        return {'passed': not found, 'processes': found, 'active_units': _units()}
    _check(checks, 'processes', processes)

    def state_check():
        if any('review' in part for part in state.parts):
            return {'passed': False, 'error': 'the state path must not contain "review"'}
        if not state.exists() or (state.is_dir() and not any(state.iterdir())):
            return {'passed': True, 'state': 'new'}
        if not (state / 'driver.sqlite').is_file():
            return {'passed': False, 'error': 'the state directory is not empty and holds no driver state'}
        existing = DriverState(state)
        if existing.running():
            return {'passed': False, 'error': 'another driver process holds this state'}
        if 'value' in inputs:
            # An existing state only reads here: the binding is compared, nothing is created.
            models = {key: l1_driver.StageModel(model_config, stage) for key, stage in STAGES.items()}
            l1_driver.CommitDriver(state, inputs['value'], models, settings=settings)
        blocked = existing.blocked()
        summary = existing.summary()
        return {'passed': not blocked, 'state': 'resume', 'blocked': len(blocked), 'windows': summary['windows']}
    _check(checks, 'state', state_check)

    if stop_file is not None:
        checks['stop_file'] = {'passed': not Path(stop_file).exists(), 'path': str(Path(stop_file).absolute())}
    return {'passed': all(row['passed'] for row in checks.values()), 'checks': checks}
