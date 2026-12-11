"""JRL editing and a source-identified index of quest writes and references.

Journal order is not a transition. Solid paths come only from authored dialogue
links or an explicit, recognized script guard. Unsupported scripts are retained
as candidates, never invented as confirmed writes.
"""

from __future__ import annotations

from collections import defaultdict, deque
from copy import copy
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterable

from pykotor.extract.capsule import Capsule
from pykotor.extract.talktable import TalkTable
from pykotor.resource.formats.gff import GFFContent, read_gff
from pykotor.resource.type import ResourceType

from src.core.scripting.data_authoring import JournalDocument, JournalQuestRecord, JournalSnapshot, LocalizedText

_DLG = ResourceType.DLG.type_id
_NCS = ResourceType.NCS.type_id
_JRL = ResourceType.JRL.type_id
_ARCHIVES = {".mod", ".rim", ".erf"}
_WRITE = re.compile(r'AddJournalQuestEntry\s*\(\s*"([^"]+)"\s*,\s*(\d+)\s*[,)]')
_READ = re.compile(r'GetJournalEntry\s*\(\s*"([^"]+)"\s*\)\s*(?:(==|!=|>=|<=|>|<)\s*(\d+)\s*(?=[);&|]))?')
_GUARD = re.compile(
    r'if\s*\(\s*\(*\s*GetJournalEntry\s*\(\s*"([^"]+)"\s*\)\s*==\s*(\d+)\s*\)+\s*'
    r'(?:\{\s*)?AddJournalQuestEntry\s*\(\s*"([^"]+)"\s*,\s*(\d+)\s*[,)]'
)
_PARAM_WRITE = re.compile(
    r'AddJournalQuestEntry\s*\(\s*GetScriptString(?:Parameter)?\s*\(\s*\)\s*,\s*'
    r'(?:(\d+)|GetScriptParameter\s*\(\s*([1-5])\s*\))\s*[,)]'
)


def _install(manager, game):
    return (manager.get_k1() if game == "K1" else manager.get_k2()) if manager else None


def _game_folder(manager, game) -> Path | None:
    install = _install(manager, game)
    return Path(install.game_dir) if install and install.game_dir else None


def _child(folder: Path | None, name: str) -> Path | None:
    if folder and folder.is_dir():
        return next((path for path in folder.iterdir() if path.name.casefold() == name), None)
    return None


@dataclass
class QuestJournal:
    document: JournalDocument
    source: str
    path: Path | None
    texts: dict[int, str]

    def resolve(self, localized: LocalizedText) -> str:
        return localized.english or self.texts.get(localized.stringref, "") or (
            f"<TLK {localized.stringref}>" if localized.stringref >= 0 else ""
        )


def load_journal(manager, game: str, path: Path | None = None) -> QuestJournal:
    folder = _game_folder(manager, game)
    if path is not None:
        document = JournalDocument.load(path)
        source = path.name
    else:
        install = _install(manager, game)
        if install is None:
            raise ValueError(f"No {game} installation configured.")
        # Some resource-manager builds omit JRL from the loose-file type map.
        override = _child(_child(folder, "override"), "global.jrl")
        payload = override.read_bytes() if override and override.is_file() else install.get("global", _JRL)
        if not payload:
            raise ValueError(f"Cannot find {game} global.jrl.")
        document = JournalDocument.load(payload)
        source = f"{game} global.jrl"
    refs = {text.stringref for quest in document.quests
            for text in (quest.name, *(entry.text for entry in quest.entries))
            if text.stringref >= 0 and not text.english}
    texts: dict[int, str] = {}
    if tlk := _child(folder, "dialog.tlk"):
        table = TalkTable(tlk)
        for ref in sorted(refs):
            try:
                texts[ref] = table.string(ref)
            except (OSError, ValueError, IndexError):
                continue
    return QuestJournal(document, source, path, texts)


def edited_text(original: LocalizedText, text: str) -> LocalizedText:
    # An edited embedded string must not keep pointing at the stock TLK.
    return replace(original.with_english(text), stringref=-1)


