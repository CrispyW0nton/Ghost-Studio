import builtins
import struct
from types import SimpleNamespace

import pytest

from src.core.assets import resource_manager
from src.core.game import game_library_ext, kotor_install
from src.core.rendering.frame_core.texture_cache import TextureCache
from src.core.scene import module_scene_import
from src.resources.game_library import ERFReader, GameLibrary


# Wire IDs are independent of the registries under test.
ROWS = {
    "are": (2012, b"ARE V3.2"),
    "ifo": (2014, b"IFO V3.2"),
    "txi": (2022, b"blending additive\n"),
    "git": (2023, b"GIT V3.2"),
    "utc": (2027, b"UTC V3.2"),
    "lyt": (3000, b"beginlayout\nroomcount 0\ndonelayout\n"),
    "vis": (3001, b"room 0\n"),
}


def write_archive(path, rows):
    keys = bytearray()
    offsets = bytearray()
    contents = bytearray()
    table_offset = 160 + len(rows) * 24
    for index, (name, res_type, data) in enumerate(rows):
        keys += struct.pack("<16sIHH", name.encode("ascii"), index, res_type, 0)
        offsets += struct.pack("<II", table_offset + len(rows) * 8 + len(contents), len(data))
        contents += data
    header = bytearray(160)
    header[:8] = b"MOD V1.0" if path.suffix == ".mod" else b"ERF V1.0"
    struct.pack_into("<IIII", header, 16, len(rows), 160, 160, table_offset)
    path.write_bytes(header + keys + offsets + contents)


@pytest.mark.parametrize("symbol, type_id, extension", [
    ("MDL", 2002, "mdl"), ("TPC", 3007, "tpc"), ("MDX", 3008, "mdx"),
    ("ARE", 2012, "are"), ("BIC", 2015, "bic"), ("WOK", 2016, "wok"),
    ("IFO", 2014, "ifo"), ("2DA", 2017, "2da"), ("TLK", 2018, "tlk"),
    ("TXI", 2022, "txi"), ("GIT", 2023, "git"), ("UTC", 2027, "utc"),
    ("UTI", 2025, "uti"), ("DLG", 2029, "dlg"), ("UTT", 2032, "utt"),
    ("UTS", 2035, "uts"), ("GFF", 2037, "gff"), ("FAC", 2038, "fac"),
    ("UTE", 2040, "ute"), ("UTD", 2042, "utd"), ("UTP", 2044, "utp"),
    ("UTM", 2051, "utm"), ("JRL", 2056, "jrl"), ("SAV", 2057, "sav"),
    ("UTW", 2058, "utw"), ("SSF", 2060, "ssf"), ("NCS", 2010, "ncs"),
    ("NDB", 2064, "ndb"), ("PTM", 2065, "ptm"), ("PTT", 2066, "ptt"),
    ("LYT", 3000, "lyt"), ("VIS", 3001, "vis"), ("ERF", 9997, "erf"),
    ("UTR", 20005, "utr"),
])
def test_extended_registry_uses_wire_ids(symbol, type_id, extension):
    assert getattr(game_library_ext, f"RES_{symbol}") == type_id
    assert game_library_ext.res_type_ext(type_id) == f".{extension}"


def test_extended_registry_preserves_fallback_and_display_names():
    assert game_library_ext.res_type_name(2027) == "Creature Template"
    assert game_library_ext.res_type_name(2014) == "Module Info"
    assert game_library_ext.res_type_name(2028) == "0x07EC"
    assert game_library_ext.res_type_ext(2028) == ".07ec"
    assert game_library_ext.res_type_ext(65534) == ".fffe"


