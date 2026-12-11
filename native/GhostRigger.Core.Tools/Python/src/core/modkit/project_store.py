"""Recent mod folders and content-addressed project checkpoints."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class Project:
    folder: Path
    game: str = "K2"
    name: str = ""
    version: str = ""
    author: str = ""
    description: str = ""

    @property
    def title(self) -> str:
        return self.name or self.folder.name


def protected_path(path: Path, game_dirs: tuple[Path, ...] = ()) -> bool:
    path = path.resolve()
    return any(path.is_relative_to(game.resolve()) for game in game_dirs) or any(
        parent.name.casefold() in {"saves", "cloudsaves"}
        or (parent / "chitin.key").is_file()
        or (parent / "savenfo.res").is_file()
        for parent in (path, *path.parents)
    )


def output_path(path: Path, game_dirs: tuple[Path, ...] = ()) -> Path:
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Choose a new output path. {path.name} already exists.")
    if protected_path(path, game_dirs):
        raise ValueError("Choose an output outside the game installation and save folders.")
    return path.resolve()


def _atomic_json(path: Path, value: object) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def load_projects(path: Path) -> list[Project]:
    if not path.is_file():
        return []
    return [
        Project(**{**item, "folder": Path(item["folder"])})
        for item in json.loads(path.read_text(encoding="utf-8"))
    ]


def remember_project(path: Path, project: Project) -> list[Project]:
    recent = [item for item in load_projects(path) if item.folder.resolve() != project.folder.resolve()]
    recent = [project, *recent[:19]]
    _atomic_json(path, [{**asdict(item), "folder": str(item.folder)} for item in recent])
    return recent


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def project_files(root: Path) -> list[Path]:
    """Return regular files without traversing junctions or following links."""
    if not root.is_dir() or _is_link(root.lstat()):
        raise ValueError("Choose an existing mod folder with no symbolic links or junctions.")
    files: list[Path] = []

    def visit(directory: Path) -> None:
        for item in sorted(directory.iterdir(), key=lambda path: path.name.casefold()):
            info = item.lstat()
            if _is_link(info):
                raise ValueError(f"Linked project entry: {item.relative_to(root)}")
            if stat.S_ISDIR(info.st_mode):
                visit(item)
            elif stat.S_ISREG(info.st_mode):
                files.append(item)
            else:
                raise ValueError(f"Unsupported project entry: {item.relative_to(root)}")

    visit(root)
    return files


def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Checkpoint:
    id: str
    created: str
    label: str
    files: dict[str, str]


class CheckpointStore:
    def __init__(self, directory: Path, project: Path) -> None:
        self.project = project
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(project.resolve())))).hexdigest()
        self.history = directory / key
        self.blobs = directory / "blobs"
        if directory.resolve().is_relative_to(project.resolve()):
            raise ValueError("Choose a mod folder outside checkpoint storage.")

    def list(self) -> list[Checkpoint]:
        if not self.history.is_dir():
            return []
        return [
            self._read(path.stem)
            for path in sorted(self.history.glob("*.json"), reverse=True)
        ]

    def _manifest(self, checkpoint_id: str) -> Path:
        if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}", checkpoint_id):
            raise ValueError("Invalid checkpoint ID.")
        return self.history / f"{checkpoint_id}.json"

    def _read(self, checkpoint_id: str) -> Checkpoint:
        result = Checkpoint(**json.loads(self._manifest(checkpoint_id).read_text(encoding="utf-8")))
        if result.id != checkpoint_id:
            raise ValueError("Checkpoint ID does not match its manifest.")
        for name, digest in result.files.items():
            relative = Path(name)
            if (
                not relative.parts or relative.anchor or ".." in relative.parts
                or relative.as_posix() != name
                or any(":" in part or part.endswith((".", " ")) or Path(part).is_reserved() for part in relative.parts)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                raise ValueError("Unsafe path or digest in checkpoint manifest.")
        if len({name.casefold() for name in result.files}) != len(result.files):
            raise ValueError("Case-insensitive path collision in checkpoint manifest.")
        return result

    def create(self, label: str = "Checkpoint") -> Checkpoint:
        paths = project_files(self.project)
        self.history.mkdir(parents=True, exist_ok=True)
        self.blobs.mkdir(parents=True, exist_ok=True)
        files: dict[str, str] = {}
        for path in paths:
            with tempfile.NamedTemporaryFile(dir=self.blobs, delete=False) as handle:
                temporary = Path(handle.name)
            try:
                shutil.copyfile(path, temporary)
                digest = _file_hash(temporary)
                blob = self.blobs / digest
                try:
                    os.link(temporary, blob)
                except FileExistsError:
                    if _file_hash(blob) != digest:
                        raise ValueError(f"Checkpoint storage is damaged at {digest}.")
                files[path.relative_to(self.project).as_posix()] = digest
            finally:
                temporary.unlink(missing_ok=True)
        now = datetime.now(timezone.utc)
        content_id = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:12]
        result = Checkpoint(f"{now:%Y%m%dT%H%M%S%fZ}-{content_id}", now.isoformat(), label, files)
        _atomic_json(self._manifest(result.id), asdict(result))
        return result

    def diff(self) -> list[tuple[str, str]] | None:
        history = self.list()
        if not history:
            return None
        before = history[0].files
        after = {
            path.relative_to(self.project).as_posix(): _file_hash(path)
            for path in project_files(self.project)
        }
        return [
            (name, "Added" if name not in before else "Removed" if name not in after else "Changed")
            for name in sorted(before.keys() | after.keys(), key=str.casefold)
            if before.get(name) != after.get(name)
        ]

    def delete(self, checkpoint_id: str) -> None:
        # Blobs may be shared by other checkpoints or projects.
        self._manifest(checkpoint_id).unlink()

    def restore(self, checkpoint_id: str, game_dirs: tuple[Path, ...] = ()) -> Checkpoint:
        if self.project.is_symlink():
            raise ValueError("Choose a mod folder with no symbolic links or junctions.")
        root = self.project.resolve()
        if root == root.parent or protected_path(root, game_dirs):
            raise ValueError("Restore requires a mod folder outside game installation and save folders.")
        target = self._read(checkpoint_id)
        backup = self.create("Before restore")
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".ghost-restore-") as temporary:
            stage = Path(temporary) / "restored"
            stage.mkdir()
            for name, digest in target.files.items():
                destination = stage / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.blobs / digest, destination)
                if _file_hash(destination) != digest:
                    raise ValueError(f"Checkpoint file failed integrity verification: {name}")
            original = Path(temporary) / "original"
            root.rename(original)
            try:
                stage.rename(root)
            except OSError:
                original.rename(root)
                raise
        return backup
