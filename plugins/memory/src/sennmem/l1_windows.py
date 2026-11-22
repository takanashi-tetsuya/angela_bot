"""P2 window plan for batched L1 initialization; no model call.

Windows pack complete L2 Episodes in release order without crossing a block.
Each window's data is what a proposal sees from L2: Episode summaries, every
linked Concept once, and Associations as short Concept references. Raw source
prose stays on disk. Within a block the minimum number of windows is used and
then the largest window is made as small as possible, so a block of nine
Episodes becomes 4+5, not 8+1.

Refs are implicit in list order: ``eN`` is ``episodes[N-1]`` and ``cN`` is
``concepts[N-1]``. A single Episode that exceeds the budget is split by
complete Association closures (each part repeats the Episode); one that cannot
fit even with a single Association blocks the plan. Nothing is truncated.

The plan is checkpointed before any model call; ``load_window_plan`` replans
from the release and refuses a mismatch.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace

from .answer_growth import canonical, digest

PLAN_CONTRACT = 'sennmem-l1-window-plan-v1'
DATA_CONTRACT = 'sennmem-l1-window-data-v1'
ASSOCIATION_DEFAULT = {'relation': 'mentions', 'status': 'inferred', 'weight': 1.0, 'confidence': 1.0}
TABLES = {'episodes': ('id', 'summary', 'source', 'source_text', 'sentence_count'),
          'concepts': ('id', 'name', 'description', 'source'),
          'associations': ('id', 'concept_id', 'episode_id', 'weight', 'confidence', 'relation', 'source', 'status')}


def file_sha256(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1 << 22):
            value.update(block)
    return value.hexdigest()


def verified_release(release):
    """(path, binding) after checking both release files against the manifest."""
    release = Path(release).resolve(strict=True)
    manifest_bytes = (release / 'manifest.json').read_bytes()
    files = json.loads(manifest_bytes).get('files')
    if not isinstance(files, dict) or set(files) != {'catalog.sqlite', 'memory.sqlite'}:
        raise ValueError('Release manifest does not bind catalog.sqlite and memory.sqlite')
    for name, expected in files.items():
        if file_sha256(release / name) != expected:
            raise ValueError(f'Release {name} differs from its manifest hash')
    return release, {'release': str(release), 'manifest_sha256': hashlib.sha256(manifest_bytes).hexdigest(),
                     'files': dict(files)}


def _readonly(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True))


class ReleaseRecords:
    """Complete L2 records of a release with their record hashes, in release order."""

    def __init__(self, release):
        from .answer_runtime import _episode_order

        release = Path(release)
        with _readonly(release / 'memory.sqlite') as db:
            self.rows = {}
            for table, columns in TABLES.items():
                self.rows[table] = {row[0]: dict(zip(columns, row)) for row in
                                    db.execute(f'SELECT {",".join(columns)} FROM {table} ORDER BY rowid')}
        self.concept_order = {identifier: number for number, identifier in enumerate(self.rows['concepts'])}
        with _readonly(release / 'catalog.sqlite') as catalog:
            self.order = _episode_order(SimpleNamespace(_catalog=catalog))
            self.block = dict(catalog.execute(
                "SELECT global_id, block FROM row_ids WHERE table_name='episodes'"))
        if len(self.order) != len(set(self.order)) or set(self.order) != set(self.rows['episodes']):
            raise ValueError('Release Episode order does not cover every Episode exactly once')
        self.links = {identifier: [] for identifier in self.rows['episodes']}
        for row in self.rows['associations'].values():
            if row['concept_id'] not in self.rows['concepts'] or row['episode_id'] not in self.links:
                raise ValueError('Association endpoint is missing from the release')
            self.links[row['episode_id']].append(row['id'])
        for identifiers in self.links.values():
            identifiers.sort(key=lambda key: (self.concept_order[self.rows['associations'][key]['concept_id']], key))
        self.hashes = {table: {key: digest(row) for key, row in rows.items()} for table, rows in self.rows.items()}

    def blocks(self):
        """[(block, [Episode IDs])] in release order; a block's Episodes are contiguous."""
        result, seen = [], set()
        for identifier in self.order:
            block = self.block[identifier]
            if result and result[-1][0] == block:
                result[-1][1].append(identifier)
            elif block in seen:
                raise ValueError('Release Episode order revisits a block')
            else:
                seen.add(block)
                result.append((block, [identifier]))
        return result


