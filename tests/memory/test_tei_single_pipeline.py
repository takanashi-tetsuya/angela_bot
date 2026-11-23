"""Only the paid model boundary is replaced by a local executable.

Real TEI parsing, Codex transport/schema checks, task validation, materialization
and SQLite persistence run offline; these tests make no model-quality claims.
"""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.tei_memory.source import read_tei
from packages.plugins.memory.src.tei_memory.single_pipeline import canonicalize_candidate_aliases, full_schema, run_single, validate_payload


@pytest.fixture
def document(tmp_path):
    path = tmp_path / 'source.xml'
    path.write_text('''<TEI xmlns="http://www.tei-c.org/ns/1.0" xml:id="single"><text><body>
    <div type="record" n="2" xml:id="r2"><div type="language" xml:lang="ja"><p xml:id="r2-ja">結衣という人物が門へ行きたいと言う。</p></div><div type="language" xml:lang="en"><p xml:id="r2-en">ENGLISH_ONLY_DO_NOT_USE</p></div></div>
    <div type="record" n="7" xml:id="r7"><div type="language" xml:lang="ja"><p xml:id="r7-ja">結衣は庭に着いた。</p></div></div>
    </body></text></TEI>''')
    return read_tei(path, validate=False)


@pytest.fixture
def payload():
    return {'episodes': [{'id': 'e1', 'start_record': 2, 'end_record': 7,
            'title': '移動', 'action': '移動について語る',
            'summary': '結衣は門へ行きたいと言い、庭に着いた。', 'version_notes': []}],
            'concepts': [{'id': 'c1', 'name': '結衣', 'kind': 'person',
            'description': '門へ行きたいと言う人物。', 'aliases': ['結衣'],
            'evidence': [{'record': 2, 'language': 'ja'}]}],
            'associations': [{'episode_id': 'e1', 'concept_id': 'c1',
            'evidence': [{'record': 2, 'language': 'ja'}]}]}


def executable(tmp_path, initial, reviewed, *, failure=None, mutate_source=None, alias_reviews=None, rewritten=None):
    replies = tmp_path / 'replies.json'
    replies.write_text(json.dumps([initial, reviewed], ensure_ascii=False))
    path = tmp_path / 'fake_codex.py'
    path.write_text(f'#!{sys.executable}\n' + f'''
import json, sys
from pathlib import Path
args = sys.argv[1:]
last = Path(args[args.index('--output-last-message') + 1])
phase = 'review' if 'review' in last.parts or 'alias_rewrite' in last.parts else 'extraction'
request = sys.stdin.read()
with Path({str(tmp_path / 'calls.jsonl')!r}).open('a') as stream:
    stream.write(json.dumps({{'phase': phase, 'request': request}}) + '\\n')
if {failure!r} == phase:
    print(json.dumps({{'type': 'error', 'message': 'HTTP 429 Too Many Requests'}}), flush=True)
    sys.exit(1)
if phase == 'review' and {str(mutate_source) if mutate_source else None!r}:
    Path({str(mutate_source)!r}).write_text('changed')
reply = json.loads(Path({str(replies)!r}).read_text())[phase == 'review']
if 'alias_rewrite' in last.parts and {rewritten is not None!r}:
    reply = {rewritten!r}
if 'alias_review' in last.parts:
    reply = {alias_reviews!r}
    if isinstance(reply, list):
        candidate = next(part for part in last.parts if part.startswith('candidate-'))
        reply = reply[int(candidate.split('-')[1])]
text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
last.write_text(text)
for event in [{{'type':'thread.started'}}, {{'type':'turn.started','model':'gpt-6-luna'}},
              {{'type':'item.completed','item':{{'type':'agent_message','text':text}}}},
              {{'type':'turn.completed','usage':{{}}}}]:
    print(json.dumps(event), flush=True)
''')
    path.chmod(0o700)
    return path


def calls(tmp_path):
    return [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text().splitlines()]


