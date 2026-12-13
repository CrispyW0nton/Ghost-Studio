"""Find dialogue resources and audit authored references in their module context."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pykotor.extract.capsule import Capsule
from pykotor.extract.talktable import TalkTable
from pykotor.resource.formats.gff import read_gff
from pykotor.resource.type import ResourceType

from src.core.assets.resource_manager import RES_DLG, RES_MP3, RES_WAV

from .dialogue_sim import Dialogue, resref


def _module(path: Path) -> str:
    stem = path.stem.casefold()
    for suffix in ("_dlg", "_s", "_loc"):
        stem = stem.removesuffix(suffix)
    return stem


@dataclass(frozen=True, slots=True)
class DialogueSource:
    name: str
    module: str = ""
    path: Path | None = None

    @property
    def location(self) -> str:
        return self.module or (self.path.name if self.path else "Game resources")


class DialogueLibrary:
    def __init__(self, manager: Any, game: str) -> None:
        self.manager = manager
        self.game = game
        install = (manager.get_k1() if game == "K1" else manager.get_k2()) if manager else None
        folder = Path(install.game_dir) if install else None
        self.talktable: TalkTable | None = None
        self.module_dir: Path | None = None
        self.lips_dir: Path | None = None
        self.music: dict[str, Path] = {}
        if folder and folder.is_dir():
            paths = {path.name.casefold(): path for path in folder.iterdir()}
            self.module_dir = paths.get("modules")
            self.lips_dir = paths.get("lips")
            music = paths.get("streammusic")
            if music and music.is_dir():
                self.music = {p.stem.casefold(): p for p in music.iterdir()
                              if p.suffix.casefold() in {".wav", ".mp3"} and p.is_file()}
            if tlk := paths.get("dialog.tlk"):
                self.talktable = TalkTable(tlk)
        self.install = install
        self.capsules: dict[Path, Capsule] = {}
        self.modules: dict[str, list[Path]] = {}

    def _capsule(self, path: Path) -> Capsule:
        if path not in self.capsules:
            self.capsules[path] = Capsule(path)
        return self.capsules[path]

    def catalog(self) -> list[DialogueSource]:
        dialogues = []
        indexed = set()
        if self.module_dir:
            paths = sorted(self.module_dir.iterdir(), key=lambda path: (
                {".mod": 0, ".erf": 1, ".rim": 2}.get(path.suffix.casefold(), 3), path.name.casefold()
            ))
            for path in paths:
                if path.suffix.casefold() not in {".mod", ".rim", ".erf"}:
                    continue
                try:
                    capsule = self._capsule(path)
                except (OSError, ValueError):
                    continue
                module = _module(path)
                self.modules.setdefault(module, []).append(path)
                for resource in capsule:
                    name = resource.resname().casefold()
                    if resource.restype() == ResourceType.DLG and (module, name) not in indexed:
                        indexed.add((module, name))
                        dialogues.append(DialogueSource(name, module, path))
        if self.install:
            module_names = {name for _, name in indexed}
            for name in self.install.list_resrefs(RES_DLG):
                override = self.install._override.get(f"{name}:{RES_DLG}")
                if name not in module_names or override:
                    dialogues.append(DialogueSource(name))
        return sorted(dialogues, key=lambda source: (source.name, source.module))

    def payload(self, source: DialogueSource) -> bytes:
        if source.path and source.path.suffix.casefold() == ".dlg":
            data = source.path.read_bytes()
        elif source.path:
            data = Capsule(source.path).resource(source.name, ResourceType.DLG)
        else:
            data = self.manager.get(source.name, RES_DLG, self.game) if self.manager else None
        if not data:
            raise ValueError(f"Unable to read {source.name}.dlg.")
        return data

    def dialogue(self, source: DialogueSource) -> Dialogue:
        return self.parse(self.payload(source))

    def parse(self, payload: bytes) -> Dialogue:
        from functools import lru_cache

        @lru_cache(maxsize=None)
        def row(index: int) -> tuple[str, str]:
            if self.talktable is None:
                return "", ""
            try:
                item = self.talktable.batch([index]).get(index)
            except (OSError, ValueError, IndexError):
                return "", ""
            return (str(item.text), resref(item.sound)) if item else ("", "")

        return Dialogue(payload, lambda i: row(i)[0], lambda i: row(i)[1])

    def search_text(
        self, rows: list[DialogueSource], terms: tuple[str, ...], cancelled: Callable[[], bool],
    ) -> list[DialogueSource]:
        from itertools import chain

        from src.core.modules.map_studio_pie_dialogue import _localized_text

        talktable = self.talktable
        text_cache: dict[int, str] = {}

        def text(index: int) -> str:
            if index not in text_cache:
                try:
                    text_cache[index] = talktable.string(index) if talktable else ""
                except (OSError, ValueError, IndexError):
                    text_cache[index] = ""
            return text_cache[index]

        result = []
        for source in rows:
            if cancelled():
                break
            metadata = f"{source.name} {source.location}".casefold()
            pending = {term for term in terms if term not in metadata}
            if pending:
                try:
                    root = read_gff(self.payload(source)).root
                    for node in chain(root.acquire("EntryList", []), root.acquire("ReplyList", [])):
                        content = (str(node.acquire("Speaker", "")) + " " +
                                   _localized_text(node.acquire("Text", None), text)).casefold()
                        pending = {term for term in pending if term not in content}
                        if not pending:
                            break
                except (OSError, ValueError):
                    continue
            if not pending:
                result.append(source)
        return result

    def music_bytes(self, source: DialogueSource, name: str) -> bytes | None:
        if self.install and any(f"{name.casefold()}:{kind}" in self.install._override for kind in (RES_WAV, RES_MP3)):
            return self.resource(source, name, ResourceType.WAV)
        track = self.music.get(name.casefold())
        return track.read_bytes() if track else self.resource(source, name, ResourceType.WAV)

    def resource(self, source: DialogueSource, name: str, kind: ResourceType) -> bytes | None:
        if not name:
            return None
        if self.manager:
            if kind == ResourceType.WAV:
                return (self.manager.get(name, RES_WAV, self.game)
                        or self.manager.get(name, RES_MP3, self.game))
            if self.install and self.install._override.get(f"{name}:{kind.type_id}"):
                return self.manager.get(name, kind.type_id, self.game)
        module_paths = self.modules.get(source.module, [])
        for path in module_paths:
            if data := self._capsule(path).resource(name, kind):
                return data
        if kind == ResourceType.LIP and self.lips_dir:
            if source.module:
                lip_paths = [path for path in self.lips_dir.iterdir()
                             if _module(path) == source.module and path.suffix.casefold() == ".mod"]
            else:
                lip_paths = [path for path in self.lips_dir.iterdir()
                             if path.stem.casefold() in {"global", "localization"}]
            for path in lip_paths:
                if data := self._capsule(path).resource(name, kind):
                    return data
        return self.manager.get(name, kind.type_id, self.game) if self.manager else None

    def module_context(self, source: DialogueSource) -> tuple[set[str], set[int]] | None:
        git = next((data for path in self.modules.get(source.module, [])
                    if (data := self._capsule(path).resource(source.module, ResourceType.GIT))), None)
        if not git:
            return None
        root = read_gff(git).root
        tags = {"player", "owner", "listener"}
        for list_name, kind in (("Creature List", ResourceType.UTC), ("Door List", ResourceType.UTD),
                                ("Placeable List", ResourceType.UTP)):
            for row in root.acquire(list_name, []):
                tag = resref(row.acquire("Tag", ""))
                template = resref(row.acquire("TemplateResRef", ""))
                if not tag and template and (data := self.resource(source, template, kind)):
                    tag = resref(read_gff(data).root.acquire("Tag", ""))
                if tag:
                    tags.add(tag)
        cameras = {int(camera.acquire("CameraID", -1)) for camera in root.acquire("CameraList", [])}
        return tags, cameras


@dataclass(frozen=True, slots=True)
class Finding:
    node: str
    check: str
    detail: str


def audit_dialogue(
    dialogue: Dialogue, exists: Callable[[str, ResourceType], bool],
    module_context: tuple[set[str], set[int]] | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    reachable = dialogue.reachable()
    tags, cameras = module_context if module_context is not None else (set(), set())
    for key, node in dialogue.nodes.items():
        if key not in reachable:
            findings.append(Finding(key, "Orphan node", "Unreachable from any dialogue starter."))
        if not node.links and key.startswith("E"):
            findings.append(Finding(key, "Dead end", "Entry has no reply link. Review whether it is an intentional ending."))
        if not node.text.strip():
            findings.append(Finding(key, "Empty text", "This may be an intentional transition."))
        if len(node.text) > 240:
            findings.append(Finding(key, "Long line", f"{len(node.text)} characters. Review subtitle readability."))
        voice = node.voice or node.sound
        if voice and not exists(voice, ResourceType.WAV):
            findings.append(Finding(key, "Missing voice", voice))
        elif not voice and key.startswith("E") and node.text.strip() and not node.text.startswith("<TLK "):
            findings.append(Finding(key, "Missing voice", "No voice reference on this spoken entry."))
        if node.sound and node.voice and node.sound != node.voice and not exists(node.sound, ResourceType.WAV):
            findings.append(Finding(key, "Missing secondary sound", node.sound))
        if voice and not exists(voice, ResourceType.LIP):
            findings.append(Finding(key, "Missing LIP", voice))
        speaker = resref(node.struct.acquire("Speaker", ""))
        if module_context is not None and speaker and speaker not in tags:
            findings.append(Finding(key, "Speaker tag absent", speaker))
        camera = node.struct.acquire("CameraID", None)
        if module_context is not None and node.struct.acquire("CameraAngle", 0) == 6 and camera not in cameras:
            findings.append(Finding(key, "Camera absent", f"Camera ID {camera}"))
        for script in node.scripts:
            if not exists(script, ResourceType.NCS):
                findings.append(Finding(key, "Missing action script", script))
    for key, links in [("", dialogue.starters), *((key, node.links) for key, node in dialogue.nodes.items())]:
        for link in links:
            if link.target not in dialogue.nodes:
                findings.append(Finding(key, "Broken link", f"Target {link.target} does not exist."))
            for condition in link.conditions:
                if not exists(condition.script, ResourceType.NCS):
                    findings.append(Finding(key, "Missing condition script", condition.script))
    for field in ("EndConversation", "EndConverAbort"):
        script = resref(dialogue.gff.root.acquire(field, ""))
        if script and not exists(script, ResourceType.NCS):
            findings.append(Finding("", "Missing end script", script))
    return findings