def _association(row, concept_ref):
    extra = {key: row[key] for key, value in ASSOCIATION_DEFAULT.items() if row[key] != value}
    return {'ref': concept_ref, **extra} if extra else concept_ref


def window_data(records, episodes, associations):
    """The exact L2 view of one window and its concept order."""
    concepts, refs = [], {}
    rendered = []
    for number, identifier in enumerate(episodes, 1):
        links = []
        for key in associations[identifier]:
            row = records.rows['associations'][key]
            if row['concept_id'] not in refs:
                concepts.append(row['concept_id'])
                refs[row['concept_id']] = f'c{len(concepts)}'
            links.append(_association(row, refs[row['concept_id']]))
        rendered.append({'ref': f'e{number}', 'summary': records.rows['episodes'][identifier]['summary'],
                         'concepts': links})
    data = {'contract': DATA_CONTRACT, 'association_default': ASSOCIATION_DEFAULT, 'episodes': rendered,
            'concepts': [{'ref': refs[key], 'name': records.rows['concepts'][key]['name'],
                          'description': records.rows['concepts'][key]['description']} for key in concepts]}
    return data, concepts


class _Costs:
    """Additive per-entry estimates; only used to choose boundaries, never as the budget check."""

    def __init__(self, records, count):
        self.records, self.count = records, count
        self.framing = count(canonical(window_data(records, [], {})[0]))
        self.concept = {}
        self.episode = {}

    def concept_cost(self, identifier):
        if identifier not in self.concept:
            row = self.records.rows['concepts'][identifier]
            self.concept[identifier] = self.count(canonical(
                {'ref': 'c1', 'name': row['name'], 'description': row['description']})) + 1
        return self.concept[identifier]

    def episode_cost(self, identifier):
        if identifier not in self.episode:
            links = [_association(self.records.rows['associations'][key], 'c1')
                     for key in self.records.links[identifier]]
            self.episode[identifier] = self.count(canonical(
                {'ref': 'e1', 'summary': self.records.rows['episodes'][identifier]['summary'],
                 'concepts': links})) + 1
        return self.episode[identifier]

    def segment(self, episodes):
        concepts = {self.records.rows['associations'][key]['concept_id']
                    for identifier in episodes for key in self.records.links[identifier]}
        return (self.framing + sum(self.episode_cost(identifier) for identifier in episodes)
                + sum(self.concept_cost(identifier) for identifier in concepts))


def balanced_segments(episodes, cost, *, budget, max_episodes):
    """Contiguous partition with the fewest segments, then the smallest largest cost.

    Ties prefer earlier boundaries. Returns None when one Episode alone
    exceeds the budget.
    """
    best = [None] * (len(episodes) + 1)
    best[0] = (0, 0, ())
    for end in range(1, len(episodes) + 1):
        for start in range(max(0, end - max_episodes), end):
            if best[start] is None:
                continue
            value = cost(episodes[start:end])
            if value > budget:
                continue
            count, largest, bounds = best[start]
            option = (count + 1, max(largest, value), bounds + (end,))
            if best[end] is None or option < best[end]:
                best[end] = option
    if best[-1] is None:
        return None
    bounds = (0, *best[-1][2])
    return [episodes[left:right] for left, right in zip(bounds, bounds[1:])]


def _split_episode(records, identifier, fits):
    """Parts of one oversize Episode, each a complete Association closure plus the Episode."""
    from .bootstrap_windows import partition_source_pack

    keys = records.links[identifier]
    pack = {'episodes': [records.rows['episodes'][identifier]],
            'associations': [records.rows['associations'][key] for key in keys],
            'concepts': [records.rows['concepts'][key] for key in
                         dict.fromkeys(records.rows['associations'][key]['concept_id'] for key in keys)],
            'locators': {}}

    def accepts(part):
        selected = {row['id'] for row in part['associations']}
        return fits({identifier: [key for key in keys if key in selected]})
    parts = partition_source_pack(pack, accepts, repeat_episode_ids=[identifier])
    selected = [{row['id'] for row in part['associations']} for part in parts]
    return [[key for key in keys if key in chosen] for chosen in selected]