def test_two_calls_and_real_persisted_product(document, payload, tmp_path):
    reviewed = deepcopy(payload)
    reviewed['episodes'][0]['summary'] = '結衣は門へ行きたいと言う。その後、庭に着いた。'
    program = executable(tmp_path, payload, reviewed)
    output = tmp_path / 'run'
    before = Path(document['source']['tei_path']).read_bytes()
    report = run_single(document, output, codex_path=program, timeout=10)
    assert report['success'] and report['memory_published']
    assert report['semantic_tasks_completed'] == 2
    assert report['limitations']['semantic_truth_guaranteed'] is False
    assert [call['phase'] for call in calls(tmp_path)] == ['extraction', 'review']
    for phase in ['extraction', 'review']:
        request = (output / phase / 'request.json').read_text()
        assert 'ENGLISH_ONLY_DO_NOT_USE' not in request
        assert '結衣' in request
        runner = json.loads((output / phase / 'model/run_report.json').read_text())
        assert len(runner['attempts']) == 1
    review = json.loads((output / 'review/request.json').read_text())
    assert review['CANDIDATE'] == payload
    assert json.loads((output / 'extraction/candidate.json').read_text()) == payload
    assert json.loads((output / 'review/candidate.json').read_text()) == reviewed
    product = json.loads((output / 'product.json').read_text())
    with MemoryStore(output / 'memory.sqlite') as store:
        actual = store.export_document()
    expected = product['memory']
    assert actual.keys() == expected.keys()
    for key in expected:
        assert (sorted(actual[key], key=lambda r: r['id']) == sorted(expected[key], key=lambda r: r['id'])
                if isinstance(expected[key], list) else actual[key] == expected[key])
    assert product['diagnostics']['association_profile'] == 'explicit-source-v1'
    assert len(actual['associations']) == 1
    assert Path(document['source']['tei_path']).read_bytes() == before
    options = json.loads((output / 'options.json').read_text())
    assert options['nli_enabled'] is False and options['semantic_tasks'] == 2
    assert options['implementation'] and options['source_sha256']
    assert all((output / name).exists() for name in ['source.json', 'inventory.json', 'citations.json'])


def test_review_can_replace_ids_resegment_delete_and_add(document, payload, tmp_path):
    reviewed = deepcopy(payload)
    first = reviewed['episodes'][0]
    first.update(id='new1', end_record=2)
    reviewed['episodes'].append({**first, 'id': 'new2', 'start_record': 7, 'end_record': 7})
    reviewed['concepts'][0]['id'] = 'newc'
    reviewed['associations'] = [{'episode_id': 'new2', 'concept_id': 'newc',
                                'evidence': [{'record': 7, 'language': 'ja'}]}]
    program = executable(tmp_path, payload, reviewed)
    assert run_single(document, tmp_path / 'run', codex_path=program, timeout=10)['success']
    assert len(calls(tmp_path)) == 2


@pytest.mark.parametrize('kind', ['coverage', 'duplicate', 'endpoint', 'range', 'alias', 'language', 'extra'])
def test_invalid_payload_rejected(document, payload, kind):
    bad = deepcopy(payload)
    if kind == 'coverage':
        bad['episodes'][0]['end_record'] = 2
    elif kind == 'duplicate':
        bad['concepts'] *= 2
    elif kind == 'endpoint':
        bad['associations'][0]['concept_id'] = 'absent'
    elif kind == 'range':
        bad['episodes'] = [{**payload['episodes'][0], 'end_record': 2},
                           {**payload['episodes'][0], 'id': 'e2', 'start_record': 7}]
        bad['associations'][0]['evidence'][0]['record'] = 7
    elif kind == 'alias':
        bad['concepts'][0]['aliases'] = ['invented']
    elif kind == 'language':
        bad['concepts'][0]['evidence'][0]['language'] = 'en'
    else:
        bad['unknown'] = []
    with pytest.raises(ValueError):
        validate_payload(bad, document)


@pytest.mark.parametrize('phase', ['extraction', 'review'])
@pytest.mark.parametrize('failure', ['structural', 'invalid_json', 'transient'])
def test_failure_preserves_raw_and_never_retries(document, payload, tmp_path, phase, failure):
    bad = deepcopy(payload)
    bad['associations'][0]['concept_id'] = 'missing'
    reply = '{invalid' if failure == 'invalid_json' else bad
    initial, reviewed = (reply, payload) if phase == 'extraction' else (payload, reply)
    program = executable(tmp_path, initial, reviewed, failure=phase if failure == 'transient' else None)
    output = tmp_path / 'run'
    with pytest.raises((ValueError, RuntimeError)):
        run_single(document, output, codex_path=program, timeout=10, max_retries=0)
    assert len(calls(tmp_path)) == (1 if phase == 'extraction' else 2)
    report = json.loads((output / 'report.json').read_text())
    assert report['status'] == 'failed' and not report['memory_published']
    assert not (output / 'product.json').exists()
    assert not (output / 'memory.sqlite').exists()
    assert (output / phase / 'schema.json').exists()
    assert list((output / phase / 'model').rglob('attempt_report.json'))
    if failure == 'structural':
        assert json.loads((output / phase / 'candidate.json').read_text()) == bad


