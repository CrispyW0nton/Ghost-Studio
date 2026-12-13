"""Integration checks for the mod-finishing tools. No installed game is used."""
from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
import wave

import pytest
from PySide6.QtWidgets import QApplication
from pykotor.common.misc import Game, ResRef
from pykotor.resource.formats.gff import GFF, GFFContent, GFFList, bytes_gff
from pykotor.tslpatcher.patcher import ModInstaller

from src.core.modkit import sequence_cues as cues
from src.core.modkit.dialogue_audit import DialogueSource, DialogueLibrary
from src.core.modkit.dialogue_sim import Dialogue
from src.core.modkit.resource_compare import ResourceDocument
from src.core.modkit.tslpatcher_package import Project, prepare_package, write_package
from src.core.modkit.uv_document import ModelNode, UvDocument
from src.core.modkit.uv_tools import run_uv_command, uv_tile_state
from src.core.scripting.data_authoring import TwoDADocument


def test_install_indexes_override_without_reading_content(tmp_path, monkeypatch):
    from pathlib import Path
    from src.core.game import kotor_install as loader

    folder = tmp_path / "Override"
    folder.mkdir()
    texture = folder / "Custom.TPC"
    texture.write_bytes(b"first")
    (folder / "ignored.tpc").mkdir()
    (folder / "other.tga").write_bytes(b"other")
    reads = []

    def record_open(path, mode):
        reads.append(Path(path))
        return open(path, mode)

    monkeypatch.setattr(loader, "open", record_open, raising=False)
    install = loader.KotorInstallation(str(tmp_path))
    assert install.has_resource("custom", loader.RES_TPC)
    assert install.list_resrefs(loader.RES_TPC) == ["custom"]
    assert reads == []
    install._erf_list.append(SimpleNamespace(read=lambda name, kind: b"archive"))
    assert install.get("custom", loader.RES_TPC) == b"first"
    assert reads == [texture]
    texture.write_bytes(b"second")
    assert install.get("custom", loader.RES_TPC) == b"second"
    texture.unlink()
    assert install.get("custom", loader.RES_TPC) == b"archive"


def table(columns, rows):
    return TwoDADocument(columns, tuple(str(i) for i in range(len(rows))), rows)


@pytest.mark.parametrize("conflict", [False, True])
def test_head_links_follow_installed_indices(tmp_path, conflict):
    project = tmp_path / "edit"
    project.mkdir()
    game = tmp_path / "target"
    override = game / "Override"
    override.mkdir(parents=True)
    headers = ("label", "normalhead", "backuphead")
    base = {
        "heads": table(("head",), [("stock",)]).to_bytes(),
        "appearance": table(headers, [("stock", "0", "-1")]).to_bytes(),
    }
    (project / "heads.2da").write_bytes(table(("head",), [("stock",), ("ours",)]).to_bytes())
    (project / "appearance.2da").write_bytes(
        table(headers, [("stock", "0", "1"), ("added", "1", "-1")]).to_bytes()
    )
    manager = SimpleNamespace(get_k2=lambda: SimpleNamespace(get_bif=lambda name, kind: base.get(name)))
    plan = prepare_package(Project(project, "K2", "Test"), manager)
    assert plan.changes_ini.count("2DAMEMORY0=RowIndex") == 1
    assert "normalhead=2DAMEMORY0" in plan.changes_ini
    assert "backuphead=2DAMEMORY0" in plan.changes_ini
    data = write_package(plan, tmp_path / "package") / "tslpatchdata"
    if conflict:
        (override / "heads.2da").write_bytes(table(("head",), [("stock",), ("other",)]).to_bytes())
        (override / "appearance.2da").write_bytes(
            table(headers, [("stock", "0", "-1"), ("earlier", "1", "-1")]).to_bytes()
        )
    job = ModInstaller(data, game, data / "changes.ini")
    job.game = Game.K2
    job.install()
    assert not job.log.errors
    heads = TwoDADocument.load(override / "heads.2da")
    appearance = TwoDADocument.load(override / "appearance.2da")
    assert heads.row_count == 2 + conflict
    added = 1 + conflict
    assert heads.labels == appearance.labels == tuple(str(i) for i in range(added + 1))
    assert appearance.cell(added, "label") == "added"
    if conflict:
        assert heads.cell(1, "head") == "other"
        assert appearance.cell(1, "label") == "earlier"
        assert appearance.cell(1, "normalhead") == "1"
    for row, column in [(0, "backuphead"), (added, "normalhead")]:
        assert heads.cell(int(appearance.cell(row, column)), "head") == "ours"
    assert appearance.cell(0, "normalhead") == "0"
    assert appearance.cell(added, "backuphead") == "-1"