def move_stage(document: JournalDocument, quest_row: int, stage_row: int, target: int) -> None:
    quests = list(document.quests)
    quest = quests[quest_row]
    entries = list(quest.entries)
    if not (0 <= stage_row < len(entries) and 0 <= target < len(entries)):
        raise ValueError("Stage position is outside the journal.")
    entries.insert(target, entries.pop(stage_row))
    quests[quest_row] = replace(quest, entries=tuple(entries))
    document.restore(JournalSnapshot(tuple(quests)))


def check_export_target(target: Path, game_dirs: Iterable[Path | None]) -> None:
    resolved = target.resolve()
    if any(resolved.is_relative_to(Path(folder).resolve()) for folder in game_dirs if folder):
        raise ValueError("Choose an output folder outside the installed games.")
    for folder in (resolved, *resolved.parents):
        if folder.is_dir() and any((folder / name).is_file() for name in
                                   ("chitin.key", "savegame.sav", "savenfo.res", "partytable.res")):
            raise ValueError("Choose a folder outside game installations and save folders.")


def save_copy(document: JournalDocument, snapshot: JournalSnapshot, target: Path) -> Path:
    check_export_target(target, ())
    clone = copy(document)
    clone.restore(snapshot)
    return clone.save(target)


def create_scripts(quest: JournalQuestRecord, title: str, texts: tuple[str, ...],
                   game: str, folder: Path) -> tuple[Path, ...]:
    from src.core.scripting.quest import QuestDefinition, QuestScaffoldService, QuestStateDefinition

    check_export_target(folder, ())
    definition = QuestDefinition(
        quest.tag, title, target_game=game, priority=quest.priority,
        states=tuple(QuestStateDefinition(entry.entry_id, f"Stage {entry.entry_id}", text, end=entry.end)
                     for entry, text in zip(quest.entries, texts, strict=True)),
    )
    scaffold = QuestScaffoldService.scaffold_definition(definition)
    names = [f"{script.resref}.nss" for script in scaffold.scripts]
    if len(set(names)) != len(names):
        raise ValueError("Generated script names collide.")
    target = folder / f"{quest.tag}_scripts"
    version = 2
    while target.exists():
        target = folder / f"{quest.tag}_scripts_{version}"
        version += 1
    target.mkdir()
    paths = []
    for name, script in zip(names, scaffold.scripts, strict=True):
        path = target / name
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(script.source)
        paths.append(path)
    return tuple(paths)


def _module(path: Path) -> str:
    stem = path.stem.casefold()
    for suffix in ("_dlg", "_s", "_loc"):
        stem = stem.removesuffix(suffix)
    return stem


@dataclass(frozen=True)
class Resource:
    name: str
    kind: int
    module: str
    location: str
    storage: str

    @property
    def file(self) -> str:
        return f"{self.name}.{ResourceType.from_id(self.kind).extension}"

    def load(self, manager, game: str) -> bytes | None:
        if self.storage == "loose":
            return Path(self.location).read_bytes()
        if self.storage == "archive":
            return Capsule(Path(self.location)).resource(self.name, ResourceType.from_id(self.kind))
        install = _install(manager, game)
        return install.get_bif(self.name, self.kind) if install else None


@dataclass(frozen=True)
class Evidence:
    tag: str
    stage: int | None
    kind: str
    resource: Resource
    detail: str
    node: str = ""
    writes: bool = False

    @property
    def file(self) -> str:
        return self.resource.file

    @property
    def location(self) -> str:
        return self.resource.location

    @property
    def module(self) -> str:
        return self.resource.module


@dataclass(frozen=True)
class Transition:
    src: int
    dst: int
    label: str


