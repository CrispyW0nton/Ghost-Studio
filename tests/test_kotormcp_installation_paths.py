import asyncio
import json
import struct

import pytest
from kotormcp import state
from kotormcp.adapters import PyKotorRegistryAdapter
from kotormcp.tools import gamedata
from pykotor.resource.formats.erf import ERF, ERFType, write_erf
from pykotor.resource.formats.key import KEY, write_key
from pykotor.resource.formats.twoda import TwoDA, write_2da
from pykotor.resource.type import ResourceType


def write_appearance(root, label):
    override = root / 'Override'
    override.mkdir(parents=True)
    write_key(KEY(), root / 'chitin.key')
    (root / 'swkotor2.exe').touch()
    table = TwoDA(['label'])
    table.add_row('0', {'label': label})
    write_2da(table, override / 'appearance.2da')


def test_explicit_paths_are_isolated_with_the_same_engine_format(tmp_path, monkeypatch):
    registry = PyKotorRegistryAdapter()
    monkeypatch.setattr(state, 'get_default_registry', lambda: registry)
    main_game = tmp_path / 'game'
    ported_game = tmp_path / 'k1game'
    write_appearance(main_game, 'main_campaign')
    write_appearance(ported_game, 'ported_campaign')
    monkeypatch.setenv('K2_PATH', str(main_game))

    def lookup(path=None):
        query = {'game': 'k2', 'table_name': 'appearance', 'row_index': 0}
        if path is not None:
            query['path'] = str(path)
        result = asyncio.run(gamedata.handle_lookup_2da(query))
        return json.loads(result['text'])

    assert lookup(ported_game)['row']['label'] == 'ported_campaign'
    assert lookup()['row']['label'] == 'main_campaign'
    assert lookup(main_game)['row']['label'] == 'main_campaign'
    assert lookup()['row']['label'] == 'main_campaign'
    assert 'Installation directory does not exist' in lookup(tmp_path / 'missing')['error']

    game = registry.resolve('k2')
    previous = registry.load(game, str(ported_game))
    assert registry.load(game, str(ported_game)) is previous
    registry.clear()
    assert registry.load(game, str(ported_game)) is not previous


def lookup_feat(root, game='k2', table_name='feat', **query):
    result = asyncio.run(gamedata.handle_lookup_2da(
        {'game': game, 'path': str(root), 'table_name': table_name, **query}
    ))
    return json.loads(result['text'])


def write_loose_feat(file, label, binary=False):
    file.parent.mkdir(parents=True, exist_ok=True)
    if binary:
        table = TwoDA(['icon'])
        table.add_row('0', {'icon': 'first'})
        table.add_row('1', {'icon': label})
        write_2da(table, file)
    else:
        file.write_text(f'2DA V2.0\n\nicon\n0 first\n1 {label}\n', encoding='ascii')


def test_loose_roots_are_isolated_and_read_fresh(tmp_path, monkeypatch):
    binary = tmp_path / 'ported campaign' / 'Override' / 'feat.2da'
    text = tmp_path / 'other campaign' / 'oVeRrIdE' / 'FEAT.2DA'
    write_loose_feat(binary, 'binary_icon', binary=True)
    write_loose_feat(text, 'text_icon')
    monkeypatch.setenv('K2_PATH', str(binary.parents[1]))

    for game in ('k1', 'k2'):
        assert lookup_feat(binary.parents[1], game, row_index=1)['row']['icon'] == 'binary_icon'
        assert lookup_feat(text.parents[1], game, row_index=1)['row']['icon'] == 'text_icon'
    assert lookup_feat(binary.parents[1], row_index=1)['row']['icon'] == 'binary_icon'
    assert lookup_feat(text.parents[1])['row_count'] == 2
    assert lookup_feat(text.parents[1], column='icon', value_search='text')['rows'] == [
        {'row_index': 1, 'icon': 'text_icon'}
    ]
    write_loose_feat(text, 'changed_text_icon')
    assert lookup_feat(text.parents[1], row_index=1)['row']['icon'] == 'changed_text_icon'
    text.unlink()
    assert lookup_feat(text.parents[1], row_index=1) == {'error': "2DA table 'feat' not found."}


