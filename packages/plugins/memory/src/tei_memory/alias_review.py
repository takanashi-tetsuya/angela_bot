"""Independently adjudicate ordered-character alias candidates."""
from copy import deepcopy
import json

from .model_config import run_stage
from .log import event
from .prompt_config import load_prompts
from .proposal_ops import alias_evidence, alias_match, alias_review_key

PROMPT = load_prompts()['alias_review']



def candidates(payload, document):
    result = []
    for concept in payload['concepts']:
        for alias in concept['aliases']:
            if alias_evidence(concept, alias, document):
                continue
            matches = alias_match(concept, alias, document)
            if matches:
                result.append({**alias_review_key(concept, alias), 'matches': [
                    {'record': match['reference']['record_index'],
                     'language': match['reference']['language'], 'field': match['field'],
                     'start': match['start'], 'end': match['end'],
                     'text': match['reference'][match['field']][match['start']:match['end']],
                     'source_field_text': match['reference'][match['field']]}
                    for match in matches]})
    return result


def review_schema(pending):
    return {'type': 'object', 'additionalProperties': False,
            'properties': {'alias_reviews': {
                'type': 'array', 'minItems': len(pending), 'maxItems': len(pending),
                'items': {'type': 'object', 'additionalProperties': False,
                          'properties': {'candidate': {'type': 'integer', 'enum': list(range(len(pending)))},
                                         'is_term': {'type': 'boolean'}},
                          'required': ['candidate', 'is_term']}}},
            'required': ['alias_reviews']}


def adjudicate(payload, document, directory, *, request_max_chars, **options):
    pending = candidates(payload, document)
    if not pending:
        return False
    directory.mkdir()
    schema = {'type': 'object', 'additionalProperties': False,
              'properties': {'is_term': {'type': 'boolean'}}, 'required': ['is_term']}
    decisions = []
    event('stage.start', phase='alias_review', candidates=len(pending))
    for index, candidate in enumerate(pending):
        workdir = directory / f'candidate-{index:06d}'
        workdir.mkdir()
        request = {'candidates': [candidate]}
        (workdir / 'request.json').write_text(json.dumps(request, ensure_ascii=False, indent=2))
        (workdir / 'instructions.txt').write_text(PROMPT)
        if len(json.dumps({'instructions': PROMPT, 'data': request}, ensure_ascii=False)) + 512 > request_max_chars:
            raise ValueError('Alias review exceeds request_max_chars; evidence was not truncated')
        response = run_stage(stage='alias_review', workdir=workdir / 'model', system_prompt=PROMPT,
                             data=request, schema=schema, **options)
        output = response['output']
        (workdir / 'response.json').write_text(json.dumps(output, ensure_ascii=False, indent=2))
        if not isinstance(output, dict) or set(output) != {'is_term'} or type(output['is_term']) is not bool:
            raise ValueError('Alias review must return exactly one is_term boolean')
        decisions.append({'candidate': index, 'is_term': output['is_term']})
    apply_decisions({'alias_reviews': decisions}, pending, document)
    event('stage.validated', phase='alias_review', candidates=len(pending))
    return True


def apply_decisions(response, pending, document):
    payload = deepcopy(response)
    decisions = payload.pop('alias_reviews')
    if sorted(row['candidate'] for row in decisions) != list(range(len(pending))):
        raise ValueError('Alias review must decide each candidate exactly once')
    approvals = []
    for decision in decisions:
        if decision['is_term']:
            candidate = pending[decision['candidate']]
            approvals.append({key: candidate[key] for key in ('concept_id', 'alias', 'evidence')})
    document['_reviewed_aliases'] = approvals
    return payload