def test_same_table_references(tmp_path):
    columns = ("label", "prereqfeat1")
    stock = table(columns, [("base", "-1")]).to_bytes()
    manager = SimpleNamespace(get_k2=lambda: SimpleNamespace(get_bif=lambda name, kind: stock))
    path = tmp_path / "feat.2da"
    path.write_bytes(table(columns, [("base", "2"), ("earlier", "-1"), ("later", "1")]).to_bytes())
    project = Project(tmp_path, "K2", "Test")
    ini = prepare_package(project, manager).changes_ini
    assert ini.count("prereqfeat1=2DAMEMORY") == 2
    assert ini.index("AddRow1=") < ini.index("ChangeRow0=")
    path.write_bytes(table(columns, [("base", "-1"), ("early", "2"), ("later", "-1")]).to_bytes())
    with pytest.raises(ValueError, match=r"feat.2da row 1, column prereqfeat1.*not available"):
        prepare_package(project, manager)


def test_cycle_diagnostic(tmp_path, monkeypatch):
    from src.core.modkit import tslpatcher_package as packages

    monkeypatch.setitem(packages._TABLE_LINKS, ("heads", "testlink"), "appearance")
    base = {}
    for name, column in (("heads", "testlink"), ("appearance", "normalhead")):
        columns = ("label", column)
        base[name] = table(columns, [("base", "0")]).to_bytes()
        (tmp_path / f"{name}.2da").write_bytes(table(columns, [("base", "0"), ("new", "1")]).to_bytes())
    manager = SimpleNamespace(get_k2=lambda: SimpleNamespace(get_bif=lambda name, kind: base[name]))
    with pytest.raises(ValueError, match="Circular 2DA") as exc:
        prepare_package(Project(tmp_path, "K2", "Test"), manager)
    assert "heads.2da row 1, column testlink" in str(exc.value)
    assert "appearance.2da row 1, column normalhead" in str(exc.value)


@pytest.mark.parametrize("text, count", [(True, 6000), (True, 2), (False, 2)])
def test_edited_copy_roundtrip(text, count):
    doc = table(("model", "blank"), [(f"model_{i:06d}", "") for i in range(count)])
    source = doc.to_bytes(text=text)
    copy = ResourceDocument("2da", source, "2da", TwoDADocument.load(source))
    assert copy.to_bytes() == source
    copy.value.set_cell(0, "model", "updated model")
    copy.dirty = True
    saved = copy.to_bytes()
    assert saved[:8] == source[:8]
    assert TwoDADocument.load(saved).snapshot() == copy.value.snapshot()
    assert copy.to_bytes(text_2da=True).startswith(b"2DA V2.0")


def test_no_silent_binary_conversion():
    original = table(("name",), [("initial",)]).to_bytes()
    doc = table(("name",), [(f"model_{i:06d}",) for i in range(6000)])
    copy = ResourceDocument("2da", original, "2da", doc, dirty=True)
    with pytest.raises(ValueError, match="65535"):
        copy.to_bytes()
    assert TwoDADocument.load(copy.to_bytes(text_2da=True)).snapshot() == doc.snapshot()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def mesh(uv):
    node = ModelNode()
    node.name = "offset"
    node.vertices = [(0., 0., 0.), (1., 0., 0.), (0., 1., 0.)]
    node.faces = [(0, 1, 2)]
    node.uvs = uv
    return UvDocument([node])


@pytest.mark.parametrize("uv,state", [
    ([], "missing"),
    ([(3, 2), (4, 2), (3, 3)], "outside"),
    ([(0.9, 2), (2, 0.9), (2, 2)], "outside"),
    ([(-2, -2), (4, -2), (0, 5)], "visible"),
    ([(0.1, 0.1), (1, 2), (1, -2)], "visible"),
])
def test_uv_initial_view(app, uv, state):
    from src.gui.modkit.uv_page import UvPage
    from src.gui.modkit.context import StudioContext

    doc = mesh(uv)
    assert uv_tile_state(doc) == state
    page = UvPage(StudioContext())
    page._install((SimpleNamespace(name="test"), doc, run_uv_command(doc, "checks", {})), "test", "K2")
    assert page.work.currentWidget() is (page.empty_uv if state == "missing" else page.canvas)
    if state == "outside":
        assert doc.view_center != (0.5, 0.5)
        page.canvas.frame_tile()
    assert doc.view_center == (0.5, 0.5)
    assert doc.meshes[0].node.uvs == uv
    page.close()