class EvidenceIndex:
    def __init__(self) -> None:
        self.scanned = self.failures = 0
        self.tags: frozenset[str] = frozenset()
        self._references: dict[str, list[Evidence]] = defaultdict(list)
        self._transitions: dict[str, set[Transition]] = defaultdict(set)
        self._dialogues: dict[str, set[Resource]] = defaultdict(set)
        self._sources: dict[tuple[int, str], list[Resource]] = defaultdict(list)
        self._by_resource: dict[Resource, list[Evidence]] = defaultdict(list)
        self._seen: set[Evidence] = set()
        self._parameter_writes: dict[Resource, list[tuple[str, str]]] = {}
        self._script_calls: dict[Resource, tuple[str, ...]] = {}

    def add(self, event: Evidence) -> None:
        if event in self._seen:
            return
        self._seen.add(event)
        self._references[event.tag.casefold()].append(event)
        self._by_resource[event.resource].append(event)
        if event.resource.kind == _DLG:
            self._dialogues[event.tag.casefold()].add(event.resource)

    def for_quest(self, tag: str) -> tuple[Evidence, ...]:
        return tuple(self._references.get(tag.casefold(), ()))

    def transitions(self, tag: str) -> tuple[Transition, ...]:
        return tuple(sorted(self._transitions.get(tag.casefold(), ()), key=lambda e: (e.src, e.dst, e.label)))

    def dialogues(self, tag: str) -> tuple[Resource, ...]:
        return tuple(sorted(self._dialogues.get(tag.casefold(), ()), key=lambda r: (r.module, r.name, r.location)))

    def script(self, context: Resource, name: str) -> Resource | None:
        sources = self._sources.get((_NCS, name.casefold()), ())
        # Loose overrides, then the dialogue's own module, then BIF.
        return next((r for r in sources if r.storage == "loose"), None) or next(
            (r for r in sources if r.module == context.module and r.storage == "archive"), None
        ) or next((r for r in sources if r.storage == "bif"), None)

    def script_events(self, context: Resource, script: str, tag: str) -> tuple[Evidence, ...]:
        resource = self.script(context, script)
        return tuple(e for e in self._by_resource.get(resource, ()) if e.tag.casefold() == tag.casefold())

    def called_scripts(self, context: Resource, script: str) -> Iterable[Resource]:
        pending, seen = [script], set()
        while pending:
            source = self.script(context, pending.pop())
            if source is None or source in seen:
                continue
            seen.add(source)
            yield source
            pending.extend(self._script_calls.get(source, ()))

    def _register(self, resource: Resource) -> None:
        self._sources[(resource.kind, resource.name)].append(resource)


def _resources(manager, game: str, extra: Path | None, *, module_scripts_only: bool = False
               ) -> Iterable[tuple[Resource, bytes | None]]:
    folder = _game_folder(manager, game)
    seen: set[Path] = set()

    def loose(directory: Path | None, module: str):
        if not directory or not directory.is_dir():
            return
        for path in sorted(directory.iterdir()):
            suffix = path.suffix.casefold()
            if suffix not in {".dlg", ".ncs"} or not path.is_file() or path.resolve() in seen:
                continue
            seen.add(path.resolve())
            source = Resource(path.stem.casefold(), _DLG if suffix == ".dlg" else _NCS,
                              module, str(path.resolve()), "loose")
            try:
                yield source, path.read_bytes()
            except OSError:
                yield source, None

    def archives(directory: Path | None):
        if not directory or not directory.is_dir():
            return
        for path in sorted(directory.iterdir(), key=lambda p: ({".mod": 0, ".erf": 1, ".rim": 2}.get(p.suffix.casefold(), 3), p.name.casefold())):
            if path.suffix.casefold() not in _ARCHIVES or path.resolve() in seen or not path.is_file():
                continue
            seen.add(path.resolve())
            try:
                capsule = Capsule(path)
                for resource in capsule:
                    kind = resource.restype().type_id
                    if kind not in ({_NCS} if module_scripts_only else {_DLG, _NCS}):
                        continue
                    source = Resource(resource.resname().casefold(), kind, _module(path), str(path.resolve()), "archive")
                    try:
                        yield source, resource.data()
                    except Exception:
                        yield source, None
            except Exception:
                # Keep a failed archive visible in the index failure count.
                yield Resource(path.stem, _DLG, _module(path), str(path.resolve()), "archive"), None

    if module_scripts_only:
        yield from archives(_child(folder, "modules"))
        return

    # Local mod sources are explicit user-selected inputs, not imported into the game.
    if extra:
        yield from loose(extra, "Mod")
        yield from loose(_child(extra, "override"), "Mod override")
        yield from archives(extra)
        yield from archives(_child(extra, "modules"))
    yield from loose(_child(folder, "override"), "Override")
    yield from archives(_child(folder, "modules"))
    install = _install(manager, game)
    if install:
        for key, (bif_id, _resource_id) in sorted(install._key_map.items()):
            name, _, type_id = key.rpartition(":")
            if type_id not in {str(_DLG), str(_NCS)}:
                continue
            kind = int(type_id)
            bif = install._bif_index.get(bif_id)
            location = str(bif.path) if bif else "KEY/BIF"
            source = Resource(name, kind, "BIF", location, "bif")
            try:
                yield source, install.get_bif(name, kind)
            except OSError:
                yield source, None