def plan_windows(records, count, *, budget=12000, max_episodes=8):
    """Deterministic windows (without IDs) for every Episode of the release."""
    if type(budget) is not int or budget <= 0 or type(max_episodes) is not int or max_episodes <= 0:
        raise ValueError('Window budget and Episode cap must be positive integers')
    costs = _Costs(records, count)

    def exact(episodes, associations):
        data, concepts = window_data(records, episodes, associations)
        text = canonical(data)
        return count(text), text, concepts

    windows = []
    for block, episodes in records.blocks():
        runs, current = [], []
        for identifier in episodes:
            if costs.segment([identifier]) > budget or exact([identifier], records.links)[0] > budget:
                if current:
                    runs.append(current)
                runs.append(identifier)
                current = []
            else:
                current.append(identifier)
        if current:
            runs.append(current)
        for run in runs:
            if isinstance(run, str):
                parts = _split_episode(records, run,
                                       lambda associations: exact([run], associations)[0] <= budget)
                for number, keys in enumerate(parts):
                    tokens, text, concepts = exact([run], {run: keys})
                    windows.append({'block': block, 'episodes': [run], 'concepts': concepts,
                                    'associations': keys, 'episode_part': {'index': number, 'total': len(parts)},
                                    'tokens': tokens, 'data_sha256': hashlib.sha256(text.encode()).hexdigest()})
                continue
            limit = budget
            for _ in range(16):
                # A lone Episode already passed the exact check, whatever its estimate.
                cost = lambda segment: min(costs.segment(segment), limit) if len(segment) == 1 else costs.segment(segment)
                segments = balanced_segments(run, cost, budget=limit, max_episodes=max_episodes)
                if segments is None:
                    raise ValueError('Window balancing could not place an Episode that fits on its own')
                rendered = [(segment, *exact(segment, records.links)) for segment in segments]
                overshoot = max(tokens - budget for _, tokens, _, _ in rendered)
                if overshoot <= 0:
                    break
                limit -= overshoot
            else:
                raise ValueError('Window estimates do not converge to the exact token budget')
            for segment, tokens, text, concepts in rendered:
                windows.append({'block': block, 'episodes': segment, 'concepts': concepts,
                                'associations': [key for identifier in segment for key in records.links[identifier]],
                                'episode_part': None, 'tokens': tokens,
                                'data_sha256': hashlib.sha256(text.encode()).hexdigest()})
    return windows


def _bind(records, windows, parameters):
    """Add ordinals, record hashes and content-derived IDs; check exact coverage."""
    seen = {table: set() for table in TABLES}
    for ordinal, window in enumerate(windows):
        bound = [[table[:-1], key, records.hashes[table][key]] for table in TABLES for key in window[table]]
        window['records_sha256'] = digest(bound)
        window['ordinal'] = ordinal
        window['id'] = 'l1win-' + digest({'contract': PLAN_CONTRACT, 'parameters': parameters, 'block': window['block'],
                                          'episode_part': window['episode_part'],
                                          'records_sha256': window['records_sha256']})[:32]
        for table in TABLES:
            seen[table].update(window[table])
    for table in TABLES:
        if seen[table] != set(records.rows[table]):
            raise ValueError(f'Window plan does not cover every {table[:-1]}')
    if len({window['id'] for window in windows}) != len(windows):
        raise ValueError('Window IDs are not unique')
    return windows


def _percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return {}
    pick = lambda share: ordered[min(len(ordered) - 1, int(share * len(ordered)))]
    return {'mean': round(sum(ordered) / len(ordered), 2), 'p50': pick(.5), 'p90': pick(.9), 'p99': pick(.99),
            'max': ordered[-1], 'min': ordered[0]}


