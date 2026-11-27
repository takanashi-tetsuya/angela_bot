"""Publication exercises real SQLite stores and materialization, without transport."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from packages.plugins.memory.src.scenario_tei.render import render_group
from packages.plugins.memory.src.sennmem.publication import publish_workflow as _publish_workflow


def publish_workflow(*args, **kwargs):
    """Historical source-replay assertions explicitly choose that audit mode."""
    kwargs.setdefault("validation_profile", "source_replay")
    return _publish_workflow(*args, **kwargs)

from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.tei_memory.extraction import materialize
from packages.plugins.memory.src.tei_memory.source import read_tei


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def refresh(directory, receipt):
    receipt['files'] = {p.name: digest(p) for p in directory.iterdir() if p.is_file()}


def fixture_block(directory, name='Alice', aliases=None):
    directory.mkdir(parents=True)
    row = {'GroupId': 61, 'SelectionGroup': 0, 'BGMId': 0, 'Transition': 0,
           'BGName': 0, 'BGEffect': 0, 'ScriptKr': '기록', 'TextEn': 'Alice meets Bob and Carol.',
           'TextJp': 'アリスはボブと会う。', 'TextTh': 'ข้อความ', 'TextTw': '原文',
           'VoiceId': 0, 'TeenMode': False}
    annotation = {'index': 0, 'kind': 'narration', 'speaker': '', 'text_ko': '기록',
                  'commands': [], 'selection_group': 0}
    source = directory / 'input.xml'
    source.write_bytes(render_group([row], [annotation], source_sha256='c' * 64))
    document = read_tei(source)
    proposal = {'concepts': [{'id': 'local:person', 'name': name, 'aliases': aliases or [],
        'kind': 'person', 'description': 'A person.', 'evidence': [{'record': 0, 'language': 'en'}]}],
        'stages': [{'id': 'e1', 'start_record': 0, 'end_record': 0, 'title': 'Meeting',
                    'action': 'Meet', 'summary': 'Alice meets Bob.', 'version_notes': []}]}
    product = materialize(proposal, document)
    memory = product['memory']
    indices = memory['index_nodes']
    memory['exploration_edges'].append({'id': 'edge:same', 'source_id': indices[0]['id'],
        'target_id': indices[-1]['id'], 'relation': 'Who', 'weight': 0.37,
        'confidence': 0.62, 'source': 'unchanged prose source', 'status': 'belief'})
    memory['associations'][0].update(weight=0.28, confidence=0.81, status='inferred')
    with MemoryStore(directory / 'memory.sqlite') as store:
        store.import_document(memory)
        persisted = store.export_document()
    write_json(directory / 'product.json', product)
    write_json(directory / 'proposal.json', proposal)
    write_json(directory / 'persisted_memory.json', persisted)
    write_json(directory / 'report.json', {'success': True, 'memory_published': True})
    receipt = {'status': 'completed'}
    refresh(directory, receipt)
    return receipt, product


@pytest.fixture
def workflow(tmp_path):
    root = tmp_path / 'workflow'
    root.mkdir()
    receipt, product = fixture_block(root / 'block')
    receipt['output'] = 'block'
    state = {'status': 'running', 'total': 3, 'configuration': {'api_key': 'NEVER-COPY-THIS'},
             'blocks': {'a:b': receipt, 'pending': {'status': 'pending'}}}
    write_json(root / 'state.json', state)
    return root, state, product


def connect(path):
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def test_cross_block_mapping_fields_entities_and_manifest(workflow, tmp_path):
    root, state, first = workflow
    receipt, second = fixture_block(tmp_path / 'legacy', name='Bob', aliases=['Alice'])
    receipt['legacy_path'] = str(tmp_path / 'legacy')
    state['blocks']['a'] = receipt
    state['blocks']['pending']['status'] = 'failed'
    state['total'] = 4
    write_json(root / 'state.json', state)
    before = {p: digest(p) for p in tmp_path.rglob('*') if p.is_file()}
    output = tmp_path / 'release'
    manifest = publish_workflow(root, output)
    assert manifest['partial'] is True
    assert manifest['coverage'] == {'total': 4, 'published': 2, 'included_blocks': ['a', 'a:b'],
        'excluded_statuses': {'failed': 1}, 'unrecorded': 1}
    assert manifest['entities'] == 1
    assert manifest['entity_members'] == 2
    assert manifest['release_version'] == 1
    assert manifest == json.loads((output / 'manifest.json').read_text())
    assert {p.name for p in output.iterdir()} == {'memory.sqlite', 'catalog.sqlite', 'manifest.json'}
    assert all(digest(p) == sha for p, sha in before.items())
    assert all(digest(output / n) == h for n, h in manifest['files'].items())
    assert not any('NEVER-COPY-THIS' in p.read_bytes().decode('utf-8', errors='ignore') for p in output.iterdir())
    with connect(output / 'catalog.sqlite') as catalog, connect(output / 'memory.sqlite') as memory:
        rows = catalog.execute('SELECT * FROM row_ids').fetchall()
        mapping = {(r['block'], r['table_name'], r['original_id']): r['global_id'] for r in rows}
        assert len(rows) == sum(manifest['counts'].values())
        for block, product in [('a:b', first), ('a', second)]:
            for table, originals in product['memory'].items():
                if table == 'format_version':
                    continue
                for original in originals:
                    expected = dict(original)
                    expected['id'] = mapping[block, table, original['id']]
                    targets = {'exploration_edges': {'source_id': 'index_nodes', 'target_id': 'index_nodes'},
                               'associations': {'concept_id': 'concepts', 'episode_id': 'episodes'},
                               'hardlinks': {'abstract_id': 'index_nodes',
                                             'target_id': 'concepts' if original.get('target_kind') == 'concept' else 'episodes'}}
                    for field, target in targets.get(table, {}).items():
                        expected[field] = mapping[block, target, original[field]]
                    actual = dict(memory.execute(f'SELECT * FROM {table} WHERE id=?', (expected['id'],)).fetchone())
                    assert actual == expected
        assert len(set(r['global_id'] for r in rows)) == len(rows)
        assert catalog.execute('SELECT count(*) FROM names').fetchone()[0] == 2
        for member in catalog.execute('SELECT * FROM entity_members'):
            assert memory.execute('SELECT 1 FROM concepts WHERE id=?', (member['concept_id'],)).fetchone()
        assert catalog.execute('PRAGMA foreign_key_check').fetchall() == []
        assert memory.execute('PRAGMA foreign_key_check').fetchall() == []
        assert {r[0] for r in memory.execute("SELECT name FROM sqlite_master WHERE type='table'")} == set(manifest['counts'])
        metadata = json.loads(catalog.execute('SELECT metadata_json FROM blocks WHERE block=?', ('a:b',)).fetchone()[0])
        assert metadata == {k: first[k] for k in ('source', 'inventory', 'citations')}
    assert (output.stat().st_mode & 0o222) == 0
    with pytest.raises(FileExistsError):
        publish_workflow(root, output)


@pytest.mark.parametrize('filename', ['product.json', 'persisted_memory.json', 'proposal.json', 'memory.sqlite', 'report.json'])
def test_rejects_modified_hash_and_cleans_stage(workflow, tmp_path, filename):
    root, _, _ = workflow
    with (root / 'block' / filename).open('ab') as stream:
        stream.write(b' ')
    with pytest.raises(ValueError, match='hash mismatch'):
        publish_workflow(root, tmp_path / 'release')
    assert not (tmp_path / 'release').exists()
    assert not list(tmp_path.glob('.release.stage-*'))


@pytest.mark.parametrize('change', ['persisted', 'product', 'report', 'mapping', 'fk', 'integrity', 'missing_hash'])
def test_rejects_invalid_completed_block_even_with_refreshed_hashes(workflow, tmp_path, change):
    root, state, product = workflow
    directory = root / 'block'
    if change == 'persisted':
        value = deepcopy(product['memory'])
        value['concepts'][0]['name'] = 'wrong'
        write_json(directory / 'persisted_memory.json', value)
    elif change == 'product':
        product['memory']['episodes'][0]['summary'] = 'wrong'
        write_json(directory / 'product.json', product)
    elif change == 'report':
        write_json(directory / 'report.json', {'success': True, 'memory_published': False})
    elif change == 'mapping':
        product['inventory'][0]['model_id'] = 'wrong'
        write_json(directory / 'product.json', product)
    elif change == 'fk':
        with sqlite3.connect(directory / 'memory.sqlite') as db:
            db.execute("UPDATE associations SET concept_id='missing'")
    elif change == 'integrity':
        (directory / 'memory.sqlite').write_bytes(b'not sqlite')
    refresh(directory, state['blocks']['a:b'])
    if change == 'missing_hash':
        del state['blocks']['a:b']['files']['proposal.json']
    write_json(root / 'state.json', state)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        publish_workflow(root, tmp_path / 'release')
    assert not (tmp_path / 'release').exists()
    assert not list(tmp_path.glob('.release.stage-*'))


def test_containment_symlink_and_noncompleted_receipts(workflow, tmp_path):
    root, state, _ = workflow
    receipt = state['blocks']['a:b']
    receipt['output'] = '../other'
    write_json(root / 'state.json', state)
    with pytest.raises(ValueError, match='escapes'):
        publish_workflow(root, tmp_path / 'release')
    receipt['output'] = 'escape'
    (root / 'escape').symlink_to(tmp_path)
    write_json(root / 'state.json', state)
    with pytest.raises(ValueError, match='escapes'):
        publish_workflow(root, tmp_path / 'release')
    receipt['status'] = 'running'
    state['blocks']['pending'] = {'status': 'skipped'}
    write_json(root / 'state.json', state)
    manifest = publish_workflow(root, tmp_path / 'release')
    assert manifest['coverage']['published'] == 0
    assert manifest['partial']
    assert manifest['coverage']['excluded_statuses'] == {'running': 1, 'skipped': 1}


def test_complete_release_and_collision_safe_delimiters(workflow, tmp_path):
    root, state, _ = workflow
    state['status'] = 'completed'
    state['total'] = 1
    del state['blocks']['pending']
    state['blocks']['["b", "x"]'] = state['blocks'].pop('a:b')
    write_json(root / 'state.json', state)
    manifest = publish_workflow(root, tmp_path / 'release')
    assert manifest['partial'] is False
    with connect(tmp_path / 'release' / 'catalog.sqlite') as db:
        for r in db.execute('SELECT * FROM row_ids'):
            assert json.loads(r['global_id']) == [r['block'], r['original_id']]


def test_no_overwrite_racing_empty_directory(tmp_path):
    from packages.plugins.memory.src.sennmem.publication import _rename_new
    stage, output = tmp_path / 'stage', tmp_path / 'release'
    stage.mkdir()
    output.mkdir()
    with pytest.raises(FileExistsError):
        _rename_new(stage, output)
    assert stage.is_dir() and output.is_dir()


def test_reject_product_file_symlink_escape(workflow, tmp_path):
    root, _, _ = workflow
    path = root / 'block' / 'proposal.json'
    outside = tmp_path / 'proposal.json'
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(ValueError, match='escapes'):
        publish_workflow(root, tmp_path / 'release')


def test_output_must_be_new_and_outside_workflow(workflow, tmp_path):
    root, _, _ = workflow
    with pytest.raises(ValueError, match='outside'):
        publish_workflow(root, root / 'release')
    (tmp_path / 'existing').mkdir()
    (tmp_path / 'link').symlink_to(tmp_path / 'existing')
    with pytest.raises(FileExistsError):
        publish_workflow(root, tmp_path / 'link')


def test_exact_transitive_person_groups_keep_all_concepts(workflow, tmp_path):
    root, state, _ = workflow
    for block, name, aliases in [('b', 'Bob', []), ('c', 'Carol', ['Bob', 'Alice']),
                                  ('d', 'alice', [])]:
        receipt, _ = fixture_block(root / block, name=name, aliases=aliases)
        receipt['output'] = block
        state['blocks'][block] = receipt
    state['total'] = len(state['blocks'])
    write_json(root / 'state.json', state)
    manifest = publish_workflow(root, tmp_path / 'release')
    assert manifest['entities'] == 2
    assert manifest['entity_members'] == manifest['counts']['concepts'] == 4
    with connect(tmp_path / 'release' / 'catalog.sqlite') as db:
        names = dict(db.execute('SELECT name, entity_id FROM names'))
        assert names['Alice'] == names['Bob'] == names['Carol']
        assert names['alice'] != names['Alice']
        assert db.execute('SELECT name FROM entities WHERE id=?', (names['Alice'],)).fetchone()[0] == 'Alice'
        assert db.execute('SELECT count(*) FROM concepts').fetchone()[0] == 4


def test_late_failure_removes_partial_staging_only(workflow, tmp_path):
    root, state, _ = workflow
    state['blocks']['z:last'] = deepcopy(state['blocks']['a:b'])
    state['blocks']['z:last']['files']['proposal.json'] = '0' * 64
    write_json(root / 'state.json', state)
    unrelated = tmp_path / '.release.stage-unrelated'
    unrelated.mkdir()
    (unrelated / 'keep').write_text('keep')
    with pytest.raises(ValueError, match='hash mismatch'):
        publish_workflow(root, tmp_path / 'release')
    assert not (tmp_path / 'release').exists()
    assert list(tmp_path.glob('.release.stage-*')) == [unrelated]
    assert (unrelated / 'keep').read_text() == 'keep'


def test_hardlink_target_failure_is_not_hidden_by_json_sqlite_equality(workflow, tmp_path):
    root, state, product = workflow
    directory = root / 'block'
    with sqlite3.connect(directory / 'memory.sqlite') as db:
        db.execute('DROP TRIGGER hardlink_target_update')
        db.execute("UPDATE hardlinks SET target_id='missing'")
    product['memory']['hardlinks'] = [dict(row, target_id='missing') for row in product['memory']['hardlinks']]
    write_json(directory / 'product.json', product)
    write_json(directory / 'persisted_memory.json', product['memory'])
    refresh(directory, state['blocks']['a:b'])
    write_json(root / 'state.json', state)
    with pytest.raises(ValueError, match='target does not exist'):
        publish_workflow(root, tmp_path / 'release')
    assert not (tmp_path / 'release').exists()


@pytest.mark.usefixtures("bge_m3")
def test_prepare_pq16_and_install_native_release(workflow, tmp_path, monkeypatch, capsys):
    from packages.plugins.memory.src.sennmem.cli import main

    root, _, _ = workflow
    published = tmp_path / "published"
    publish_workflow(root, published)
    installed = tmp_path / "installed"
    main(["install-snapshot", "--source", str(published), "--target", str(installed)])
    assert json.loads(capsys.readouterr().out)["format"] == "release"
    cache = tmp_path / "pq-cache"
    monkeypatch.setenv("SENNMEM_PQ16_CACHE", str(cache))
    main(["prepare-pq16", "--release", str(installed)])
    result = json.loads(capsys.readouterr().out)
    assert result["nodes"] > 0
    assert result["model"] == "BAAI/bge-m3"
    assert result["dimensions"] == 1024 and result["code_bytes"] == 16
    indexes = list(cache.glob("*.npz"))
    assert len(indexes) == 1
    index_time = indexes[0].stat().st_mtime_ns
    before = {file.name: digest(file) for file in installed.iterdir()}

    output = tmp_path / "report.json"
    query = ["query", "--db", str(installed), "--question", "Who did Alice meet?",
             "--output", str(output), "--top-k", "1", "--max-expansions", "1"]
    main(query)
    summary = json.loads(capsys.readouterr().out)
    report = json.loads(output.read_text())
    assert summary["episodes"] == [report["evidence"][0]["episode_id"]]
    assert len(report["evidence"]) == 1
    assert report["trace"]["seed_selection"]["selection"] == "pq16"
    assert report["trace"]["seed_selection"]["index_scan_complete"]
    assert len(report["trace"]["seeds"]) == 1
    assert report["trace"]["exploration"]["expansions"] == 1
    assert report["snapshot_version"] == result["snapshot"]
    assert list(cache.glob("*.npz")) == indexes
    assert indexes[0].stat().st_mtime_ns == index_time

    main([*query, "--scope", "absent scope"])
    assert json.loads(capsys.readouterr().out)["episodes"] == []
    main(["stats", "--db", str(installed)])
    assert json.loads(capsys.readouterr().out)["records"]["index_nodes"] == result["nodes"]
    assert {file.name: digest(file) for file in installed.iterdir()} == before


@pytest.mark.usefixtures("bge_m3")
def test_committed_overlay_reuses_published_codes_and_scope_never_reads_base(workflow, tmp_path, monkeypatch):
    from contextlib import closing
    from packages.plugins.memory.src.sennmem import pq16
    from packages.plugins.memory.src.sennmem.application import MemoryApplication, RecallRequest
    from packages.plugins.memory.src.sennmem.maintenance import NavigationRepository

    release = tmp_path / "release"
    publish_workflow(workflow[0], release)
    cache = tmp_path / "pq-cache"
    monkeypatch.setenv("SENNMEM_PQ16_CACHE", str(cache))
    encoder, version = pq16.encoder()
    calls = []

    class RecordingEncoder:
        def encode(self, texts):
            calls.append(list(texts))
            return encoder.encode(texts)

    monkeypatch.setattr(pq16, "encoder", lambda: (RecordingEncoder(), version))
    pq16.prepare_release(release)
    files = {p.name: p.stat().st_mtime_ns for p in cache.iterdir()}
    repository = NavigationRepository(tmp_path / "navigation.sqlite")
    with closing(MemoryApplication(release, navigation_repository=repository)) as app:
        base = repository.snapshot(app._store, base_version=app.snapshot_version)
        label = "new overlay cue"
        new = {"id": "overlay-only", "kind": "thing", "label": label, "source": "review"}
        add = {"operation": "add", "source_ids": [], "nodes": [new], "edges": [], "hardlinks": [],
               "remove_edge_ids": [], "remove_hardlink_ids": [], "reason": "A reviewed cue"}
        assert repository.publish(base, {"operations": [add], "reason": "Add a cue"},
                                  {"approved": True, "reason": "Test review"}) == 1
        calls.clear()
        result = app.recall(RecallRequest(label))
        assert next(iter(result.trace["seeds"])) == new["id"]
        assert calls == [[label], [label]]
        assert {p.name: p.stat().st_mtime_ns for p in cache.iterdir()} == files

        def forbidden(*args):
            raise AssertionError("A source-scoped request attempted to read the unrestricted PQ index")
        monkeypatch.setattr(pq16, "_overlay_index", forbidden)
        calls.clear()
        scoped = app.recall(RecallRequest("Who met Alice?", allowed_scopes=("a:b",)))
        assert scoped.trace["seeds"] and new["id"] not in scoped.trace["seeds"]
        assert all(label not in batch for batch in calls)
        assert {p.name: p.stat().st_mtime_ns for p in cache.iterdir()} == files