def _string_constants(data: bytes) -> set[str]:
    # The NCS CONST string opcode is followed by a big-endian u16 length.
    # A raw match is only a candidate; bytes inside another operand can mimic it.
    strings = set()
    for match in re.finditer(b"\x04\x05", data):
        start = match.end()
        length = int.from_bytes(data[start:start + 2], "big")
        try:
            strings.add(data[start + 2:start + 2 + length].decode("ascii").casefold())
        except UnicodeDecodeError:
            continue
    return strings


def _script_data(data: bytes, tags: set[str], game: str) -> dict:
    candidates = _string_constants(data) & tags
    journal_action = b"\x05\x00\x01\x6f" in data or b"\x05\x00\x01\x71" in data
    execute_script = b"\x05\x00\x00\x08" in data
    if not candidates and not journal_action and not execute_script:
        return {}
    writes, reads, transitions = [], [], []
    called = set()
    source = ""
    # shortcut: cap individual decompilation work; larger or unsupported programs
    # are shown as candidates and require source review, not assumed execution.
    if execute_script or (len(data) <= 32_768 and journal_action):
        try:
            from pykotor.resource.formats.ncs import read_ncs
            from src.core.scripting.ncs_decompiler import decompile_ncs_source

            ncs = read_ncs(data)
            # A literal string and integer pushed directly before ACTION are
            # also exact call evidence when the rest of the script is unsupported.
            for i, op in enumerate(ncs.instructions):
                if (i and op.ins_type.name == "ACTION" and op.args[0] == 8
                        and ncs.instructions[i - 1].ins_type.name == "CONSTS"):
                    called.add(str(ncs.instructions[i - 1].args[0]).casefold())
                if (i >= 2 and op.ins_type.name == "ACTION" and op.args[0] == 367
                        and op.args[1] in (2, 3)):
                    number, name = ncs.instructions[i - 2:i]
                    if number.ins_type.name == "CONSTI" and name.ins_type.name == "CONSTS":
                        tag = str(name.args[0]).casefold()
                        if tag in candidates:
                            writes.append((tag, int(number.args[0])))
            if journal_action and len(ncs.instructions) <= 2500:
                source = decompile_ncs_source(ncs, game=game)
        except Exception:
            pass
    found = {tag for tag, _stage in writes}
    for tag, stage in _WRITE.findall(source):
        if tag.casefold() in candidates:
            writes.append((tag.casefold(), int(stage)))
            found.add(tag.casefold())
    for tag, operator, stage in _READ.findall(source):
        if tag.casefold() in candidates:
            reads.append((tag.casefold(), operator, int(stage) if stage else None))
            found.add(tag.casefold())
    for tag, previous, target_tag, stage in _GUARD.findall(source):
        if tag.casefold() == target_tag.casefold() and tag.casefold() in candidates:
            transitions.append((tag.casefold(), int(previous), int(stage)))
    return {"writes": sorted(set(writes)), "reads": reads, "transitions": transitions, "called": sorted(called),
            "parameter_writes": _PARAM_WRITE.findall(source),
            "candidates": sorted(candidates - found)}


