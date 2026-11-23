"""Basic bindings for already-published L2; never replays XML or model reviews."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from .source_receipts import CACHE_PROFILE, PRODUCT_PROFILE, RECOVERY_PROFILE, SELECTION_PROFILE

BASIC_PROFILE = 'published_l2_basic_v1'
VALIDATION_PROFILES = ('published_l2', 'source_replay')
REQUIRED_FILES = ('product.json', 'proposal.json', 'memory.sqlite', 'report.json')


def validation_profile(value):
    if value not in VALIDATION_PROFILES:
        raise ValueError('validation_profile must be published_l2 or source_replay')
    return value


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _read(path, bindings):
    path = Path(path).resolve()
    payload = path.read_bytes()
    bindings[str(path)] = hashlib.sha256(payload).hexdigest()
    return json.loads(payload)


def _canonical_root(value):
    if not isinstance(value, str) or not Path(value).is_absolute() or str(Path(value).resolve()) != value:
        raise ValueError('Published L2 requires canonical bound workflow roots')
    return Path(value)


def product_directory(workflow, receipt):
    if 'legacy_path' in receipt:
        return _canonical_root(receipt['legacy_path'])
    value = receipt.get('output')
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError('Published L2 product requires a relative receipt output')
    result = (workflow / value).resolve()
    if not result.is_relative_to(workflow):
        raise ValueError('Published L2 receipt escapes its workflow')
    return result


def _coverage(state):
    blocks, total = state.get('blocks'), state.get('total')
    if (state.get('status') not in {'completed', 'awaiting_concept_merge'} or type(total) is not int
            or total < 1 or not isinstance(blocks, dict) or len(blocks) != total
            or any(not isinstance(key, str) or not key or not isinstance(row, dict) for key, row in blocks.items())):
        raise ValueError('Published L2 extraction is not complete')
    for row in blocks.values():
        if row.get('status') == 'completed':
            continue
        if (row.get('status'), row.get('reason')) != ('skipped', 'empty_source'):
            raise ValueError('Unresolved published L2 block prevents complete preparation')
        if row.get('output') is not None or row.get('legacy_path') is not None:
            raise ValueError('An empty receipt cannot point at a published product')
    return blocks


def _cache_plan(workflow, state, bindings, *, terminal_errors=False):
    if state.get('profile') != CACHE_PROFILE:
        raise ValueError('Published L2 cache profile is missing')
    terminal = {'completed', 'awaiting_concept_merge'} | ({'completed_with_errors'} if terminal_errors else set())
    if state.get('status') not in terminal:
        raise ValueError('Published L2 producer workflow is not terminal')
    configuration = state.get('configuration')
    if not isinstance(configuration, dict):
        raise ValueError('Published L2 cache lacks its producer configuration')
    encoded = (json.dumps(configuration, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if hashlib.sha256(encoded).hexdigest() != state.get('fingerprint'):
        raise ValueError('Published L2 producer configuration fingerprint mismatch')
    cache = _canonical_root(state.get('cache_root'))
    manifest = _read(cache / 'manifest.json', bindings)
    rows, total = manifest.get('blocks'), manifest.get('total')
    if (manifest.get('profile') != CACHE_PROFILE or manifest.get('status') != 'completed'
            or type(total) is not int or total < 1 or not isinstance(rows, list) or len(rows) != total
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'] for row in rows)):
        raise ValueError('Published L2 cache manifest must cover the complete structural plan')
    entries = {row['id']: row for row in rows}
    blocks = state.get('blocks')
    if (len(entries) != total or not isinstance(blocks, dict) or set(blocks) != set(entries)
            or state.get('total') != total):
        raise ValueError('Published L2 coverage differs from the complete cache manifest IDs')
    if (configuration.get('source_sha256') != manifest.get('source_sha256')
            or not isinstance(manifest.get('source_sha256'), str)
            or manifest.get('options') != {key: configuration.get(key) for key in ('target_tokens', 'request_max_chars')}):
        raise ValueError('Published L2 source version or structural options mismatch')
    for key, receipt in blocks.items():
        if (not isinstance(receipt, dict) or receipt.get('fingerprint') != state['fingerprint']
                or receipt.get('block_sha256') != entries[key].get('sha256')):
            raise ValueError('Published L2 block version differs from its manifest receipt')
        if receipt.get('status') == 'completed' and 'legacy_path' not in receipt:
            parts = Path(receipt.get('output', '')).parts
            if (len(parts) != 4 or parts[:3] != ('blocks', key, 'attempts')
                    or len(parts[3]) != 6 or not parts[3].isascii() or not parts[3].isdigit()):
                raise ValueError('Published L2 product path differs from its structural block identity')
    return entries


def published_l2_preflight(workflow, state):
    """Check published scope/version/necessary files, without opening original XML.

    The caller reads and checks the necessary product bytes during import. This
    function binds only small workflow/manifest JSON and filesystem metadata.
    """
    workflow = Path(workflow).resolve()
    blocks, bindings, whole = _coverage(state), {}, False
    profile = state.get('profile')
    if profile == CACHE_PROFILE:
        _cache_plan(workflow, state, bindings)
        whole = True
    elif profile == PRODUCT_PROFILE:
        pass
    elif profile == RECOVERY_PROFILE:
        original_root = _canonical_root(state.get('source_workflow'))
        recovery_root = _canonical_root(state.get('recovery_workflow'))
        if len({workflow, original_root, recovery_root}) != 3:
            raise ValueError('Published L2 recovery roots must be separate')
        original = _read(original_root / 'state.json', bindings)
        recovered = _read(recovery_root / 'state.json', bindings)
        if (bindings[str(original_root / 'state.json')] != state.get('source_state_sha256')
                or bindings[str(recovery_root / 'state.json')] != state.get('recovery_state_sha256')):
            raise ValueError('Published L2 recovery source/replacement state SHA mismatch')
        entries = _cache_plan(original_root, original, bindings, terminal_errors=True)
        replacements = _coverage(recovered)
        if recovered.get('profile') != PRODUCT_PROFILE or set(blocks) != set(entries) or state['total'] != len(entries):
            raise ValueError('Published L2 recovery must cover every canonical manifest block')
        unresolved = {key for key, row in original['blocks'].items()
                      if row.get('status') != 'completed' and
                      (row.get('status'), row.get('reason')) != ('skipped', 'empty_source')}
        if (not unresolved or set(replacements) != unresolved
                or ('recovered_ids' in state and set(state['recovered_ids']) != unresolved)):
            raise ValueError('Published L2 recovery must replace every and only unresolved receipt')
        for key in entries:
            root, receipt = ((recovery_root, replacements[key]) if key in unresolved
                             else (original_root, original['blocks'][key]))
            expected = deepcopy(receipt)
            if key in unresolved and receipt.get('status') != 'completed':
                raise ValueError('A recovered nonempty block must be published')
            if receipt.get('status') == 'completed':
                location = product_directory(root, receipt)
                expected.pop('output', None)
                expected['legacy_path'] = str(location)
            if blocks[key] != expected:
                raise ValueError('Published L2 union differs from immutable original/recovery receipts')
        whole = True
    elif profile == SELECTION_PROFILE:
        root = _canonical_root(state.get('source_workflow'))
        original = _read(root / 'state.json', bindings)
        if bindings[str(root / 'state.json')] != state.get('source_state_sha256'):
            raise ValueError('Published L2 selection source state SHA mismatch')
        entries = _cache_plan(root, original, bindings, terminal_errors=True)
        selected = state.get('selected_ids')
        if not isinstance(selected, list) or len(selected) != len(set(selected)) or set(selected) != set(blocks):
            raise ValueError('Published L2 selection requires its explicit exact selected IDs')
        for key in selected:
            if key not in entries:
                raise ValueError('Published L2 selected ID is absent from its original manifest')
            expected = deepcopy(original['blocks'][key])
            if expected.get('status') == 'completed':
                expected['legacy_path'] = str(product_directory(root, expected))
                expected.pop('output', None)
            if blocks[key] != expected:
                raise ValueError('Published L2 selection receipt differs from its original')
    else:
        raise ValueError('Published L2 source scope profile is missing or unsupported')
    directories = set()
    for receipt in blocks.values():
        if receipt['status'] != 'completed':
            continue
        directory = product_directory(workflow, receipt)
        if directory in directories:
            raise ValueError('Published L2 receipts repeat one product directory')
        directories.add(directory)
        hashes = receipt.get('files', {})
        for name in REQUIRED_FILES:
            value = hashes.get(name)
            if (not isinstance(value, str) or len(value) != 64 or any(char not in '0123456789abcdef' for char in value)
                    or not (directory / name).is_file()):
                raise ValueError('Published L2 lacks a necessary published product file/hash: ' + name)
    return {'profile': BASIC_PROFILE, 'original_xml_revalidated': False,
            'empty_source_blocks': sorted(key for key, row in blocks.items() if row['status'] == 'skipped'),
            'whole_corpus_complete': whole, 'version_bindings': bindings}


def check_version_bindings(bindings):
    if any(_sha(path) != expected for path, expected in bindings.items()):
        raise ValueError('Published L2 input source version changed during preparation')
