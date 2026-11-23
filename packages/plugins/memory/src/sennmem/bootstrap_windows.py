"""Deterministic complete-record windows and no-call transport preflight.

Like L2 record windows, a single record plus its required endpoints is
indivisible. Windows never shorten semantic text or manufacture new L2 IDs.
"""
from copy import deepcopy

from .answer_growth import canonical, digest
from .token_budget import TokenBudgetError


class IndivisibleSourceError(TokenBudgetError):
    """A complete source closure cannot fit; block instead of skipping it."""


def check_model_request(model, payload):
    """Check the same explicit task, wire aliases, schema and prompt as dispatch.

    Test adapters may supply check_request. Legacy unbounded injected adapters
    retain their existing behavior. Never invoke request or create artifacts.
    """
    seen = set()
    while id(model) not in seen:
        seen.add(id(model))
        checker = getattr(model, 'check_request', None)
        if callable(checker):
            result = checker(payload)
            if result is False:
                raise TokenBudgetError('Complete task does not fit the adapter input budget')
            return result or {'bounded': True}
        if hasattr(model, '_config') and hasattr(model, 'purpose'):
            break
        child = getattr(model, 'backend', getattr(model, 'model', None))
        if child is None:
            return {'bounded': False}
        model = child
    data = deepcopy(payload)
    prompt, schema = data.pop('_system_prompt'), data.pop('_output_schema')
    limit = getattr(model, 'request_max_chars', 200000)
    if len(canonical({'instructions': prompt, 'data': data})) > limit:
        raise TokenBudgetError('Complete model task exceeds the transport size guard; nothing was truncated')
    budget = getattr(model, 'token_budget', None)
    if budget is None:
        return {'bounded': False}
    from .wire_references import encode_request
    data, schema, _ = encode_request(data, schema)
    prompt += (' Use supplied @r and @h references exactly as opaque local IDs or hashes. '
               'Never invent reserved reference aliases; use ordinary new IDs for proposed records.')
    from packages.plugins.memory.src.tei_memory.model_config import CLI_PROVIDERS

    settings = model._config['purposes'][model.purpose]
    provider = next(row for row in model._config['provider'] if row['name'] == settings['provider'])
    if provider['type'] in CLI_PROVIDERS:
        prompt += (f'\nKeep the complete final JSON within {budget.output_tokens} tokens. '
                   'Use concise text; preserve every required field and complete evidence.')
    if len(canonical({'instructions': prompt, 'data': data})) > limit:
        raise TokenBudgetError('Complete model task exceeds the transport size guard; nothing was truncated')
    return budget.check_request(prompt, data, schema, model=settings['model'],
        reasoning_effort=settings['reasoning'], tokenizer=model.tokenizer, provider_type=provider['type'])


def _subset(pack, selected):
    part = {table: [deepcopy(row) for row in pack[table] if row['id'] in selected[table]]
            for table in ('concepts', 'episodes', 'associations')}
    refs = {kind + ':' + row['id'] for kind, table in (
        ('concept', 'concepts'), ('episode', 'episodes'), ('association', 'associations')) for row in part[table]}
    part['locators'] = {key: deepcopy(value) for key, value in pack['locators'].items()
                        if key in refs or not key.startswith(('concept:', 'episode:', 'association:'))}
    return part


def partition_source_pack(pack, fits, *, repeat_episode_ids=()):
    """Greedy deterministic Association endpoint closures, covering every row.

    A successful fits callback may return an audit, True or None. Returning
    False or raising TokenBudgetError requests a smaller complete window.
    """
    def accepts(part):
        try:
            return fits(part) is not False
        except TokenBudgetError:
            return False
    if accepts(pack):
        return [deepcopy(pack)]
    lookup = {table: {row['id']: row for row in pack[table]}
              for table in ('concepts', 'episodes', 'associations')}
    repeated = set(repeat_episode_ids)
    if not repeated <= set(lookup['episodes']):
        raise ValueError('Repeated Episode must belong to the complete source pack')
    units, covered_c, covered_e = [], set(), set()
    for row in pack['associations']:
        if row['concept_id'] not in lookup['concepts'] or row['episode_id'] not in lookup['episodes']:
            raise ValueError('Association window requires both complete source endpoints')
        units.append({'concepts': {row['concept_id']}, 'episodes': repeated | {row['episode_id']},
                      'associations': {row['id']}})
        covered_c.add(row['concept_id'])
        covered_e.add(row['episode_id'])
    for row in pack['concepts']:
        if row['id'] not in covered_c:
            units.append({'concepts': {row['id']}, 'episodes': set(repeated), 'associations': set()})
    for row in pack['episodes']:
        if row['id'] not in covered_e | repeated:
            units.append({'concepts': set(), 'episodes': repeated | {row['id']}, 'associations': set()})
    if not units:
        units = [{'concepts': set(), 'episodes': set(repeated), 'associations': set()}]
    windows, current = [], None
    for unit in units:
        proposed = unit if current is None else {key: current[key] | unit[key] for key in unit}
        if accepts(_subset(pack, proposed)):
            current = proposed
            continue
        if current is not None:
            windows.append(_subset(pack, current))
        if not accepts(_subset(pack, unit)):
            raise IndivisibleSourceError('One complete source record and its required endpoints exceed the window budget; no record was skipped or truncated')
        current = unit
    if current is not None:
        windows.append(_subset(pack, current))
    for table in lookup:
        if {row['id'] for part in windows for row in part[table]} != set(lookup[table]):
            raise ValueError('Window plan does not cover every captured source record')
    return windows


def window_metadata(parent_pack, part, ordinal, total):
    return {'id': digest({'parent': digest(parent_pack), 'source_pack': digest(part), 'ordinal': ordinal}),
        'ordinal': ordinal, 'total': total, 'parent_source_pack_sha256': digest(parent_pack),
        'source_pack_sha256': digest(part), 'cross_window_context_complete': total == 1}
