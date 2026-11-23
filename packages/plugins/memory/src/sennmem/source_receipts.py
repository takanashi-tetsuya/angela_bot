"""Read-only proof of extraction coverage before any L1 model work.

Receipts attest byte identity and source binding, not semantic correctness.
Selection profiles preserve their explicit subset scope and never become a
whole-corpus completeness claim.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path


CACHE_PROFILE = 'tei-block-cache-v1'
PRODUCT_PROFILE = 'sennmem-source-products-v1'
SELECTION_PROFILE = 'sennmem-verified-selection-v1'
RECOVERY_PROFILE = 'sennmem-verified-corpus-recovery-v1'


def _load(path):
    return json.loads(Path(path).read_bytes())


def _inside(root, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError('Product receipt requires a relative output path')
    location = (root / relative).resolve()
    if not location.is_relative_to(root):
        raise ValueError('Product receipt escapes its workflow')
    return location


def _digest(path):
    from packages.plugins.memory.src.tei_memory.natural_source import _file_hash
    return _file_hash(path)


def _coverage(state):
    blocks, total = state.get('blocks'), state.get('total')
    if (not isinstance(blocks, dict) or type(total) is not int or total < 1
            or len(blocks) != total or state.get('status') not in {'completed', 'awaiting_concept_merge'}
            or any(not isinstance(key, str) or not key or not isinstance(row, dict)
                   for key, row in blocks.items())):
        raise ValueError('Extraction is not complete; no index model calls or release publication allowed')
    return blocks


def _cache_authority(workflow, state, *, selected=None):
    """Verify selected products against their ORIGINAL cache/execution roots."""
    from packages.plugins.memory.src.tei_memory.block_cache import (_block, _empty_source, _encoded, _files,
                                         _legacy_product, _recover_product)
    configuration = state.get('configuration')
    if not isinstance(configuration, dict):
        raise ValueError('Cached extraction lacks its producer configuration')
    fingerprint = hashlib.sha256(_encoded(configuration)).hexdigest()
    if state.get('fingerprint') != fingerprint:
        raise ValueError('Cached extraction configuration fingerprint mismatch')
    cache_value = state.get('cache_root')
    if not isinstance(cache_value, str) or not Path(cache_value).is_absolute():
        raise ValueError('Cached extraction lacks its canonical cache root')
    cache = Path(cache_value).resolve()
    if str(cache) != cache_value or cache.is_relative_to(workflow) or workflow.is_relative_to(cache):
        raise ValueError('Cached source and execution roots must be canonical and separate')
    manifest = _load(cache / 'manifest.json')
    entries, total = manifest.get('blocks'), manifest.get('total')
    if (manifest.get('profile') != CACHE_PROFILE or manifest.get('status') != 'completed'
            or not isinstance(entries, list) or type(total) is not int or total < 1
            or len(entries) != total or state.get('total') != total):
        raise ValueError('Cache manifest is not a complete structural-block plan')
    if any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
           or not row['id'] for row in entries):
        raise ValueError('Cache manifest has malformed block identities')
    by_id = {row['id']: row for row in entries}
    if len(by_id) != total:
        raise ValueError('Cache manifest repeats a structural block identity')
    blocks = state.get('blocks')
    if not isinstance(blocks, dict) or set(blocks) - by_id.keys():
        raise ValueError('Execution receipts contain unknown cached block identities')
    if selected is None and set(blocks) != set(by_id):
        raise ValueError('Execution receipt identities differ from the complete cache plan')
    selected = set(blocks) if selected is None else set(selected)
    if not selected or selected - blocks.keys() or selected - by_id.keys():
        raise ValueError('Selected block identities are absent from the original execution/cache plan')
    source_value = manifest.get('source')
    if not isinstance(source_value, str) or not Path(source_value).is_absolute():
        raise ValueError('Cache manifest lacks its authoritative source path')
    source = Path(source_value).resolve()
    if (str(source) != source_value or source.is_relative_to(cache)
            or configuration.get('source_sha256') != manifest.get('source_sha256')
            or _digest(source) != manifest.get('source_sha256')):
        raise ValueError('Cache authority source SHA binding mismatch')
    if manifest.get('options') != {key: configuration.get(key)
                                   for key in ('target_tokens', 'request_max_chars')}:
        raise ValueError('Cache structural plan differs from producer options')
    empty, directories = [], {}
    for number, identifier in enumerate(sorted(selected), 1):
        entry, receipt = by_id[identifier], blocks[identifier]
        if (not isinstance(receipt, dict) or receipt.get('fingerprint') != fingerprint
                or receipt.get('block_sha256') != entry.get('sha256')):
            raise ValueError('Block receipt producer/source mismatch')
        document = _block(cache, entry)
        if receipt.get('status') == 'skipped':
            if receipt.get('reason') != 'empty_source' or not _empty_source(document):
                raise ValueError('Skipped block lacks a verified empty authoritative source')
            if receipt.get('output') is not None or receipt.get('legacy_path') is not None:
                raise ValueError('An empty-source receipt must not point at a published product')
            empty.append(identifier)
            continue
        if receipt.get('status') != 'completed':
            raise ValueError('Unresolved blocks prevent source-bound memory preparation')
        if 'legacy_path' in receipt:
            legacy_value = state.get('legacy_root')
            if not isinstance(legacy_value, str) or not Path(legacy_value).is_absolute():
                raise ValueError('Legacy product lacks its bound original root')
            legacy = Path(legacy_value).resolve()
            if str(legacy) != legacy_value:
                raise ValueError('Legacy root is not canonical')
            directory = _legacy_product(legacy, entry, document, configuration)
            if receipt['legacy_path'] != str(directory) or 'output' in receipt:
                raise ValueError('Legacy receipt directory differs from its fixed source location')
        else:
            relative = receipt.get('output')
            directory = _inside(workflow, relative)
            parts = Path(relative).parts
            if (len(parts) != 4 or parts[:3] != ('blocks', identifier, 'attempts')
                    or len(parts[3]) != 6 or not parts[3].isascii() or not parts[3].isdigit()
                    or directory != workflow / 'blocks' / identifier / 'attempts' / parts[3]):
                raise ValueError('Receipt product directory does not match its structural block identity')
            _recover_product(directory, document, configuration)
        if _files(directory) != receipt.get('files'):
            raise ValueError('Block receipt full product hash mismatch')
        directories[identifier] = directory
        if number % 25 == 0 or number == len(selected):
            from packages.plugins.memory.src.tei_memory.log import event
            event('memory.source_verify', phase='verified', processed=number, total=len(selected))
    return sorted(empty), directories


def _standalone(workflow, state):
    from packages.plugins.memory.src.tei_memory.block_cache import _files
    from packages.plugins.memory.src.tei_memory.extraction import materialize
    from packages.plugins.memory.src.tei_memory.natural_source import verify_source_snapshot
    from packages.plugins.memory.src.tei_memory.source import read_tei
    from .publication import _read_block, _canonical
    for identifier, receipt in _coverage(state).items():
        if receipt.get('status') != 'completed' or 'legacy_path' in receipt:
            raise ValueError('Standalone source products require completed in-workflow products')
        directory = _inside(workflow, receipt.get('output'))
        product, proposal, memory, _ = _read_block(directory, receipt)
        if _files(directory) != receipt.get('files'):
            raise ValueError('Standalone product full file hash mismatch')
        source = product.get('source', {})
        if not isinstance(source, dict) or not isinstance(source.get('tei_path'), str):
            raise ValueError('Standalone product lacks its original TEI source')
        original = read_tei(source['tei_path'])
        snapshot_path = directory / 'source_document.json'
        document = _load(snapshot_path) if snapshot_path.is_file() else original
        verify_source_snapshot(document)
        if document['source'] != source or original['source'] != source:
            raise ValueError('Standalone product source differs from its canonical original XML')
        expected = original
        if 'chapter_scope' in document:
            from packages.plugins.memory.src.tei_memory.chapter_pipeline import _section_document, _window_document, chapter_scopes
            scope = document['chapter_scope']
            scopes = chapter_scopes(original, target_tokens=scope.get('selection_target_tokens', 8000))
            if scope not in scopes:
                raise ValueError('Standalone source snapshot has an unverified structural partition')
            expected = _section_document(original, scope)
            if 'window_scope' in document:
                expected = _window_document(expected, document['window_scope']['record_ids'])
        if document != expected:
            raise ValueError('Standalone source snapshot differs from its canonical original XML projection')
        reconstruction = deepcopy(document)
        approvals = directory / 'alias_reviews.json'
        if approvals.exists():
            reconstruction['_reviewed_aliases'] = _load(approvals)
        options_path = directory/'options.json'
        options = _load(options_path) if options_path.exists() else {}
        if ('alias_decision_policy' in options or (directory/'alias_decisions.json').exists()
                or (directory/'publication_payload.json').exists() or (directory/'window_plan.json').exists()):
            from packages.plugins.memory.src.tei_memory.alias_publication import load_publication_payload
            from packages.plugins.memory.src.tei_memory.single_pipeline import _proposal
            reviewed = load_publication_payload(directory,document=reconstruction)
            if _proposal(reviewed) != proposal:
                raise ValueError('Standalone proposal differs from its source-bound alias publication projection')
        rebuilt = materialize(proposal, reconstruction,
                              narrative_profile=product.get('narrative_profile', 'parallel-language-v1'))
        # Publication persists JSON. Record-language maps have integer keys in
        # memory and JSON string keys on disk; compare the exact wire projection
        # without dropping any source, citation, or generated field.
        rebuilt = json.loads(json.dumps(rebuilt, ensure_ascii=False, allow_nan=False))
        # Only table ordering is incidental. Every source, citation, inventory,
        # generated assertion and graph value must reconstruct exactly.
        rebuilt['memory'] = _canonical(rebuilt['memory'])
        compared = deepcopy(product)
        compared['memory'] = _canonical(compared['memory'])
        if rebuilt != compared or _canonical(memory) != compared['memory']:
            raise ValueError('Standalone product differs from unchanged source-bound proposal materialization')
    return []


def _selection(workflow, state):
    blocks = _coverage(state)
    origin_value = state.get('source_workflow')
    ids = state.get('selected_ids')
    if (not isinstance(origin_value, str) or not Path(origin_value).is_absolute()
            or not isinstance(ids, list) or any(not isinstance(key, str) or not key for key in ids)
            or len(ids) != len(set(ids)) or set(ids) != set(blocks)):
        raise ValueError('Verified selection requires an explicit unique source-workflow block selection')
    origin = Path(origin_value).resolve()
    if str(origin) != origin_value or origin == workflow:
        raise ValueError('Verified selection requires a separate canonical original workflow')
    original_path = origin / 'state.json'
    before = _digest(original_path)
    if state.get('source_state_sha256') != before:
        raise ValueError('Verified selection original state SHA mismatch')
    original = _load(original_path)
    if (original.get('profile') != CACHE_PROFILE
            or original.get('status') not in {'completed', 'completed_with_errors', 'awaiting_concept_merge'}):
        raise ValueError('Verified selection original workflow is not a terminal cache-backed extraction')
    empty, directories = _cache_authority(origin, original, selected=ids)
    for identifier in ids:
        expected = deepcopy(original['blocks'][identifier])
        expected.pop('output', None)
        if identifier in directories:
            expected['legacy_path'] = str(directories[identifier])
        if blocks[identifier] != expected:
            raise ValueError('Verified selection receipt differs from its original source-bound receipt')
    if _digest(original_path) != before:
        raise ValueError('Original extraction state changed while validating its selection')
    return empty


def _corpus_recovery(workflow, state):
    """Verify a full immutable cache plan plus separately repaired products.

    Existing successful receipts cannot be replaced. Each originally unresolved
    nonempty block must have exactly one standalone reviewed replacement whose
    complete source snapshot equals the original canonical cached block.
    """
    blocks = _coverage(state)
    roots = {}
    for key in ('source_workflow', 'recovery_workflow'):
        value = state.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError('Corpus recovery requires canonical original and recovery roots')
        root = Path(value).resolve()
        if str(root) != value or root == workflow:
            raise ValueError('Corpus recovery roots must be separate and canonical')
        roots[key] = root
    if roots['source_workflow'] == roots['recovery_workflow']:
        raise ValueError('Recovered products must be separate from the original workflow')
    original_path = roots['source_workflow'] / 'state.json'
    recovered_path = roots['recovery_workflow'] / 'state.json'
    before = {'source_state_sha256': _digest(original_path),
              'recovery_state_sha256': _digest(recovered_path)}
    if any(state.get(key) != value for key, value in before.items()):
        raise ValueError('Corpus recovery original/replacement state SHA mismatch')
    original, recovered = _load(original_path), _load(recovered_path)
    if (original.get('profile') != CACHE_PROFILE
            or original.get('status') not in {'completed_with_errors', 'completed', 'awaiting_concept_merge'}
            or recovered.get('profile') != PRODUCT_PROFILE):
        raise ValueError('Corpus recovery requires original cache receipts and standalone reviewed products')
    recovered_blocks = _coverage(recovered)
    original_blocks = original.get('blocks', {})
    manifest = _load(Path(original['cache_root']) / 'manifest.json')
    entries = {row['id']: row for row in manifest['blocks']}
    if (len(entries) != manifest['total'] or set(entries) != set(original_blocks)
            or set(blocks) != set(entries) or state['total'] != manifest['total']
            or original.get('total') != manifest['total']):
        raise ValueError('Corpus recovery must cover the entire canonical structural-block plan')
    unresolved = {key for key, row in original_blocks.items()
                  if row.get('status') != 'completed'
                  and (row.get('status'), row.get('reason')) != ('skipped', 'empty_source')}
    if not unresolved or set(recovered_blocks) != unresolved:
        raise ValueError('Recovery must replace every and only originally unresolved block')
    settled = set(original_blocks) - unresolved
    if not settled:
        raise ValueError('Corpus recovery requires unchanged original successful receipts')
    empty, directories = _cache_authority(roots['source_workflow'], original, selected=settled)
    _standalone(roots['recovery_workflow'], recovered)
    from packages.plugins.memory.src.tei_memory.block_cache import _block
    for key in sorted(entries):
        if key in unresolved:
            receipt = recovered_blocks[key]
            if receipt.get('status') != 'completed':
                raise ValueError('An unresolved source cannot become an empty or skipped replacement')
            directory = _inside(roots['recovery_workflow'], receipt.get('output'))
            source = _load(directory / 'source_document.json')
            authority = _block(Path(original['cache_root']), entries[key])
            if source != authority:
                raise ValueError('Recovered source differs from its original canonical cached block')
        else:
            receipt = original_blocks[key]
            directory = directories.get(key)
        expected = deepcopy(receipt)
        expected.pop('output', None)
        if directory is not None:
            expected['legacy_path'] = str(directory)
        if blocks[key] != expected:
            raise ValueError('Corpus recovery receipt differs from its immutable verified original')
    if (_digest(original_path) != before['source_state_sha256']
            or _digest(recovered_path) != before['recovery_state_sha256']):
        raise ValueError('Original or recovered source state changed during verification')
    return empty


def verify_extraction_receipts(workflow, state):
    """Return proved empty IDs; unknown profiles and incomplete proof fail closed."""
    workflow = Path(workflow).expanduser().resolve()
    profile = state.get('profile') if isinstance(state, dict) else None
    if profile == CACHE_PROFILE:
        _coverage(state)
        return _cache_authority(workflow, state)[0]
    if profile == PRODUCT_PROFILE:
        return _standalone(workflow, state)
    if profile == SELECTION_PROFILE:
        return _selection(workflow, state)
    if profile == RECOVERY_PROFILE:
        return _corpus_recovery(workflow, state)
    raise ValueError('Extraction source-proof profile is missing or unsupported')