def test_schedule_and_preview_file():
    from src.core.rendering.renderer_settings import LookSettings

    source = DialogueSource("conversation", "module")
    def shot(key, start, sound):
        return SimpleNamespace(start=start, duration=2, node=SimpleNamespace(key=key, voice="voice", sound=sound))

    shots = [shot("E0", 0, "sound"), shot("R0", 2, "VOICE")]
    tracks = (cues.Cue("E0", "Music", "track", 0.25, 4), cues.Cue("R0", "Music", "next", 0.5),
              cues.Cue("E0", "Lighting", "Sunset"), cues.Cue("E0", "Effect", "Monochrome", 0.5, 1))
    data = cues.write_cues("K2", source, tracks)
    assert cues.read_cues(data, "K2", source, {"E0", "R0"}) == tracks
    with pytest.raises(ValueError):
        cues.read_cues(data, "K1", source, {"E0", "R0"})
    with pytest.raises(ValueError):
        cues.Cue("E0", "Music", "../unrelated")
    scheduled = cues.schedule(shots, tracks)
    assert [(c.start, c.end) for c in scheduled if c.track == "Music"] == [(0.25, 2.5), (2.5, 4)]
    assert [c.value for c in scheduled if c.track == "Sound"] == ["sound"]
    assert not any(c.node == "R0" for c in cues.schedule(shots[:1], tracks))
    look = LookSettings()
    preview = cues.stage_look(look, "Sunset", "Monochrome")
    assert preview.time_hours == 17.5 and preview.saturation == 0
    assert cues.stage_look(look, "", "") is look


def test_stage_restores_look(app):
    from src.core.rendering.renderer_settings import RendererSettings
    from src.gui.modkit.cutscene_stage import CutsceneStage
    from src.gui.modkit.context import StudioContext

    stage = CutsceneStage(StudioContext())
    original = RendererSettings()
    viewport = SimpleNamespace(_renderer_settings=original)
    viewport.set_renderer_settings = lambda settings: setattr(viewport, "_renderer_settings", settings)
    stage.viewport = viewport
    stage.set_cues("Sunset", "Monochrome")
    assert viewport._renderer_settings.look.saturation == 0
    stage.set_cues("Sunset", "")
    assert viewport._renderer_settings.look.time_hours == 17.5
    assert viewport._renderer_settings.look.saturation == original.look.saturation
    stage.set_cues("", "")
    assert viewport._renderer_settings == original
    stage.viewport = None
    stage.close()


def test_sequence_transport(app, tmp_path, monkeypatch):
    from src.gui.modkit.sequences_page import SequencesPage
    from src.gui.modkit.context import StudioContext
    from src.core.modkit.wave_audio import normalize_audio

    buffer = BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", ""))
        stream.writeframes(bytes(32000))
    payload = buffer.getvalue()
    record = GFF(GFFContent.DLG)
    record.root.set_list("StartingList", GFFList()).add(0).set_uint32("Index", 0)
    entry = record.root.set_list("EntryList", GFFList()).add(0)
    entry.set_resref("VO_ResRef", ResRef("speech"))
    entry.set_resref("Sound", ResRef("door"))
    links = entry.set_list("RepliesList", GFFList())
    replies = record.root.set_list("ReplyList", GFFList())
    for i, sound in enumerate(("wrongbranch", "secondreply")):
        links.add(i).set_uint32("Index", i)
        replies.add(i).set_resref("Sound", ResRef(sound))
    library = DialogueLibrary(None, "K2")
    library.dialogue = lambda source: Dialogue(bytes_gff(record))
    library.resource = lambda *args: payload
    ctx = StudioContext()
    ctx.run_task = lambda name, task, done, *args: done(task())
    page = SequencesPage(ctx)
    page.libraries["K2"] = (library, [])
    source = DialogueSource("test")
    page._open(source)
    from PySide6.QtWidgets import QFileDialog

    path = str(tmp_path / "preview.cues.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (path, ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (path, ""))
    monkeypatch.setattr(ctx, "saved_dir", lambda name: tmp_path)
    monkeypatch.setattr(ctx, "game_dirs", lambda: {})
    original = page.dialogue.to_bytes()
    page._cues = (cues.Cue("E0", "Music", "score"),)
    page._cue_dirty = True
    page._save_cues()
    assert not page._cue_dirty
    page._cues = ()
    page._load_cues()
    assert page._cues == (cues.Cue("E0", "Music", "score"),)
    assert page.dialogue.to_bytes() == original
    for lane in page._lanes.values():
        lane.output.setMuted(True)
    page._toggle_play()
    assert {lane.cue.value for lane in page._lanes.values()} == {"score", "speech", "door"}
    assert all(lane.player is not None for lane in page._lanes.values())
    page._toggle_play()
    assert all(lane.player is None for lane in page._lanes.values())
    page._seek(0.4)
    pending = []
    page._load_clip = lambda cue, ready: pending.append(ready)
    page._toggle_play()
    assert all(lane.offset == 400 for lane in page._lanes.values())
    page._pick_branch(1, "E0")
    assert page.node == "R1"
    assert page._lanes["Sound"].cue.value == "secondreply"
    assert page._lanes["Voice"].cue is None
    assert all(c.value != "wrongbranch" for c in page._schedule)
    for callback in pending[:3]:
        callback(normalize_audio(payload))
    assert all(lane.player is None for lane in page._lanes.values())
    page._stop()
    for callback in pending[3:]:
        callback(normalize_audio(payload))
    assert all(lane.player is None for lane in page._lanes.values())
    page.close()
