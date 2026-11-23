"""Small filesystem/authorization boundary cases; no models or source imports."""
from dataclasses import replace
import os

import pytest

from packages.plugins.memory.src.sennmem.domains import KnowledgeBase, MemoryDomains, MemoryPrincipal


def _file(path, content=b'fixture database identity only'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _layout(tmp_path, *, readers=('*',), default=True):
    return MemoryDomains(
        user_database_dir=tmp_path / 'users',
        common_database_path=tmp_path / 'common.sqlite',
        knowledge_bases=(KnowledgeBase('story', tmp_path / 'story.sqlite',
                                      readers=readers, default=default),))


def _selected(layout, principal, key):
    return next(binding for binding in layout.select(principal) if binding.key == key)


@pytest.mark.parametrize('platform', ('../telegram', '/discord', 'slack/team', '', 'x\0y'))
def test_platform_cannot_be_a_storage_path(platform):
    with pytest.raises(ValueError):
        MemoryPrincipal(platform, 'alice')


@pytest.mark.parametrize('native_id', ('../bob', '/absolute/bob', 'a/b', 'a\\b', '名字', 'a:b'))
def test_native_user_identifier_is_opaque_and_cannot_escape_storage(tmp_path, native_id):
    principal = MemoryPrincipal('test', native_id)
    layout = _layout(tmp_path)
    binding = _selected(layout, principal, 'user')
    assert binding.owner_key == principal.key
    assert binding.path == tmp_path / 'users' / principal.platform / principal.storage_key / 'memory.sqlite'
    assert binding.path.parent.parent == tmp_path / 'users' / 'test'
    assert layout.pin(binding) == binding.path.resolve()


def test_same_native_user_id_on_distinct_platforms_has_distinct_private_storage(tmp_path):
    layout = _layout(tmp_path)
    alice = MemoryPrincipal('telegram', '123')
    other = MemoryPrincipal('discord', '123')
    first = _selected(layout, alice, 'user')
    second = _selected(layout, other, 'user')
    assert first.path != second.path
    assert first.owner_key != second.owner_key
    assert first.state_namespace != second.state_namespace


def test_same_slack_user_id_in_distinct_workspaces_has_distinct_private_storage(tmp_path):
    layout = _layout(tmp_path)
    first = _selected(layout, MemoryPrincipal('slack', 'workspace-a:U123'), 'user')
    second = _selected(layout, MemoryPrincipal('slack', 'workspace-b:U123'), 'user')
    assert first.path != second.path
    assert first.owner_key != second.owner_key
    assert first.state_namespace != second.state_namespace


@pytest.mark.parametrize('identifier', ('../story', '/story', '', 'a/b', 'a\\b', 'a\0b'))
def test_knowledge_identifier_cannot_be_a_path(tmp_path, identifier):
    with pytest.raises(ValueError):
        KnowledgeBase(identifier, tmp_path / 'story.sqlite')


def test_restricted_knowledge_is_not_in_an_unauthorized_users_default_selection(tmp_path):
    alice = MemoryPrincipal('test', 'alice')
    bob = MemoryPrincipal('test', 'bob')
    layout = _layout(tmp_path, readers=(alice.key,))
    assert 'knowledge:story' in {binding.key for binding in layout.select(alice)}
    assert 'knowledge:story' not in {binding.key for binding in layout.select(bob)}
    assert {binding.key for binding in layout.select(bob)} == {'public', 'user'}


def test_explicit_unauthorized_knowledge_selection_fails_as_a_whole(tmp_path):
    alice = MemoryPrincipal('test', 'alice')
    bob = MemoryPrincipal('test', 'bob')
    layout = MemoryDomains(tmp_path / 'users', tmp_path / 'common.sqlite', (
        KnowledgeBase('open', tmp_path / 'open.sqlite'),
        KnowledgeBase('secret', tmp_path / 'secret.sqlite', readers=(alice.key,))))
    with pytest.raises((ValueError, PermissionError)):
        layout.select(bob, knowledge_bases=('open', 'secret'))
    with pytest.raises((ValueError, PermissionError)):
        layout.select(bob, knowledge_bases=('open', 'missing'))


def test_no_default_knowledge_does_not_mean_all_knowledge(tmp_path):
    layout = _layout(tmp_path, default=False)
    principal = MemoryPrincipal('test', 'alice')
    assert not any(binding.kind == 'knowledge' for binding in layout.select(principal))
    assert 'knowledge:story' in {binding.key for binding in layout.select(
        principal, knowledge_bases=('story',))}
    assert not layout.select(principal, knowledge_bases=(), include_private=False,
                             include_common=False)


def test_repeated_library_identifiers_cannot_silently_override_a_library(tmp_path):
    with pytest.raises(ValueError):
        MemoryDomains(tmp_path / 'users', tmp_path / 'common.sqlite', (
            KnowledgeBase('story', tmp_path / 'first.sqlite'),
            KnowledgeBase('story', tmp_path / 'second.sqlite')))


def test_replacing_binding_path_does_not_authorize_an_unregistered_database(tmp_path):
    layout = _layout(tmp_path)
    binding = _selected(layout, MemoryPrincipal('test', 'alice'), 'knowledge:story')
    unrelated = _file(tmp_path / 'unregistered.sqlite', b'not an authorized library')
    with pytest.raises(ValueError):
        layout.pin(replace(binding, path=unrelated))


def test_replacing_private_owner_does_not_authorize_another_identity(tmp_path):
    layout = _layout(tmp_path)
    binding = _selected(layout, MemoryPrincipal('test', 'alice'), 'user')
    with pytest.raises(ValueError):
        layout.pin(replace(binding, owner_key=MemoryPrincipal('test', 'bob').key))


@pytest.mark.parametrize('shared_kind', ('common', 'knowledge'))
@pytest.mark.parametrize('link_type', ('symlink', 'hardlink'))
def test_shared_memory_cannot_resolve_into_any_users_private_storage(tmp_path, shared_kind, link_type):
    principal = MemoryPrincipal('test', 'alice')
    private = _file(tmp_path / 'users' / 'test' / principal.storage_key / 'memory.sqlite')
    shared = tmp_path / ('common.sqlite' if shared_kind == 'common' else 'story.sqlite')
    if link_type == 'symlink':
        shared.symlink_to(private)
    else:
        os.link(private, shared)
    with pytest.raises(ValueError):
        layout = _layout(tmp_path)
        layout.pin(_selected(layout, principal, 'public' if shared_kind == 'common' else 'knowledge:story'))


def test_named_knowledge_and_common_cannot_share_an_underlying_file(tmp_path):
    common = _file(tmp_path / 'common.sqlite')
    os.link(common, tmp_path / 'story.sqlite')
    with pytest.raises(ValueError):
        layout = _layout(tmp_path)
        layout.pin(_selected(layout, MemoryPrincipal('test', 'alice'), 'public'))


def test_two_named_knowledge_bases_cannot_alias_the_same_release(tmp_path):
    release = tmp_path / 'release'
    _file(release / 'memory.sqlite')
    _file(release / 'catalog.sqlite', b'catalog')
    _file(release / 'manifest.json', b'{}')
    alias = tmp_path / 'release-alias'
    alias.symlink_to(release, target_is_directory=True)
    with pytest.raises(ValueError):
        layout = MemoryDomains(tmp_path / 'users', tmp_path / 'common.sqlite', (
            KnowledgeBase('first', release), KnowledgeBase('second', alias)))
        layout.pin(next(binding for binding in layout.select(MemoryPrincipal('test', 'alice'))
                        if binding.key == 'knowledge:first'))


@pytest.mark.parametrize('filename', ('memory.sqlite', 'catalog.sqlite'))
def test_release_consumed_files_cannot_link_to_private_data(tmp_path, filename):
    principal = MemoryPrincipal('test', 'alice')
    private = _file(tmp_path / 'users' / 'test' / principal.storage_key / 'memory.sqlite')
    release = tmp_path / 'release'
    release.mkdir()
    for name in ('memory.sqlite', 'catalog.sqlite', 'manifest.json'):
        if name == filename:
            (release / name).symlink_to(private)
        else:
            _file(release / name)
    with pytest.raises(ValueError):
        layout = MemoryDomains(tmp_path / 'users', tmp_path / 'common.sqlite', (
            KnowledgeBase('story', release),))
        layout.pin(_selected(layout, principal, 'knowledge:story'))


def test_distinct_release_directories_cannot_hardlink_consumed_sqlite(tmp_path):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    for release in (first, second):
        _file(release / 'memory.sqlite', b'memory')
        _file(release / 'catalog.sqlite', b'catalog')
        _file(release / 'manifest.json', b'{}')
    (second / 'catalog.sqlite').unlink()
    os.link(first / 'catalog.sqlite', second / 'catalog.sqlite')
    with pytest.raises(ValueError):
        layout = MemoryDomains(tmp_path / 'users', tmp_path / 'common.sqlite', (
            KnowledgeBase('first', first), KnowledgeBase('second', second)))
        layout.pin(_selected(layout, MemoryPrincipal('test', 'alice'), 'knowledge:first'))


@pytest.mark.parametrize('suffix', ('-wal', '-shm', '-journal'))
@pytest.mark.parametrize('link_type', ('symlink', 'hardlink'))
def test_shared_sqlite_sidecars_cannot_alias_private_files(tmp_path, suffix, link_type):
    principal = MemoryPrincipal('test', 'alice')
    private = _file(tmp_path / 'users' / 'test' / principal.storage_key / ('memory.sqlite' + suffix))
    _file(tmp_path / 'story.sqlite')
    sidecar = tmp_path / ('story.sqlite' + suffix)
    if link_type == 'symlink':
        sidecar.symlink_to(private)
    else:
        os.link(private, sidecar)
    with pytest.raises(ValueError):
        layout = _layout(tmp_path)
        layout.pin(_selected(layout, principal, 'knowledge:story'))


@pytest.mark.parametrize('suffix', ('-wal', '-shm', '-journal'))
def test_private_sqlite_sidecars_cannot_alias_another_users_files(tmp_path, suffix):
    alice, bob = MemoryPrincipal('test', 'alice'), MemoryPrincipal('test', 'bob')
    layout = _layout(tmp_path)
    first, second = _selected(layout, alice, 'user'), _selected(layout, bob, 'user')
    _file(first.path)
    private = _file(second.path.with_name(second.path.name + suffix))
    first.path.with_name(first.path.name + suffix).symlink_to(private)
    with pytest.raises(ValueError):
        layout.pin(first)


@pytest.mark.parametrize('link_type', ('leaf', 'parent', 'hardlink'))
def test_alice_private_storage_cannot_alias_bobs_storage(tmp_path, link_type):
    alice, bob = MemoryPrincipal('test', 'alice'), MemoryPrincipal('test', 'bob')
    layout = _layout(tmp_path)
    alice_binding, bob_binding = _selected(layout, alice, 'user'), _selected(layout, bob, 'user')
    _file(bob_binding.path, b'Bob secret')
    alice_binding.path.parent.parent.mkdir(parents=True, exist_ok=True)
    if link_type == 'parent':
        alice_binding.path.parent.symlink_to(bob_binding.path.parent, target_is_directory=True)
    else:
        alice_binding.path.parent.mkdir()
        if link_type == 'leaf':
            alice_binding.path.symlink_to(bob_binding.path)
        else:
            os.link(bob_binding.path, alice_binding.path)
    with pytest.raises(ValueError):
        layout.pin(alice_binding)


def test_pointer_rechecked_after_it_switches_from_shared_to_private(tmp_path):
    principal = MemoryPrincipal('test', 'alice')
    original = _file(tmp_path / 'release-v1.sqlite', b'shared')
    pointer = tmp_path / 'story.sqlite'
    pointer.symlink_to(original)
    layout = _layout(tmp_path)
    binding = _selected(layout, principal, 'knowledge:story')
    assert layout.pin(binding) == original
    private = _file(tmp_path / 'users' / 'test' / principal.storage_key / 'memory.sqlite')
    pointer.unlink()
    pointer.symlink_to(private)
    with pytest.raises(ValueError):
        layout.pin(binding)