@pytest.mark.parametrize('name', ('../feat', 'subdir/feat', r'subdir\feat', 'C:feat', 'feat:stream'))
def test_table_name_is_not_a_path(tmp_path, name):
    assert lookup_feat(tmp_path, table_name=name) == {'error': 'Specify a plain 2DA table name.'}


def write_archive(root):
    payload = b'2DA V2.0\n\nicon\n0 first\n1 archive_icon\n'
    bif = root / 'data' / '2da.bif'
    bif.parent.mkdir(parents=True)
    # One variable resource, with the payload following the entry.
    bif.write_bytes(
        struct.pack('<8s7I', b'BIFFV1  ', 1, 0, 20, 0, 36, len(payload), ResourceType.TwoDA.type_id)
        + payload
    )
    key = KEY()
    key.add_bif('data/2da.bif', bif.stat().st_size)
    key.add_key_entry('feat', ResourceType.TwoDA, 0, 0)
    write_key(key, root / 'chitin.key')
    return bif


@pytest.mark.parametrize(('game', 'exe'), (('k1', 'swkotor.exe'), ('k2', 'swkotor2.exe')))
def test_normal_install_uses_its_archive_then_fresh_override(tmp_path, game, exe):
    write_archive(tmp_path)
    (tmp_path / exe).touch()
    assert lookup_feat(tmp_path, game, row_index=1)['row']['icon'] == 'archive_icon'
    write_loose_feat(tmp_path / 'Override' / 'feat.2da', 'new_override')
    assert lookup_feat(tmp_path, game, row_index=1)['row']['icon'] == 'new_override'


def test_incomplete_chitin_cannot_mask_loose_override(tmp_path):
    bif = write_archive(tmp_path)
    bif.unlink()
    write_loose_feat(tmp_path / 'Override' / 'feat.2da', 'staged_icon')
    assert lookup_feat(tmp_path, row_index=1)['row']['icon'] == 'staged_icon'
    assert lookup_feat(tmp_path, table_name='missing') == {'error': "2DA table 'missing' not found."}


@pytest.mark.parametrize(
    ('relative_path', 'archive_type'),
    (('Modules/test.mod', ERFType.MOD), ('patch.erf', ERFType.ERF)),
)
def test_normal_k1_module_and_patch_archive(tmp_path, relative_path, archive_type):
    write_key(KEY(), tmp_path / 'chitin.key')
    (tmp_path / 'swkotor.exe').touch()
    file = tmp_path / relative_path
    file.parent.mkdir(parents=True, exist_ok=True)
    archive = ERF(archive_type)
    archive.set_data('feat', ResourceType.TwoDA, b'2DA V2.0\n\nicon\n0 first\n1 capsule_icon\n')
    write_erf(archive, file)
    assert lookup_feat(tmp_path, 'k1', row_index=1)['row']['icon'] == 'capsule_icon'


@pytest.mark.parametrize('linked', ('file', 'override', 'archive', 'root'))
def test_explicit_root_rejects_link_escapes(tmp_path, linked):
    outside_root = tmp_path / 'outside'
    outside = outside_root / 'Override' / 'feat.2da'
    write_loose_feat(outside, 'outside_icon')
    root = tmp_path / 'selected'
    try:
        if linked == 'root':
            root.symlink_to(outside_root, target_is_directory=True)
        elif linked == 'override':
            root.mkdir()
            (root / 'Override').symlink_to(outside.parent, target_is_directory=True)
        elif linked == 'archive':
            bif = write_archive(root)
            outside_archive = write_archive(outside_root)
            bif.unlink()
            bif.symlink_to(outside_archive)
        else:
            override = root / 'Override'
            override.mkdir(parents=True)
            (override / 'feat.2da').symlink_to(outside)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows symlink privilege is unavailable.')
        raise
    error = lookup_feat(root, row_index=1)['error']
    assert 'outside allowed base' in error or 'must not be a link' in error