def dialogue_actions(node, game: str) -> tuple[tuple[str, tuple[int, int, int, int, int, str]], ...]:
    actions = []
    for field, suffix, string_suffix in (("Script", "", "A"), ("Script2", "b", "B")):
        if game == "K1" and field == "Script2":
            break
        script = str(node.get(field, "") or "").strip().casefold()
        if script and script not in {"****", "null"}:
            numbers = tuple(int(node.get(f"ActionParam{p}{suffix}", 0)) if game == "K2" else 0
                            for p in range(1, 6))
            string = str(node.get(f"ActionParamStr{string_suffix}", "") or "") if game == "K2" else ""
            actions.append((script, (*numbers, string)))
    return tuple(actions)


def _dialogue_data(data: bytes, game: str) -> dict:
    gff = read_gff(data)
    if gff.content != GFFContent.DLG:
        raise ValueError("Expected a DLG resource.")
    nodes = {}
    for prefix, field, links, other in (("E", "EntryList", "RepliesList", "R"),
                                        ("R", "ReplyList", "EntriesList", "E")):
        for i, node in enumerate(gff.root.get(field, [])):
            key = f"{prefix}{i}"
            tag = str(node.get("Quest", "") or "").casefold()
            stage = int(node["QuestEntry"]) if tag and "QuestEntry" in node else None
            outgoing = node.get(links, [])
            nodes[key] = {"tag": tag, "stage": stage, "scripts": dialogue_actions(node, game),
                          "links": [f"{other}{link.get('Index', -1)}" for link in outgoing],
                          "conditions": _condition_refs(outgoing)}
    return {"nodes": nodes, "starters": _condition_refs(gff.root.get("StartingList", []))}


def _condition_refs(links) -> list[list[str]]:
    return [[str(link.get(active, "") or "").casefold(), str(link.get(param, "") or "").casefold()]
            for link in links for active, param in (("Active", "ParamStrA"), ("Active2", "ParamStrB"))
            if str(link.get(active, "") or "").strip() not in {"", "****"}]


def _record_script(index: EvidenceIndex, resource: Resource, record: dict) -> None:
    if params := record.get("parameter_writes"):
        index._parameter_writes[resource] = params
    if called := record.get("called"):
        index._script_calls[resource] = tuple(called)
    for tag, stage in record.get("writes", []):
        index.add(Evidence(tag, stage, "NCS write", resource, f'AddJournalQuestEntry("{tag}", {stage}, …)', writes=True))
    for tag, op, stage in record.get("reads", []):
        index.add(Evidence(tag, stage, "NCS condition", resource, f'GetJournalEntry("{tag}") {op} {stage if stage is not None else ""}'))
    for tag, start, end in record.get("transitions", []):
        index._transitions[tag].add(Transition(start, end, resource.file))
    for tag in record.get("candidates", []):
        index.add(Evidence(tag, None, "NCS candidate", resource, "Raw quest-tag constant; call or stage not verified."))