def test_source_mutation_blocks_publication(document, payload, tmp_path):
    program = executable(tmp_path, payload, payload, mutate_source=document['source']['tei_path'])
    with pytest.raises(ValueError):
        run_single(document, tmp_path / 'run', codex_path=program, timeout=10)
    assert not (tmp_path / 'run/memory.sqlite').exists()
    assert not json.loads((tmp_path / 'run/report.json').read_text())['success']


def test_fresh_directory_and_budget(document, payload, tmp_path):
    program = executable(tmp_path, payload, payload)
    with pytest.raises(ValueError, match='fresh'):
        run_single(document, tmp_path, codex_path=program)
    with pytest.raises(ValueError, match='request_max_chars'):
        run_single(document, tmp_path / 'small', codex_path=program, request_max_chars=1024)
    assert not (tmp_path / 'calls.jsonl').exists()


def test_schema_has_unbound_endpoints_and_bound_ja_evidence(document):
    schema = full_schema(document)
    item = schema['properties']['associations']['items']['properties']
    assert item['episode_id'] == {'type': 'string', 'minLength': 1}
    assert item['concept_id'] == {'type': 'string', 'minLength': 1}
    assert item['evidence']['items']['properties']['record']['enum'] == [2, 7]
    assert item['evidence']['items']['properties']['language']['const'] == 'ja'


def test_review_may_remove_all_concepts_and_links(document, payload, tmp_path):
    reviewed = {**payload, 'concepts': [], 'associations': []}
    program = executable(tmp_path, payload, reviewed)
    assert run_single(document, tmp_path / 'run', codex_path=program, timeout=10)['success']
    product = json.loads((tmp_path / 'run/product.json').read_text())
    assert product['memory']['concepts'] == []
    assert product['memory']['associations'] == []


@pytest.mark.parametrize('phase', ['extraction', 'review'])
def test_transport_schema_failure_preserves_raw(document, payload, tmp_path, phase):
    bad = deepcopy(payload)
    bad['episodes'][0].pop('title')
    initial, reviewed = (bad, payload) if phase == 'extraction' else (payload, bad)
    program = executable(tmp_path, initial, reviewed)
    output = tmp_path / 'run'
    with pytest.raises(RuntimeError):
        run_single(document, output, codex_path=program, timeout=10, max_retries=0)
    assert len(calls(tmp_path)) == (1 if phase == 'extraction' else 2)
    assert not (output / 'memory.sqlite').exists()
    assert list((output / phase / 'model').rglob('last_message.json'))


@pytest.mark.parametrize('kind', ['duplicate_episode', 'duplicate_pair', 'reverse', 'notes'])
def test_remaining_structural_contracts(document, payload, kind):
    bad = deepcopy(payload)
    if kind == 'duplicate_episode':
        bad['episodes'] *= 2
    elif kind == 'duplicate_pair':
        bad['associations'] *= 2
    elif kind == 'reverse':
        bad['episodes'][0].update(start_record=7, end_record=2)
    else:
        bad['episodes'][0]['version_notes'] = [{}]
    with pytest.raises(ValueError):
        validate_payload(bad, document)


def test_extraction_alias_error_reaches_single_review_unchanged(document, payload, tmp_path):
    initial = deepcopy(payload)
    initial['concepts'][0]['aliases'] = ['invented']
    result = run_single(document, tmp_path / 'run',
                        codex_path=executable(tmp_path, initial, payload), timeout=10)
    assert result['success'] and len(calls(tmp_path)) == 2
    request = json.loads((tmp_path / 'run/review/request.json').read_text())
    assert request['CANDIDATE'] == initial


def test_exact_duplicate_aliases_preserve_raw_and_independent_decisions(document, payload, tmp_path):
    from packages.plugins.memory.src.tei_memory.alias_publication import load_publication_payload
    from packages.plugins.memory.src.tei_memory.block_cache import _verify_product
    raw = deepcopy(payload)
    raw['concepts'][0]['aliases'] = ['結衣', '結門', '結衣', '結門']
    distinct = deepcopy(raw)
    distinct['concepts'][0]['aliases'] = ['結衣', '結門']
    with pytest.raises(ValueError, match='Duplicate aliases'):
        validate_payload(raw, document)
    output = tmp_path / 'run'
    result = run_single(document, output, codex_path=executable(
        tmp_path, raw, raw, alias_reviews={'is_term': True}), timeout=10)
    assert result['success'] and len(calls(tmp_path)) == 3
    for phase in ('extraction', 'review'):
        assert json.loads((output / phase / 'candidate.json').read_text()) == raw
        assert json.loads((output / phase / 'model/run_report.json').read_text())['output'] == raw
    assert json.loads((output / 'review/request.json').read_text())['CANDIDATE'] == distinct
    assert load_publication_payload(output) == distinct
    _verify_product(output, document)


