"""Publication projections driven only by explicit independent alias decisions.

Model replies stay immutable.  A rejected alias is excluded from the derived
publication payload; its concept, source evidence and other facts are retained.
Old producers keep their original strict behavior and are never upgraded here.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path


POLICY = 'independent-alias-rejection-projection-v1'
LEGACY_POLICY = 'alias-rejection-blocks-publication-v1'
CANDIDATE_ALIAS_POLICY = 'distinct-exact-aliases-in-source-order-v1'


def canonicalize_candidate_aliases(payload):
    """Keep the first occurrence of each exact alias within a single model Concept."""
    concepts = list(payload['concepts'])
    changed = False
    for index, concept in enumerate(concepts):
        aliases = concept['aliases']
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
            raise ValueError('Concept aliases must be a list of strings')
        distinct = list(dict.fromkeys(aliases))
        if len(distinct) != len(aliases):
            concepts[index] = {**concept, 'aliases': distinct}
            changed = True
    return {**payload, 'concepts': concepts} if changed else payload


def _read(path):
    def pairs(items):
        value = {}
        for key,item in items:
            if key in value:
                raise ValueError('Duplicate JSON key in alias publication proof')
            value[key] = item
        return value
    def constant(_value):
        raise ValueError('Nonfinite JSON value in alias publication proof')
    return json.loads(Path(path).read_bytes(),object_pairs_hook=pairs,parse_constant=constant)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _value_sha(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
                                    separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _same(left,right):
    # JSON booleans and integers are distinct even though Python True == 1.
    return _value_sha(left)==_value_sha(right)


def _write(path,value):
    with Path(path).open('x',encoding='utf-8') as stream:
        import os
        os.fchmod(stream.fileno(),0o600)
        json.dump(value,stream,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)
        stream.write('\n')


def producer_policy(directory):
    options = _read(Path(directory)/'options.json')
    policy = options.get('alias_decision_policy',LEGACY_POLICY)
    if policy not in {POLICY,LEGACY_POLICY}:
        raise ValueError('Unknown alias publication policy')
    report_path = Path(directory)/'report.json'
    if report_path.exists():
        declared = _read(report_path).get('alias_decision_policy')
        if declared is not None and declared != policy:
            raise ValueError('Alias publication report and producer policies differ')
    return policy


def candidate_alias_policy(directory):
    value = _read(Path(directory)/'options.json').get('candidate_alias_policy')
    if value not in (None, CANDIDATE_ALIAS_POLICY):
        raise ValueError('Unknown model candidate alias policy')
    return value


def _derive_single(directory,raw,document):
    from .alias_review import candidates
    directory = Path(directory)
    original = directory/'review/candidate.json'
    if not _same(_read(original),raw):
        raise ValueError('Alias publication raw candidate differs from its preserved reply')
    alias_policy = candidate_alias_policy(directory)
    candidate_payload = canonicalize_candidate_aliases(raw) if alias_policy else raw
    base = deepcopy(document)
    base.pop('_reviewed_aliases',None)
    pending = candidates(candidate_payload,base)
    review = directory/'alias_review'
    expected_dirs = {f'candidate-{index:06d}' for index in range(len(pending))}
    actual_dirs = {path.name for path in review.glob('candidate-*')} if review.exists() else set()
    if actual_dirs != expected_dirs:
        raise ValueError('Independent alias decision set is incomplete or contains extra candidates')
    decisions, approvals, rejected = [], [], []
    for index,candidate in enumerate(pending):
        relative = Path('alias_review')/f'candidate-{index:06d}'
        request_path,response_path = directory/relative/'request.json',directory/relative/'response.json'
        if not _same(_read(request_path),{'candidates':[candidate]}):
            raise ValueError('Independent alias request is not bound to the exact source candidate')
        response = _read(response_path)
        if not isinstance(response,dict) or set(response)!={'is_term'} or type(response['is_term']) is not bool:
            raise ValueError('Independent alias decision must contain exactly one boolean')
        transport_path = directory/relative/'model/run_report.json'
        transport = _read(transport_path)
        transport_output = transport.get('output') if isinstance(transport,dict) else None
        if (not isinstance(transport,dict) or transport.get('success') is not True
                or transport.get('profile') not in {'codex-text-only-v1','api-text-only-v1'}
                or not isinstance(transport_output,dict) or set(transport_output)!={'is_term'}
                or type(transport_output['is_term']) is not bool or not _same(transport_output,response)):
            raise ValueError('Independent alias response differs from its successful raw transport receipt')
        binding = {key:deepcopy(candidate[key]) for key in ('concept_id','alias','evidence')}
        decisions.append({**binding,'candidate':index,'is_term':response['is_term'],
                          'request_path':relative.as_posix()+'/request.json',
                          'request_sha256':_sha(request_path),
                          'response_path':relative.as_posix()+'/response.json',
                          'response_sha256':_sha(response_path),
                          'transport_report_path':relative.as_posix()+'/model/run_report.json',
                          'transport_report_sha256':_sha(transport_path)})
        (approvals if response['is_term'] else rejected).append(binding)
    approvals_path = directory/'alias_reviews.json'
    observed_approvals = _read(approvals_path) if approvals_path.exists() else []
    if not _same(observed_approvals,approvals):
        raise ValueError('Alias approvals differ from explicit independent true decisions')
    projected = deepcopy(candidate_payload)
    for binding in rejected:
        targets = [concept for concept in projected['concepts'] if concept.get('id')==binding['concept_id']]
        if (len(targets)!=1 or not _same(targets[0].get('evidence'),binding['evidence'])
                or targets[0]['aliases'].count(binding['alias'])!=1):
            raise ValueError('Rejected alias is not bound to one exact original concept and evidence')
        targets[0]['aliases'].remove(binding['alias'])
    audit = {'profile':POLICY,'raw_candidate_sha256':_sha(original),
             'raw_payload_sha256':_value_sha(raw),'publication_payload_sha256':_value_sha(projected),
             'decisions':decisions,'rejected_alias_count':len(rejected)}
    if alias_policy:
        audit['candidate_alias_policy'] = alias_policy
    return projected,audit


def prepare_publication_payload(raw,document,directory):
    """Create a separate payload and audit after all decisions are complete."""
    directory = Path(directory)
    if producer_policy(directory)!=POLICY:
        raise ValueError('A new alias projection requires its explicit producer policy')
    projected,audit = _derive_single(directory,raw,document)
    _write(directory/'publication_payload.json',projected)
    _write(directory/'alias_decisions.json',audit)
    return projected,audit['rejected_alias_count']


def _prefix_payload(payload,prefix):
    result = deepcopy(payload)
    for collection in ('episodes','concepts'):
        for row in result[collection]:
            row['id'] = prefix+row['id']
    for row in result['associations']:
        row['episode_id'] = prefix+row['episode_id']
        row['concept_id'] = prefix+row['concept_id']
    return result


def _derive_section(directory):
    directory = Path(directory)
    plan = _read(directory/'window_plan.json')
    windows = plan.get('windows') if isinstance(plan,dict) else None
    if not isinstance(windows,list):
        raise ValueError('Section publication lacks a window plan')
    expected = {'episodes':[],'concepts':[],'associations':[]}
    approvals,proofs = [],[]
    from .chapter_pipeline import _window_document
    parent_document = _read(directory/'source_document.json')
    alias_policy = candidate_alias_policy(directory)
    for index,records in enumerate(windows):
        child = directory/'windows'/f'{index:06d}'
        document = _read(child/'source_document.json')
        expected_source = _window_document(parent_document,records)
        expected_source.pop('_reviewed_aliases',None)
        if not _same(document,expected_source):
            raise ValueError('Section window source differs from its publication plan')
        if producer_policy(child)!=POLICY or candidate_alias_policy(child)!=alias_policy:
            raise ValueError('A new section cannot silently mix alias producer policies')
        payload = load_publication_payload(child,document=document)
        prefix = f'w{index:06d}:'
        payload = _prefix_payload(payload,prefix)
        for collection in expected:
            expected[collection].extend(payload[collection])
        path = child/'alias_reviews.json'
        for approval in _read(path) if path.exists() else []:
            approval = deepcopy(approval)
            approval['concept_id'] = prefix+approval['concept_id']
            approvals.append(approval)
        proofs.append({'window':index,'alias_decisions_sha256':_sha(child/'alias_decisions.json')})
    parent_approvals = directory/'alias_reviews.json'
    if not _same(_read(parent_approvals) if parent_approvals.exists() else [],approvals):
        raise ValueError('Section alias approvals differ from its independently reviewed windows')
    audit = {'profile':POLICY,'window_proofs':proofs,
             'publication_payload_sha256':_value_sha(expected)}
    if alias_policy:
        audit['candidate_alias_policy'] = alias_policy
    return expected,audit


def prepare_section_audit(directory):
    directory = Path(directory)
    if producer_policy(directory)!=POLICY:
        raise ValueError('A new section alias audit requires its explicit producer policy')
    projected,audit = _derive_section(directory)
    if not _same(_read(directory/'reviewed_payload.json'),projected):
        raise ValueError('Combined section payload differs from its reviewed window projections')
    _write(directory/'alias_decisions.json',audit)


def load_publication_payload(directory,*,document=None):
    """Strict replay reader; no model calls, implicit approvals or upgrades."""
    directory = Path(directory)
    windowed = (directory/'window_plan.json').exists()
    policy = producer_policy(directory)
    if policy==LEGACY_POLICY:
        if (directory/'publication_payload.json').exists() or (directory/'alias_decisions.json').exists():
            raise ValueError('Legacy alias products cannot acquire an unversioned projection')
        if windowed:
            plan = _read(directory/'window_plan.json')
            for index in range(len(plan['windows'])):
                child = directory/'windows'/f'{index:06d}'
                if producer_policy(child)!=LEGACY_POLICY:
                    raise ValueError('Legacy sections cannot silently mix new alias producer policies')
                if (child/'publication_payload.json').exists() or (child/'alias_decisions.json').exists():
                    raise ValueError('Legacy section windows cannot acquire unversioned alias projections')
        return _read(directory/('reviewed_payload.json' if windowed else 'review/candidate.json'))
    if windowed:
        expected,audit = _derive_section(directory)
        actual = _read(directory/'reviewed_payload.json')
    else:
        if document is None:
            document = _read(directory/'source_document.json')
        raw = _read(directory/'review/candidate.json')
        expected,audit = _derive_single(directory,raw,document)
        actual = _read(directory/'publication_payload.json')
    if not _same(_read(directory/'alias_decisions.json'),audit) or not _same(actual,expected):
        raise ValueError('Alias publication projection or decision audit differs from its exact reviewed inputs')
    return actual
