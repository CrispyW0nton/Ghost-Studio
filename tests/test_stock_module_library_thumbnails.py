import struct
from io import BytesIO

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from src.gui.windows import stock_module_editor_window as editor


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    view = editor.StockModuleEditorWindow()
    yield view
    view.close()
    view.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("extension", ["tga", "tpc"])
def test_library_browsing_reads_only_selected_texture(window, extension):
    if extension == "tpc":
        # Single mip of opaque red DXT5 blocks, with a 128-byte TPC header.
        blocks = bytes.fromhex("ff0000000000000000f8000000000000") * (128 * 64)
        payload = struct.pack("<IfHHBB", len(blocks), 0.0, 512, 256, 4, 1).ljust(128, b"\0") + blocks
    else:
        data = BytesIO()
        Image.new("RGB", (512, 256), "green").save(data, format="TGA")
        payload = data.getvalue()
    reads = []

    class Library:
        def list_textures(self, game):
            other = "tga" if extension == "tpc" else "tpc"
            return [f"stone.{other}", f"wall.{extension}", f"floor.{extension}"]

        def get_texture_data(self, name, game):
            reads.append((name, game))
            return payload

    window.set_game_library(Library())
    browser = window.content_browser
    assert browser.count() == 3
    assert reads == []
    tile = browser.item(1).icon()
    assert not tile.isNull()
    assert tile.cacheKey() == browser.item(2).icon().cacheKey()
    assert tile.cacheKey() != browser.item(0).icon().cacheKey()

    window.content_search.setText("wall")
    assert browser.count() == 1
    assert reads == []
    browser.setCurrentRow(0)
    assert set(reads) == {("wall", "K2")}
    assert window.preview_label.pixmap().width() == 384

    # A material slot can request a real thumbnail. The next rebuild should use it.
    thumbnail = window._texture_icon(window._game_texture_resources[1])
    assert not thumbnail.isNull()
    reads.clear()
    window.content_search.clear()
    assert reads == []
    assert browser.item(1).icon().cacheKey() == thumbnail.cacheKey()
    assert browser.item(2).icon().cacheKey() != thumbnail.cacheKey()
    window.set_game_library(Library())
    assert reads == []
    assert browser.item(1).icon().cacheKey() != thumbnail.cacheKey()


def test_non_library_textures_keep_thumbnails(window, monkeypatch, tmp_path):
    data = BytesIO()
    Image.new("RGB", (8, 8), "red").save(data, format="TGA")
    payload = data.getvalue()
    path = tmp_path / "wall.tga"
    path.write_bytes(payload)
    window._module_path = tmp_path / "room.mod"
    monkeypatch.setattr(editor, "read_module_resource_bytes", lambda path, resource: payload)
    window._resources = [editor.ModuleArchiveResource("wall", 3, "tga", 0, len(payload))]
    window._imported_texture_resources = [
        editor.ModuleTextureFileResource("wall", "tga", 3, str(path), len(payload)),
        editor.ModuleTextureMemoryResource("wall", "tga", 3, payload),
    ]
    window._populate_content_browser()
    assert window.content_browser.count() == 3
    for row in range(3):
        image = window.content_browser.item(row).icon().pixmap(72, 72).toImage()
        assert image.pixelColor(36, 36).name() == "#ff0000"
