"""Copy verified completed blocks into a new, atomic, immutable release.

API: publish_workflow(workflow, output) returns the manifest dictionary.
Output: memory.sqlite (native v1), catalog.sqlite (sidecar v1), manifest.json.
Catalog row_ids(block, table_name, original_id, global_id) covers imported native
rows; a rebuilt L1 retains original index records in source_l1_rows instead of
mixing them into the new navigation graph. concepts(id, block, proposal_id, native_id) and entity_members(concept_id,
entity_id) use global concept IDs. entities/names implement exact person lookup.
blocks.metadata_json retains source, inventory and citations with ORIGINAL IDs;
join row_ids to resolve those IDs. No entities or entity edges enter memory.sqlite.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import asdict
import ctypes
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import NAMESPACE_URL, uuid5

from packages.plugins.memory.src.tei_memory.person_registry import register_people

from .store import MemoryStore, _RECORDS
from .types import IndexNode


TABLES = tuple(_RECORDS)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _file_hash(path):
    """Hash immutable products with fixed memory, including the full release DB."""
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _inside(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Receipt path escapes its root')
    return path


def _global(block, identifier):
    # JSON tuples are injective even for IDs containing delimiters or slashes.
    return _json([block, identifier])


def _canonical(memory):
    if set(memory) != {'format_version', *TABLES} or memory['format_version'] != 1:
        raise ValueError('Unexpected memory document schema')
    return {key: sorted(value, key=lambda row: row['id']) if key in TABLES else value
            for key, value in memory.items()}


def _check_sqlite(db):
    if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
            or db.execute('PRAGMA foreign_key_check').fetchall()):
        raise ValueError('SQLite integrity failure')
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    if tables != set(TABLES) or db.execute('PRAGMA user_version').fetchone()[0] != 1:
        raise ValueError('Unexpected SQLite schema')


def _export(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        _check_sqlite(db)
        db.row_factory = sqlite3.Row
        return {'format_version': 1, **{t: [dict(r) for r in db.execute(f'SELECT * FROM {t} ORDER BY id')]
                                       for t in TABLES}}


def _read_block(directory, receipt, *, validation_profile="source_replay"):
    from .published_l2 import validation_profile as checked_profile
    checked_profile(validation_profile)
    if validation_profile == "published_l2":
        return _read_published_block(directory, receipt)
    names = ['product.json', 'persisted_memory.json', 'proposal.json', 'memory.sqlite', 'report.json']
    data = {}
    hashes = receipt.get('files', {})
    for name in names:
        path = _inside(directory, name)
        payload = path.read_bytes()
        if name not in hashes or hashes[name] != _hash(payload):
            raise ValueError('Completed receipt hash mismatch: ' + name)
        data[name] = payload
    report = json.loads(data['report.json'])
    if report.get('success') is not True or report.get('memory_published') is not True:
        raise ValueError('Completed block is not published')
    product = json.loads(data['product.json'])
    memory = _export(_inside(directory, 'memory.sqlite'))
    if (_canonical(memory) != _canonical(product['memory'])
            or _canonical(memory) != _canonical(json.loads(data['persisted_memory.json']))):
        raise ValueError('Product, persisted memory and SQLite differ')
    # Detect mutation while the read-only database transaction was being read.
    if _hash(_inside(directory, 'memory.sqlite').read_bytes()) != hashes['memory.sqlite']:
        raise ValueError('SQLite changed during publication')
    return product, json.loads(data['proposal.json']), memory, {n: hashes[n] for n in names}


def _validate_native(memory):
    """Validate the native six-table graph, without reconstructing source facts."""
    records = {}
    try:
        for table, cls in _RECORDS.items():
            rows = [cls(**row) for row in memory[table]]
            records[table] = {row.id: row for row in rows}
            if len(rows) != len(records[table]):
                raise ValueError('Duplicate published native IDs')
    except (TypeError, KeyError) as error:
        raise ValueError('Malformed published native L2 record') from error
    nodes, concepts, episodes = (records[key] for key in ('index_nodes', 'concepts', 'episodes'))
    for edge in records['exploration_edges'].values():
        if edge.source_id not in nodes or edge.target_id not in nodes:
            raise ValueError('Published native exploration reference is missing')
    for row in records['associations'].values():
        if row.concept_id not in concepts or row.episode_id not in episodes:
            raise ValueError('Published native L2 association reference is missing')
    for row in records['hardlinks'].values():
        targets = concepts if row.target_kind == 'concept' else episodes
        if row.abstract_id not in nodes or row.target_id not in targets:
            raise ValueError('Published native hardlink reference is missing')
    for row in nodes.values():
        if row.structure and any(part['node_id'] not in nodes for part in row.structure['participants']):
            raise ValueError('Published native structural participant reference is missing')


def _read_published_block(directory, receipt):
    from .published_l2 import REQUIRED_FILES
    hashes, data = receipt.get('files', {}), {}
    for name in REQUIRED_FILES:
        path = _inside(directory, name)
        if name == 'memory.sqlite':
            value = _file_hash(path)
        else:
            data[name] = path.read_bytes()
            value = _hash(data[name])
        if value != hashes.get(name):
            raise ValueError('Completed receipt hash mismatch: ' + name)
    report = json.loads(data['report.json'])
    if report.get('success') is not True or report.get('memory_published') is not True:
        raise ValueError('Completed block is not published')
    database = _inside(directory, 'memory.sqlite')
    if Path(str(database) + '-wal').exists() and Path(str(database) + '-wal').stat().st_size:
        raise ValueError('Published L2 has unbound live SQLite WAL contents')
    before = database.stat()
    memory = _export(database)
    after = database.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError('Published L2 SQLite changed during reading')
    _validate_native(memory)
    product = json.loads(data['product.json'])
    if (not isinstance(product, dict) or not isinstance(product.get('source'), dict)
            or not isinstance(product.get('inventory'), list) or not isinstance(product.get('citations'), dict)):
        raise ValueError('Published L2 product metadata/citations are malformed')
    # memory.sqlite is authoritative; product's duplicate graph is not replayed.
    product = {key: product[key] for key in ('source', 'inventory', 'citations')}
    if any(not isinstance(row, dict) or not isinstance(row.get('id'), str) for row in product['inventory']):
        raise ValueError('Published L2 inventory IDs are malformed')
    for key, references in product['citations'].items():
        if not isinstance(key, str) or not isinstance(references, list) or any(not isinstance(row, dict) for row in references):
            raise ValueError('Published L2 citation mapping is malformed')
    for table in ('concepts', 'episodes'):
        if any(not product['citations'].get(row['id']) for row in memory[table]):
            raise ValueError('Published L2 evidence target lacks its existing citations')
    proposal = json.loads(data['proposal.json'])
    if (not isinstance(proposal, dict) or not isinstance(proposal.get('concepts'), list)
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
                   or not isinstance(row.get('name'), str) or not isinstance(row.get('kind'), str)
                   for row in proposal['concepts'])):
        raise ValueError('Published L2 Concept classifications are malformed')
    return product, proposal, memory, {name: hashes[name] for name in REQUIRED_FILES}


def _remap(block, memory):
    result = {'format_version': 1}
    for table in TABLES:
        result[table] = []
        for original in memory[table]:
            row = dict(original)
            row['id'] = _global(block, row['id'])
            endpoints = {'exploration_edges': ('source_id', 'target_id'),
                         'associations': ('concept_id', 'episode_id'),
                         'hardlinks': ('abstract_id', 'target_id')}.get(table, ())
            for key in endpoints:
                row[key] = _global(block, row[key])
            if table == 'index_nodes':
                node = IndexNode(**original)
                if node.structure is not None:
                    structure = node.structure
                    row = asdict(IndexNode.structured(row['id'], node.label, node.kind,
                        participants=[{**part, 'node_id': _global(block, part['node_id'])}
                                      for part in structure['participants']],
                        direction=structure['direction'], description=structure['description'],
                        scope=node.scope, source=node.source))
            result[table].append(row)
    return result


def _concept_map(product, proposal, memory):
    namespace = product['source']['tei_sha256']
    native = {row['id'] for row in memory['concepts']}
    inventory = {}
    for row in product['inventory']:
        if row.get('output_kind') == 'concept':
            if row['model_id'] in inventory:
                raise ValueError('Duplicate proposal concept mapping')
            inventory[row['model_id']] = row['id']
    mapping = {}
    for concept in proposal['concepts']:
        local = concept['id']
        expected = str(uuid5(NAMESPACE_URL, json.dumps(['tei-memory-v1', namespace, 'concept', local])))
        if local in mapping or inventory.get(local) != expected or expected not in native:
            raise ValueError('Proposal concept does not map to a native concept')
        mapping[local] = expected
    if set(mapping.values()) != native or set(inventory) != set(mapping):
        raise ValueError('Incomplete proposal concept mapping')
    return mapping


def _rename_new(stage, output):
    # Linux RENAME_NOREPLACE prevents overwriting even an empty racing output.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, bytes(stage), -100, bytes(output), 1):
        error = ctypes.get_errno()
        raise OSError(error, 'Cannot publish release', str(output))


def publish_workflow(workflow, output, *, build_l1=False, main_review=None, main_extraction=None,
                     automatic_relations=False, relations=(),
                     preparation_fingerprint=None, on_stage=None, require_complete=False,
                     action_workers=1, expected_source_state_sha256=None, validation_profile="published_l2",
                     packet_profile=None, empty_l1=False):
    """Publish one state.json snapshot, failing closed on any completed block.

    Excluded receipts are counted, never repaired. Partial is false only for a
    completed workflow with all declared blocks published. Source databases are
    opened mode=ro, never via MemoryStore. Existing output is never replaced.
    """
    from .published_l2 import validation_profile as checked_profile, published_l2_preflight, check_version_bindings
    checked_profile(validation_profile)
    if packet_profile is None:
        packet_profile = 'published_l2_facts' if validation_profile == 'published_l2' else 'source_grounded'
    if packet_profile not in {'source_grounded', 'published_l2_facts'}:
        raise ValueError('Unknown L1 packet_profile')
    workflow = Path(workflow).expanduser().resolve()
    if expected_source_state_sha256 is not None and (not require_complete
            or not isinstance(expected_source_state_sha256, str)
            or len(expected_source_state_sha256) != 64
            or any(value not in '0123456789abcdef' for value in expected_source_state_sha256)):
        raise ValueError('A preparation source-state SHA requires complete publication')
    if type(action_workers) is not int or not 1 <= action_workers <= 128:
        raise ValueError('action_workers must be an integer from 1 to 128')
    output = Path(output).expanduser().absolute()
    if output.is_symlink() or output.exists():
        raise FileExistsError(output)
    output = output.resolve()
    if output.is_relative_to(workflow) or workflow.is_relative_to(output):
        raise ValueError('Release must be outside workflow')
    model_artifacts = [Path(model.artifact_root).expanduser().resolve()
                       for model in (main_review, main_extraction)
                       if getattr(model, 'artifact_root', None) is not None]
    for model_root in model_artifacts:
        if (model_root == workflow or model_root.is_relative_to(workflow)
                or model_root == output or model_root.is_relative_to(output)):
            raise ValueError('Model artifacts must be outside workflow and release')
    if not output.parent.is_dir():
        raise ValueError('Release parent must exist')
    snapshot = (workflow / 'state.json').read_bytes()
    source_state_sha256 = _hash(snapshot)
    if expected_source_state_sha256 is not None and source_state_sha256 != expected_source_state_sha256:
        raise ValueError('Extraction workflow state SHA differs from preparation fingerprint')
    def check_source_state():
        if _file_hash(workflow / 'state.json') != source_state_sha256:
            raise ValueError('Extraction workflow state changed during publication')
    state = json.loads(snapshot)
    verified_empty, basic = [], None
    if require_complete:
        if validation_profile == 'source_replay':
            from .workflow import _extraction_complete
            verified_empty = _extraction_complete(workflow, state)
        else:
            basic = published_l2_preflight(workflow, state)
            verified_empty = basic['empty_source_blocks']
        check_source_state()
    blocks = state['blocks']
    excluded = Counter(r['status'] for r in blocks.values() if r['status'] != 'completed')
    total = state.get('total')
    if total is not None and (type(total) is not int or total < len(blocks)):
        raise ValueError('Invalid workflow total')
    if type(empty_l1) is not bool or (empty_l1 and build_l1):
        raise ValueError('Empty L1 publication and exhaustive L1 construction are mutually exclusive')
    rebuild_l1 = bool(empty_l1 or (build_l1 and automatic_relations))
    stage = Path(tempfile.mkdtemp(prefix='.' + output.name + '.stage-', dir=output.parent))
    try:
        if on_stage is not None:
            on_stage('l2_import')
        proposals, mappings, included, source_checks = [], {}, [], []
        with MemoryStore(stage / 'memory.sqlite') as store, closing(sqlite3.connect(stage / 'catalog.sqlite')) as catalog:
            catalog.execute('PRAGMA foreign_keys=ON')
            catalog.executescript('''
                PRAGMA user_version=1;
                CREATE TABLE blocks(block TEXT PRIMARY KEY, metadata_json TEXT NOT NULL, hashes_json TEXT NOT NULL);
                CREATE TABLE row_ids(block TEXT REFERENCES blocks(block), table_name TEXT NOT NULL,
                    original_id TEXT NOT NULL, global_id TEXT NOT NULL,
                    PRIMARY KEY(block,table_name,original_id), UNIQUE(table_name,global_id));
                CREATE TABLE concepts(id TEXT PRIMARY KEY, block TEXT REFERENCES blocks(block),
                    proposal_id TEXT NOT NULL, native_id TEXT NOT NULL, UNIQUE(block,proposal_id));
                CREATE TABLE entities(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    first_block TEXT NOT NULL, first_concept TEXT NOT NULL);
                CREATE TABLE names(name TEXT PRIMARY KEY, entity_id INTEGER REFERENCES entities(id));
                CREATE TABLE entity_members(concept_id TEXT PRIMARY KEY REFERENCES concepts(id),
                    entity_id INTEGER REFERENCES entities(id));
            ''')
            if rebuild_l1:
                catalog.executescript('''
                    CREATE TABLE source_l1_rows(block TEXT REFERENCES blocks(block),
                        table_name TEXT NOT NULL, original_id TEXT NOT NULL, source_json TEXT NOT NULL,
                        PRIMARY KEY(block,table_name,original_id));
                    PRAGMA user_version=2;
                ''')
            for block, receipt in sorted(blocks.items()):
                if receipt['status'] != 'completed':
                    continue
                if 'legacy_path' in receipt:
                    directory = Path(receipt['legacy_path']).expanduser().resolve()
                else:
                    directory = _inside(workflow, receipt['output'])
                if directory == output or directory.is_relative_to(output) or output.is_relative_to(directory):
                    raise ValueError('Release overlaps product directory')
                for model_root in model_artifacts:
                    if model_root == directory or model_root.is_relative_to(directory):
                        raise ValueError('Model artifacts must be outside original product directories')
                product, proposal, memory, hashes = _read_block(directory, receipt, validation_profile=validation_profile)
                source_checks.append((directory, hashes))
                mappings[block] = _concept_map(product, proposal, memory)
                metadata = {k: product[k] for k in ('source', 'inventory', 'citations')}
                catalog.execute('INSERT INTO blocks VALUES(?,?,?)', (block, _json(metadata), _json(hashes)))
                imported = _remap(block, memory)
                if rebuild_l1:
                    for table in ('index_nodes', 'exploration_edges', 'hardlinks'):
                        imported[table] = []
                        catalog.executemany('INSERT INTO source_l1_rows VALUES(?,?,?,?)',
                            [(block, table, row['id'], _json(row)) for row in memory[table]])
                store.import_document(imported)
                for table in TABLES:
                    if rebuild_l1 and table in ('index_nodes', 'exploration_edges', 'hardlinks'):
                        continue
                    catalog.executemany('INSERT INTO row_ids VALUES(?,?,?,?)',
                        [(block, table, r['id'], _global(block, r['id'])) for r in memory[table]])
                catalog.executemany('INSERT INTO concepts VALUES(?,?,?,?)',
                    [(_global(block, native), block, local, native) for local, native in mappings[block].items()])
                # Person grouping reads only these unchanged source Concepts;
                # do not retain every chapter's stages and source prose until
                # all blocks finish. Definitions and matching remain exact.
                proposals.append((block, {'concepts': [row for row in proposal['concepts']
                                                     if row['kind'] == 'person']}))
                included.append(block)
            people, members = register_people(proposals)
            for identifier, person in people.items():
                catalog.execute('INSERT INTO entities VALUES(?,?,?,?)',
                    (identifier, person['name'], person['first_block'], person['first_concept']))
                catalog.executemany('INSERT INTO names VALUES(?,?)', [(term, identifier) for term in person['terms']])
            catalog.executemany('INSERT INTO entity_members VALUES(?,?)',
                [(_global(m['block'], mappings[m['block']][m['concept']]), m['entity_id']) for m in members])
            if catalog.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Catalog foreign key failure')
            catalog.commit()
            l1_audit = None
            if build_l1:
                from .index_build import build_index_plan
                if on_stage is not None:
                    on_stage('l1_index')
                build_options = dict(catalog=catalog, main_review=main_review, relations=relations,
                                     action_workers=action_workers, packet_profile=packet_profile)
                if automatic_relations:
                    build_options.update(main_extraction=main_extraction, automatic=True)
                check_source_state()
                if basic is not None:
                    check_version_bindings(basic['version_bindings'])
                plan = build_index_plan(store, **build_options)
                check_source_state()
                plan.apply(store)
                l1_audit = plan.audit
            counts = store.statistics()
        if on_stage is not None:
            on_stage('release_validation')
        with closing(sqlite3.connect((stage / 'memory.sqlite').resolve().as_uri() + '?mode=ro', uri=True)) as db:
            _check_sqlite(db)
        manifest = {'release_version': 1, 'catalog_version': 2 if rebuild_l1 else 1,
            'l1_materialization': ('empty_for_answer_growth' if empty_l1 else
                'rebuilt_from_l2_and_verified_annotations' if rebuild_l1 else 'preserved_source_index'),
            'state_sha256': _hash(snapshot),
            'workflow_status': state.get('status'),
            'source_validation': {'profile': 'published_l2_basic_v1' if validation_profile == 'published_l2' else 'source_replay_v1',
                                  'original_xml_revalidated': validation_profile == 'source_replay' and require_complete,
                                  'authoritative_graph': 'memory.sqlite'},
            'l1_model_input': ({'packet_profile': packet_profile,
                                'original_source_text_sent': packet_profile == 'source_grounded'}
                               if build_l1 else None),
            'partial': (not require_complete and (state.get('status') != 'completed' or total != len(included))),
            'coverage': {'total': total, 'published': len(included), 'included_blocks': included,
                         'excluded_statuses': dict(excluded),
                         'unrecorded': None if total is None else total - len(blocks)},
            'counts': counts, 'entities': len(people), 'entity_members': len(members),
            'files': {name: _file_hash(stage / name) for name in ('memory.sqlite', 'catalog.sqlite')}}
        if l1_audit is not None:
            manifest['l1_index'] = l1_audit
        if require_complete:
            manifest['coverage']['empty_source_blocks'] = verified_empty
            manifest['coverage']['scope'] = state.get('profile')
            if state.get('profile') == 'sennmem-verified-selection-v1':
                manifest['coverage']['selected_ids'] = state['selected_ids']
                manifest['coverage']['whole_corpus_complete'] = False
            elif state.get('profile') == 'sennmem-verified-corpus-recovery-v1':
                # _extraction_complete above verified every original cache
                # identity and every replacement against the complete plan.
                manifest['coverage']['whole_corpus_complete'] = basic['whole_corpus_complete'] if basic is not None else True
        if basic is not None:
            manifest['source_validation']['input_version_bindings'] = basic['version_bindings']
        if preparation_fingerprint is not None:
            manifest['preparation_fingerprint'] = preparation_fingerprint
        check_source_state()
        if require_complete and validation_profile == 'source_replay':
            if _extraction_complete(workflow, state) != verified_empty:
                raise ValueError('Empty-source coverage changed during publication')
            check_source_state()
        if basic is not None:
            check_version_bindings(basic['version_bindings'])
        for directory, hashes in source_checks:
            if any(_file_hash(_inside(directory, name)) != expected for name, expected in hashes.items()):
                raise ValueError('Original product changed during publication')
        check_source_state()
        (stage / 'manifest.json').write_text(_json(manifest) + '\n', encoding='utf-8')
        for path in stage.iterdir():
            path.chmod(0o444)
        stage.chmod(0o555)
        _rename_new(stage, output)
        if on_stage is not None:
            on_stage('completed')
        return manifest
    except BaseException:
        if stage.exists():
            stage.chmod(0o700)
            shutil.rmtree(stage)
        raise
