import asyncio
import json

from kotormcp import state
from kotormcp.adapters import PyKotorRegistryAdapter
from kotormcp.tools import gamedata
from pykotor.resource.formats.key import KEY, write_key
from pykotor.resource.formats.twoda import TwoDA, write_2da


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

    def lookup(path=None):
        query = {'game': 'k2', 'table_name': 'appearance', 'row_index': 0}
        if path is not None:
            query['path'] = str(path)
        result = asyncio.run(gamedata.handle_lookup_2da(query))
        return json.loads(result['text'])

    first = lookup(main_game)
    assert first.get('row') == {'label': 'main_campaign'}, first
    assert lookup(ported_game)['row']['label'] == 'ported_campaign'
    assert lookup(main_game)['row']['label'] == 'main_campaign'
    assert lookup()['row']['label'] == 'main_campaign'
    assert 'Installation directory does not exist' in lookup(tmp_path / 'missing')['error']

    game = registry.resolve('k2')
    previous = registry.load(game, str(ported_game))
    assert registry.load(game, str(ported_game)) is previous
    registry.clear()
    assert registry.load(game, str(ported_game)) is not previous