def build_window_plan(release, *, tokenizer='tiktoken:o200k_base', budget=12000, max_episodes=8):
    """(plan, windows) for a verified release; pure apart from reading it."""
    from collections import Counter
    from .token_budget import load_tokenizer

    release, binding = verified_release(release)
    counter = load_tokenizer('l1-window-plan', tokenizer)
    records = ReleaseRecords(release)
    parameters = {'budget_tokens': budget, 'max_episodes': max_episodes, 'tokenizer': tokenizer,
                  'count_format': 'canonical compact JSON of the window data', 'data_contract': DATA_CONTRACT}
    windows = _bind(records, plan_windows(records, counter.count, budget=budget, max_episodes=max_episodes),
                    parameters)
    whole = [window for window in windows if window['episode_part'] is None]
    sizes = Counter(len(window['episodes']) for window in whole)
    blocks = records.blocks()
    summary = {'windows': len(windows), 'blocks': len(blocks), 'episodes': len(records.rows['episodes']),
               'concepts': len(records.rows['concepts']), 'associations': len(records.rows['associations']),
               'episodes_per_window': {'mean': round(sum(len(window['episodes']) for window in whole)
                                                     / max(1, len(whole)), 3),
                                       'histogram': {str(key): sizes[key] for key in sorted(sizes)}},
               'tokens': _percentiles([window['tokens'] for window in windows]),
               'split_episodes': len({window['episodes'][0] for window in windows if window['episode_part']}),
               'split_windows': sum(window['episode_part'] is not None for window in windows),
               'single_episode_blocks': sum(len(episodes) == 1 for _, episodes in blocks),
               'episodes_without_associations': sum(not links for links in records.links.values()),
               'total_tokens': sum(window['tokens'] for window in windows)}
    plan = {'contract': PLAN_CONTRACT, 'inputs': binding, 'parameters': parameters, 'summary': summary,
            'windows_sha256': digest([[window['id'], window['data_sha256']] for window in windows])}
    return plan, windows


def write_artifact(output, contract, files, *, forbidden=()):
    """Write named byte payloads into a new read-only directory with a hash manifest."""
    from .publication import _rename_new

    output = Path(output).absolute()
    if output.exists() or any(output.is_relative_to(Path(path).resolve()) for path in forbidden):
        raise ValueError('Output must be a new directory outside its inputs')
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.' + output.name + '.stage-', dir=output.parent))
    try:
        hashes = {}
        for name, data in files.items():
            with (stage / name).open('xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            hashes[name] = hashlib.sha256(data).hexdigest()
        (stage / 'manifest.json').write_text(json.dumps({'contract': contract, 'files': hashes}, indent=1) + '\n')
        for path in stage.iterdir():
            path.chmod(0o444)
        _rename_new(stage, output)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return output


def read_artifact(directory, contract):
    """Directory path after checking its manifest contract and every file hash."""
    directory = Path(directory).resolve(strict=True)
    manifest = json.loads((directory / 'manifest.json').read_bytes())
    if manifest.get('contract') != contract:
        raise ValueError(f'{directory} is not a {contract} artifact')
    names = {path.name for path in directory.iterdir()} - {'manifest.json'}
    if names != set(manifest['files']):
        raise ValueError(f'{directory} files differ from its manifest')
    for name, expected in manifest['files'].items():
        if file_sha256(directory / name) != expected:
            raise ValueError(f'{directory / name} differs from its manifest')
    return directory


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=1, allow_nan=False) + '\n').encode()


def write_window_plan(release, output, **options):
    plan, windows = build_window_plan(release, **options)
    lines = ''.join(canonical(window) + '\n' for window in windows).encode()
    write_artifact(output, PLAN_CONTRACT, {'plan.json': _json(plan), 'windows.jsonl': lines},
                   forbidden=(release,))
    return plan


def load_window_plan(directory, release=None):
    """(plan, windows) from a hash-checked artifact; with a release, replan and require equality."""
    directory = read_artifact(directory, PLAN_CONTRACT)
    plan = json.loads((directory / 'plan.json').read_bytes())
    windows = [json.loads(line) for line in (directory / 'windows.jsonl').read_text().splitlines()]
    if digest([[window['id'], window['data_sha256']] for window in windows]) != plan['windows_sha256']:
        raise ValueError('Window list differs from the plan hash')
    if release is not None:
        parameters = plan['parameters']
        again, _ = build_window_plan(release, tokenizer=parameters['tokenizer'],
                                     budget=parameters['budget_tokens'], max_episodes=parameters['max_episodes'])
        if again['inputs'] != plan['inputs'] or again['windows_sha256'] != plan['windows_sha256']:
            raise ValueError('Release no longer yields this window plan; do not resume from it')
    return plan, windows
