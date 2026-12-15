"""Bink export boundaries and Movies workspace playback. No retail assets required."""
from pathlib import Path
import struct

import pytest

from src.core.modkit.bink_movies import MovieExport, check_export, find_encoder, fit_movie, movies_in


def _mock_movie(tracks=1, code=b"BIKi"):
    offset = 44 + 12 * tracks + 8
    return (struct.pack("<4s10I", code, offset, 1, 8, 1, 640, 272, 30, 1, 0, tracks)
            + bytes(12 * tracks) + struct.pack("<II", offset + 1, offset + 8) + bytes(8))


def test_movies_are_scoped_to_selected_game(tmp_path):
    root = tmp_path / "MoVies"
    root.mkdir()
    for name in ("zz.bik", "A.BIK", "intro.mp4", "notes.txt"):
        (root / name).touch()
    (root / "folder.bik").mkdir()
    assert [f.name for f in movies_in(tmp_path)] == ["A.BIK", "zz.bik"]
    assert movies_in(None) == movies_in(tmp_path / "missing") == []


def test_encoder_discovery_ignores_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        monkeypatch.delenv(key, raising=False)
    encoder = tmp_path / "radvideo64.exe"
    encoder.touch()
    assert find_encoder() is None
    assert find_encoder("radvideo64.exe") is None
    assert find_encoder(str(encoder)) == encoder


@pytest.mark.parametrize("size,fit", [((1920, 1080), (640, 360)), ((800, 600), (640, 480)),
                                     ((640, 272), (640, 272)), ((320, 240), (320, 240))])
def test_movie_scaling(size, fit):
    assert fit_movie(*size) == fit


@pytest.mark.parametrize("data", [b"", b"BIKi", _mock_movie(code=b"KB2n"), _mock_movie(code=b"BIKk"),
                                  _mock_movie()[:-2], _mock_movie(tracks=0), _mock_movie()[:56] + bytes(16)])
def test_invalid_or_silent_output_is_not_published(tmp_path, data):
    source = tmp_path / "my movie.mp4"
    source.touch()
    job = MovieExport(source, tmp_path / "new.bik", audio=True)
    job.temp.write_bytes(data)
    with pytest.raises(ValueError):
        job.finish()
    job.cleanup()
    assert not job.target.exists() and not job.temp.parent.exists() and source.exists()


def test_no_game_write_or_overwrite_on_publish(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    source = tmp_path / "a & b.mp4"
    source.touch()
    with pytest.raises(ValueError):
        MovieExport(source, game / "a.bik", protected=[game])
    target = tmp_path / "cutscene.bik"
    job = MovieExport(source, target, protected=[game], fit=(640, 272))
    assert job.args == ["binkc", str(source.resolve()), str(job.temp), "/Bink1", "/Bink1Old",
                        "/AutoClose", "/Scale640,272"]
    job.temp.write_bytes(_mock_movie())
    target.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        job.finish()
    job.cleanup()
    assert target.read_bytes() == b"original"
    with pytest.raises(FileExistsError):
        MovieExport(source, target)


def test_legacy_movie_publish_and_duration(tmp_path):
    source = tmp_path / "movie.mp4"
    source.touch()
    job = MovieExport(source, tmp_path / "intro.bik", audio=False, duration_ms=33)
    job.temp.write_bytes(_mock_movie(tracks=0))
    with pytest.raises(ValueError, match="duration"):
        check_export(job.temp, audio=False, duration_ms=4000)
    info = job.finish()
    job.cleanup()
    assert info.frames == 1 and info.width == 640 and info.tracks == 0
    assert job.target.read_bytes() == _mock_movie(tracks=0)


def test_movies_workspace_controls(tmp_path):
    from PySide6 import QtWidgets
    from src.gui.modkit.movies_page import MoviesPage
    from src.gui.modkit.workspace_shell import WORKSPACES

    class Context:
        def game_dirs(self):
            return {"K1": None, "K2": tmp_path}

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    movies = tmp_path / "Movies"
    movies.mkdir()
    (movies / "intro.bik").touch()
    page = MoviesPage(Context())
    page.on_shown()
    assert next(w for w in WORKSPACES if w.key == "movies").page == "movies_page:MoviesPage"
    assert page.game.currentIndex() == 1 and page.files.count() == 1
    page.search.setText("ending")
    assert page.files.item(0).isHidden()
    page.search.clear()
    assert not page.files.item(0).isHidden()
    assert not page.convert.isEnabled() and not page.play.isEnabled()
    page.mute.click()
    assert page.audio.isMuted()
    page.deleteLater()
    app.processEvents()