def test_install_typed_override_and_texture_pack(tmp_path):
    override = tmp_path / "Override"
    override.mkdir()
    for ext in ("ifo", "git", "utc", "lyt"):
        (override / f"SHARED.{ext}").write_bytes(ROWS[ext][1])
    packs = tmp_path / "TexturePacks"
    packs.mkdir()
    write_archive(packs / "swpc_tex_tpa.erf", [
        ("shared", *ROWS["txi"]), ("shared", 3007, b"texture control"),
    ])
    install = kotor_install.KotorInstallation(str(tmp_path))
    for ext in ("ifo", "git", "utc", "lyt", "txi"):
        type_id, data = ROWS[ext]
        assert kotor_install.EXT_TO_TYPE[ext] == type_id
        assert kotor_install.TYPE_TO_EXT[type_id] == ext
        assert install.get("SHARED", type_id) == data
        assert install.has_resource("shared", type_id)
    assert install.get_txi("SHARED") == ROWS["txi"][1].decode("ascii")
    assert install.get_texture("SHARED") == b"texture control"
    assert not install.has_resource("shared", 2015)
    assert install.get("missing", 2022) is None
    assert install.get_txi("missing") == ""


@pytest.mark.parametrize("game", ["K1", "K2"])
def test_manager_and_provider_typed_module_lookup(tmp_path, game):
    from src.core.resources.game_resource_provider import (
        GameResourceNotFoundError, ResourceManagerGameResourceProvider,
    )

    modules = tmp_path / "Modules"
    modules.mkdir()
    write_archive(modules / "fixture.mod", [("shared", *row) for row in ROWS.values()])
    manager = resource_manager.ResourceManager()
    assert getattr(manager, f"set_{game.lower()}_dir")(str(tmp_path))
    provider = ResourceManagerGameResourceProvider(manager)
    for ext, (type_id, data) in ROWS.items():
        assert provider.read_resource("SHARED", ext, game=game, module_root="fixture") == data
        assert resource_manager.TYPE_TO_EXT[type_id] == ext
        assert manager.get_strict("SHARED", type_id, game) == data
    assert manager.get_txi("SHARED", game) == ROWS["txi"][1].decode("ascii")
    assert manager.get_strict("shared", 2015, game) is None
    assert manager.get_strict("missing", 2014, game) is None
    with pytest.raises(GameResourceNotFoundError):
        provider.read_resource("missing", "ifo", game=game, module_root="fixture")
    manager.set_project_overlay([("shared", ".IFO", b"authored IFO")])
    assert manager.get_strict("shared", 2014, game) == b"authored IFO"
    assert manager.get_strict("shared", 2022, game) == ROWS["txi"][1]


def test_scene_layout_fallback_reads_lyt_over_same_name_bwm(monkeypatch):
    import_module = builtins.__import__

    def without_manager(name, *args, **kwargs):
        if name == "src.core.assets.resource_manager":
            raise ImportError("exercise Scene's fallback")
        return import_module(name, *args, **kwargs)

    def get(name, type_id):
        if name == "area":
            return {3000: ROWS["lyt"][1], 3005: b"BWM V1.0"}.get(type_id)
        return None

    monkeypatch.setattr(builtins, "__import__", without_manager)
    provider = SimpleNamespace(get=get)
    assert module_scene_import._resource_bytes(provider, "area", "K2") == ROWS["lyt"][1]
    assert module_scene_import._resource_bytes(provider, "missing", "K2") is None


def test_texture_cache_reads_archive_txi_when_loose_and_manager_are_absent(tmp_path):
    path = tmp_path / "fixture.erf"
    write_archive(path, [("shared", *ROWS["txi"]), ("shared", *ROWS["ifo"])])
    archive = ERFReader(str(path))
    archive.load()
    library = GameLibrary()
    library._k2_erfs = [archive]
    cache = TextureCache()
    cache.set_game_library(library, "K2")
    assert cache.get_txi("SHARED") == ROWS["txi"][1].decode("ascii").strip()
    assert cache.get_txi("missing") == ""
    cache.set_game_library(library, "K1")
    assert cache.get_txi("shared") == ""
    (tmp_path / "shared.txi").write_text("blending 1\n", encoding="ascii")
    cache.set_game_library(library, "K2")
    cache.set_search_dirs([str(tmp_path)])
    assert cache.get_txi("shared") == "blending 1"