def _record_dialogue(index: EvidenceIndex, resource: Resource, record: dict, tags: set[str]) -> None:
    nodes = record["nodes"]
    events: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for key, node in nodes.items():
        tag, stage = node["tag"], node["stage"]
        if tag in tags and stage is not None:
            index.add(Evidence(tag, stage, "DLG write", resource, f'Quest="{tag}", QuestEntry={stage}', key, True))
            events[tag][key].add(stage)
        for script, parameters in node["scripts"]:
            *numbers, parameter = parameters
            parameter = parameter.casefold()
            source = index.script(resource, script)
            for called in index.called_scripts(resource, script):
                chain = script + ".ncs" if called == source else f"{script}.ncs → {called.file}"
                for event in index._by_resource.get(called, ()):
                    index.add(Evidence(event.tag, event.stage, "DLG script", resource,
                                       f"{chain} · {event.detail}", key, event.writes))
                    if event.writes and event.stage is not None:
                        events[event.tag][key].add(event.stage)
            if parameter in tags:
                writes = index._parameter_writes.get(source, ())
                for literal, param in writes:
                    stage = int(literal) if literal else numbers[int(param) - 1]
                    index.add(Evidence(parameter, stage, "DLG script", resource,
                                       f"{script}.ncs · parameterized journal write", key, True))
                    events[parameter][key].add(stage)
                if not writes:
                    index.add(Evidence(parameter, None, "DLG parameter", resource,
                                       f"{script}.ncs receives the tag; journal write not verified", key))
        for script, parameter in node["conditions"]:
            source = index.script(resource, script)
            related = {event.tag for event in index._by_resource.get(source, ())}
            if parameter in tags:
                related.add(parameter)
            for tag in related:
                index.add(Evidence(tag, None, "DLG condition", resource, f"Link condition {script}.ncs", key))
    for script, parameter in record["starters"]:
        source = index.script(resource, script)
        related = {event.tag for event in index._by_resource.get(source, ())}
        if parameter in tags:
            related.add(parameter)
        for tag in related:
            index.add(Evidence(tag, None, "DLG condition", resource, f"Starter condition {script}.ncs"))
    # Follow actual dialogue links until the next authored write of this tag.
    # Conditions may block a path at runtime; solid edges do not certify that.
    for tag, writes in events.items():
        for key, stages in writes.items():
            todo = deque(nodes[key]["links"])
            visited = {key}
            while todo:
                target = todo.popleft()
                if target in visited or target not in nodes:
                    continue
                visited.add(target)
                if target in writes:
                    for start in stages:
                        for end in writes[target]:
                            if start != end:
                                index._transitions[tag].add(Transition(start, end, resource.file))
                else:
                    todo.extend(nodes[target]["links"])


def scan_index(manager, game: str, tags: Iterable[str], cache_dir: Path, *, extra: Path | None = None,
               progress: Callable[[str], None] = lambda _text: None,
               cancelled: Callable[[], bool] = lambda: False) -> EvidenceIndex:
    """Read game resources and cache parsed metadata by exact payload identity."""
    tags = {tag.casefold() for tag in tags if tag}
    tag_key = hashlib.sha256("\0".join(sorted(tags)).encode()).hexdigest()
    index = EvidenceIndex()
    index.tags = frozenset(tags)
    dialogues = []
    cache_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(cache_dir / "quest-index-v1.sqlite3", timeout=30)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS resources (identity TEXT PRIMARY KEY, result TEXT NOT NULL)")
        for resource, payload in _resources(manager, game, extra):
            if cancelled():
                break
            index.scanned += 1
            if index.scanned == 1 or index.scanned % 128 == 0:
                progress(f"Indexing evidence · {index.scanned:,} resources · {resource.module}")
            if not payload:
                index.failures += 1
                continue
            index._register(resource)
            identity = f"4:{game}:{resource.kind}:{tag_key if resource.kind == _NCS else ''}:{hashlib.sha256(payload).hexdigest()}"
            hit = db.execute("SELECT result FROM resources WHERE identity=?", (identity,)).fetchone()
            try:
                if hit:
                    record = json.loads(hit[0])
                else:
                    record = _script_data(payload, tags, game) if resource.kind == _NCS else _dialogue_data(payload, game)
                    db.execute("INSERT OR REPLACE INTO resources VALUES (?,?)", (identity, json.dumps(record, separators=(",", ":"))))
                if resource.kind == _NCS:
                    _record_script(index, resource, record)
                else:
                    dialogues.append((resource, record))
            except Exception:
                index.failures += 1
            if index.scanned % 128 == 0:
                db.commit()
        db.commit()
    finally:
        db.close()
    if not cancelled():
        progress("Linking dialogue evidence…")
        for resource, record in dialogues:
            if cancelled():
                break
            _record_dialogue(index, resource, record, tags)
    return index
