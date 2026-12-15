"""Local Bink 1 movies. RAD Video Tools remains a separate, user-supplied encoder."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import struct
import tempfile


def movies_in(game: Path | None) -> list[Path]:
    if not game or not game.is_dir():
        return []
    folder = next((p for p in game.iterdir() if p.name.casefold() == "movies" and p.is_dir()), None)
    if not folder:
        return []
    return sorted((p for p in folder.iterdir() if p.suffix.lower() == ".bik" and p.is_file()),
                  key=lambda p: p.name.casefold())


def find_encoder(preferred: str = "") -> Path | None:
    """Avoid searching the current project, game folders or working directory for executables."""
    paths = [Path(preferred)] if preferred else []
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if root := os.environ.get(key):
            for sub in ("RADVideo", "RAD Video Tools", "Programs/RADVideo", "Programs/RAD Video Tools"):
                paths.append(Path(root) / sub / "radvideo64.exe")
    return next((p for p in paths if p.is_absolute() and p.name.lower() == "radvideo64.exe" and p.is_file()), None)


def fit_movie(width: int, height: int) -> tuple[int, int]:
    """Fit a source inside a 640x480 frame without cropping, stretching or upscaling."""
    if min(width, height) < 2:
        raise ValueError("Wait for the MP4 to load before exporting.")
    factor = min(1, 640 / width, 480 / height)
    return max(2, round(width * factor / 2) * 2), max(2, round(height * factor / 2) * 2)


@dataclass(frozen=True)
class MovieInfo:
    width: int
    height: int
    frames: int
    rate: float
    tracks: int


def check_export(path: Path, *, audio: bool, duration_ms: int) -> MovieInfo:
    """Reject newer Bink variants, missing audio, partial encodes and incomplete indexes."""
    if not path.is_file():
        raise ValueError("RAD produced no movie. Check the MP4 codec and your RAD Video Tools version.")
    size = path.stat().st_size
    with path.open("rb") as stream:
        header = stream.read(44)
        if len(header) != 44 or header[:4] != b"BIKi":
            raise ValueError("Expected legacy Bink 1 (BIKi). Select a RAD version supporting /Bink1Old.")
        _, length, frames, _, _, width, height, num, den, _, tracks = struct.unpack("<4s10I", header)
        index = 44 + tracks * 12
        end = index + 4 * (frames + 1)
        if length + 8 != size or end >= size or not all((width, height, frames, num, den)):
            raise ValueError("The Bink header or frame table is incomplete.")
        stream.seek(index)
        first = int.from_bytes(stream.read(4), "little") & ~1
        stream.seek(end - 4)
        if not end <= first < size or int.from_bytes(stream.read(4), "little") != size:
            raise ValueError("The Bink frame table does not match the output file.")
    if audio and not tracks:
        raise ValueError("RAD omitted the MP4 audio. Try a stereo AAC source.")
    rate = num / den
    if duration_ms and abs(frames * 1000 / rate - duration_ms) > max(250, 2000 / rate):
        raise ValueError("Output duration differs from the MP4. Try a constant-frame-rate MP4.")
    return MovieInfo(width, height, frames, rate, tracks)


class MovieExport:
    """Encode in a private sibling directory and publish only a complete new file."""

    def __init__(self, source: Path, target: Path, *, protected=(), fit=None,
                 duration_ms: int = 0, audio: bool = False):
        if source.suffix.lower() != ".mp4" or not source.is_file():
            raise ValueError("Choose an existing MP4 file.")
        if target.suffix.lower() != ".bik" or getattr(os.path, "isreserved", lambda name: False)(target.name):
            raise ValueError("Choose a new .bik filename.")
        parent = target.parent.resolve(strict=True)
        if any(parent.is_relative_to(root.resolve()) for root in protected if root):
            raise ValueError("Export to a project folder outside your game installation.")
        self.target = parent / target.name
        if os.path.lexists(self.target):
            raise FileExistsError("That file already exists. Choose another name.")
        self._folder = tempfile.TemporaryDirectory(prefix=".gs-movie-", dir=parent)
        self.temp = Path(self._folder.name) / "movie.bik"
        self.duration_ms = duration_ms
        self.audio = audio
        self.fit = fit
        self.args = ["binkc", str(source.resolve()), str(self.temp), "/Bink1", "/Bink1Old", "/AutoClose"]
        if fit:
            self.args.append(f"/Scale{fit[0]},{fit[1]}")

    def finish(self) -> MovieInfo:
        info = check_export(self.temp, audio=self.audio, duration_ms=self.duration_ms)
        if self.fit and (info.width, info.height) != self.fit:
            raise ValueError("The encoded movie dimensions differ from the requested size.")
        # Windows rename refuses an existing target. POSIX rename could replace it.
        if os.name == "nt":
            self.temp.rename(self.target)
        else:
            os.link(self.temp, self.target)
        return info

    def cleanup(self):
        self._folder.cleanup()