def test_candidate_aliases_only_collapse_identical_strings_in_the_same_concept(payload):
    aliases = ['dance', 'Dance', 'Dancing', 'Dancing', 'dance ', 'é', 'e\u0301']
    raw = deepcopy(payload)
    raw['concepts'][0]['aliases'] = aliases.copy()
    raw['concepts'].append(dict(raw['concepts'][0], id='c2', aliases=['dance']))
    projected = canonicalize_candidate_aliases(raw)
    assert projected['concepts'][0]['aliases'] == ['dance', 'Dance', 'Dancing', 'dance ', 'é', 'e\u0301']
    assert projected['concepts'][1]['aliases'] == ['dance']
    assert raw['concepts'][0]['aliases'] == aliases
    assert canonicalize_candidate_aliases(projected) == projected
    raw['concepts'][0]['aliases'] = 'dance'
    with pytest.raises(ValueError, match='list of strings'):
        canonicalize_candidate_aliases(raw)


def test_unfixed_alias_after_review_blocks_publication(document, payload, tmp_path):
    initial = deepcopy(payload)
    initial['concepts'][0]['aliases'] = ['invented']
    with pytest.raises(ValueError, match='Alias must be literal'):
        run_single(document, tmp_path / 'run',
                   codex_path=executable(tmp_path, initial, initial), timeout=10)
    assert len(calls(tmp_path)) == 3
    assert not (tmp_path / 'run/memory.sqlite').exists()


def test_alias_adjudication_does_not_mutate_source(document, payload, tmp_path):
    original = deepcopy(document)
    payload['concepts'][0]['aliases'] = ['結門']
    program = executable(tmp_path, payload, payload,
                         alias_reviews={'is_term': True})
    output = tmp_path / 'run'
    report = run_single(document, output, codex_path=program, timeout=10)
    assert report['success'] and report['memory_published']
    assert json.loads((output / 'alias_reviews.json').read_text())
    assert document == original
    assert json.loads((output / 'source_document.json').read_text()) == original


def test_alias_published_product_retains_strict_source_check(document, payload, tmp_path):
    from packages.plugins.memory.src.tei_memory.block_cache import _verify_product
    original = deepcopy(document)
    payload['concepts'][0]['aliases'] = ['結門']
    program = executable(tmp_path, payload, payload,
                         alias_reviews={'is_term': True})
    output = tmp_path / 'run'
    assert run_single(document, output, codex_path=program, timeout=10)['success']
    _verify_product(output, original)
    altered = deepcopy(original)
    altered['records'][0]['languages']['ja'] += 'modified'
    with pytest.raises(ValueError, match='snapshot differs'):
        _verify_product(output, altered)


def test_wrong_alias_citation_is_returned_for_one_full_rewrite(document, payload, tmp_path):
    bad = deepcopy(payload)
    bad['concepts'][0]['aliases'] = ['庭']
    fixed = deepcopy(bad)
    fixed['concepts'][0]['evidence'].append({'record': 7, 'language': 'ja'})
    fixed['concepts'][0]['aliases'].append('庭')
    output = tmp_path / 'run'
    result = run_single(document, output, codex_path=executable(tmp_path, bad, bad, rewritten=fixed), timeout=10)
    assert result['semantic_tasks_completed'] == 3
    assert json.loads((output / 'review/initial_candidate.json').read_text()) == bad
    assert json.loads((output / 'review/candidate.json').read_text()) == fixed
    assert json.loads((output / 'alias_rewrite/candidate.json').read_text()) == fixed
    assert json.loads((output / 'publication_payload.json').read_text())['concepts'][0]['aliases'] == ['庭']
    request = json.loads((output / 'alias_rewrite/request.json').read_text())
    assert request['CANDIDATE'] == bad
    assert request['ALIAS_ERRORS'] == [{'concept_id': 'c1', 'alias': '庭',
                                      'evidence': [{'record': 2, 'language': 'ja'}]}]
    assert (output / 'memory.sqlite').is_file()
    assert document.get('_reviewed_aliases') is None


def test_alias_rewrite_other_errors_still_block_publication(document, payload, tmp_path):
    bad = deepcopy(payload)
    bad['concepts'][0]['aliases'] = ['庭']
    fixed = deepcopy(bad)
    fixed['concepts'][0]['evidence'].append({'record': 7, 'language': 'ja'})
    fixed['associations'][0]['concept_id'] = 'missing'
    output = tmp_path / 'run'
    with pytest.raises(ValueError):
        run_single(document, output, codex_path=executable(tmp_path, bad, bad, rewritten=fixed), timeout=10)
    assert len(calls(tmp_path)) == 3
    assert not (output / 'memory.sqlite').exists()
