"""Evidence-led quest preview; never execute compiled scripts or the game."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
import json
from typing import Iterable

from pykotor.extract.talktable import TalkTable
from pykotor.resource.formats.gff import GFFContent, read_gff

from src.core.modules.map_studio_pie_dialogue import _localized_text
from src.core.scripting.data_authoring import JournalQuestRecord
from .dialogue_sim import Condition, Conditions, Link, resref
from .quest_graph import Evidence, EvidenceIndex, Resource, _NCS, _child, _game_folder


@dataclass(frozen=True)
class PreviewEvent:
    status: str
    label: str
    detail: str
    target: int | None = None


@dataclass
class PreviewLine:
    text: str
    scripts: tuple[str, ...]
    links: tuple[Link, ...]


def _links(rows, prefix: str) -> tuple[Link, ...]:
    links = []
    for row in rows:
        conditions = []
        for active, suffix, string_suffix, negate in (
            ("Active", "", "A", "Not"), ("Active2", "b", "B", "Not2")
        ):
            if script := resref(row.get(active, "")):
                params = tuple(int(row.get(f"Param{i}{suffix}", 0)) for i in range(1, 6))
                params += (str(row.get(f"ParamStr{string_suffix}", "")),)
                conditions.append(Condition(script, params, bool(row.get(negate, 0))))
        links.append(Link(f"{prefix}{row.get('Index', -1)}", tuple(conditions), bool(row.get("Logic", 0))))
    return tuple(links)


@dataclass
class DialoguePreview:
    resource: Resource
    nodes: dict[str, PreviewLine]
    starters: tuple[Link, ...]
    conditions: Conditions

    @classmethod
    def load(cls, resource: Resource, payload: bytes, resolve) -> "DialoguePreview":
        gff = read_gff(payload)
        if gff.content != GFFContent.DLG:
            raise ValueError("Expected a DLG resource.")
        nodes = {}
        # Use GFF's quiet dictionary accessor: acquire() in the installed
        # PyKotor emits a line for every field, which floods large scans.
        for prefix, field, outgoing, target in (
            ("E", "EntryList", "RepliesList", "R"), ("R", "ReplyList", "EntriesList", "E")
        ):
            for i, node in enumerate(gff.root.get(field, [])):
                nodes[f"{prefix}{i}"] = PreviewLine(
                    _localized_text(node.get("Text"), resolve),
                    tuple(script for name in ("Script", "Script2") if (script := resref(node.get(name, "")))),
                    _links(node.get(outgoing, []), target),
                )
        return cls(resource, nodes, _links(gff.root.get("StartingList", []), "E"), Conditions({}))

    def condition_scripts(self) -> set[str]:
        return {condition.script for links in (self.starters, *(node.links for node in self.nodes.values()))
                for link in links for condition in link.conditions}

    def reachable(self) -> dict[str, bool]:
        """True = known pass; False = possible due to an unsupported predicate."""
        ranks: dict[str, bool] = {}
        queue = deque((link, True) for link in self.starters)
        while queue:
            link, certain = queue.popleft()
            result, _unknown = self.conditions.link(link)
            if result is False or link.target not in self.nodes:
                continue
            rank = certain and result is True
            if link.target in ranks and (ranks[link.target] or not rank):
                continue
            ranks[link.target] = rank
            queue.extend((child, rank) for child in self.nodes[link.target].links)
        return ranks


@dataclass(frozen=True)
class QuestFindings:
    dead_ends: tuple[int, ...]
    unreachable: tuple[int, ...]
    missing_writes: tuple[int, ...]


def _simple_condition(ncs, game: str) -> str:
    """Recognize entire compiler stubs for simple Boolean condition scripts.

    Retail K2 often returns 1/0 through an if/else which the general
    decompiler cannot recover. Match stack offsets, actions and jump targets,
    not the ResRef (mods may replace any script).
    """
    from pykotor.common.scriptdefs import KOTOR_FUNCTIONS, TSL_FUNCTIONS

    functions = TSL_FUNCTIONS if game == "K2" else KOTOR_FUNCTIONS
    ops = ncs.instructions
    positions = {id(op): i for i, op in enumerate(ops)}
    signature = []
    for op in ops:
        name = op.ins_type.name
        if name == "ACTION":
            signature.append(f"ACTION:{functions[op.args[0]].name}:{op.args[1]}")
        elif op.jump is not None:
            signature.append(f"{name}:{positions.get(id(op.jump), -1)}")
        elif name == "CONSTS":
            signature.append(name)
        else:
            signature.append(":".join((name, *map(str, op.args))))
    compare = {"EQUALII": "==", "NEQUALII": "!=", "GTII": ">", "GEQII": ">=",
               "LTII": "<", "LEQII": "<="}
    getters = {"GetGlobalNumber", "GetGlobalBoolean", "GetJournalEntry"}

    def getter(index):
        parts = signature[index].split(":")
        return parts[1] if len(parts) == 3 and parts[0] == "ACTION" and parts[1] in getters and parts[2] == "1" else ""

    def integer(index):
        return int(ops[index].args[0]) if ops[index].ins_type.name == "CONSTI" else None

    parameter_prefix = "RSADDI JSR:3 RETN RSADDS ACTION:GetScriptStringParameter:0 CPDOWNSP:-8:4 MOVSP:-4"
    expression = ""
    if len(ops) == 30 and (name := getter(13)) and (operator := compare.get(signature[15])):
        number = integer(8)
        if number in range(1, 6):
            expected = (
                f"{parameter_prefix} RSADDI CONSTI:{number} ACTION:GetScriptParameter:1 "
                f"CPDOWNSP:-8:4 MOVSP:-4 CPTOPSP:-8:4 ACTION:{name}:1 CPTOPSP:-8:4 {signature[15]} "
                "JZ:23 CONSTI:1 CPDOWNSP:-16:4 MOVSP:-12 JMP:29 MOVSP:-4 JMP:23 "
                "CONSTI:0 CPDOWNSP:-16:4 MOVSP:-12 JMP:29 MOVSP:-4 MOVSP:-8 RETN"
            )
            if signature == expected.split():
                expression = f"{name}(GetScriptString()) {operator} GetScriptParameter({number})"
    elif len(ops) == 23 and (name := getter(8)):
        expected = (
            f"{parameter_prefix} CPTOPSP:-4:4 ACTION:{name}:1 JZ:16 CONSTI:1 CPDOWNSP:-12:4 "
            "MOVSP:-8 JMP:22 MOVSP:-4 JMP:16 CONSTI:0 CPDOWNSP:-12:4 MOVSP:-8 "
            "JMP:22 MOVSP:-4 MOVSP:-4 RETN"
        )
        if signature == expected.split():
            expression = f"{name}(GetScriptString())"
    elif len(ops) == 25 and (name := getter(5)) and (operator := compare.get(signature[10])):
        number = integer(9)
        if number is not None and ops[4].ins_type.name == "CONSTS":
            if number > 0x7FFFFFFF:
                number -= 0x100000000
            expected = (
                f"RSADDI JSR:3 RETN RSADDI CONSTS ACTION:{name}:1 CPDOWNSP:-8:4 MOVSP:-4 "
                f"CPTOPSP:-4:4 {signature[9]} {signature[10]} JZ:18 CONSTI:1 CPDOWNSP:-12:4 "
                "MOVSP:-8 JMP:24 MOVSP:-4 JMP:23 CONSTI:0 CPDOWNSP:-12:4 MOVSP:-8 "
                "JMP:24 MOVSP:-4 MOVSP:-4 RETN"
            )
            if signature == expected.split():
                expression = f"{name}({json.dumps(ops[4].args[0])}) {operator} {number}"
    return f"int StartingConditional() {{ return {expression}; }}" if expression else ""


def assess(quest: JournalQuestRecord, index: EvidenceIndex, start: int | None = None) -> QuestFindings:
    """Structural diagnostics; absent evidence is not proof of game unreachability."""
    ids = {entry.entry_id for entry in quest.entries}
    if not ids:
        return QuestFindings((), (), ())
    if start not in ids:
        start = quest.entries[0].entry_id
    links: dict[int, set[int]] = defaultdict(set)
    for transition in index.transitions(quest.tag):
        if transition.src in ids and transition.dst in ids:
            links[transition.src].add(transition.dst)
    seen: set[int] = set()
    todo = [start]
    while todo:
        stage = todo.pop()
        if stage in seen:
            continue
        seen.add(stage)
        todo.extend(links[stage] - seen)
    writes = {e.stage for e in index.for_quest(quest.tag) if e.writes}
    return QuestFindings(
        tuple(entry.entry_id for entry in quest.entries if not entry.end and not links[entry.entry_id]),
        tuple(entry.entry_id for entry in quest.entries if entry.entry_id not in seen),
        tuple(entry.entry_id for entry in quest.entries if entry.entry_id not in writes),
    )


class QuestSimulator:
    def __init__(self, quest: JournalQuestRecord, index: EvidenceIndex | None,
                 dialogues: Iterable[DialoguePreview] = (), failed: int = 0) -> None:
        self.quest = quest
        self.index = index
        self.dialogues = tuple(dialogues)
        self.failed = failed
        self.globals: dict[str, int | bool | str] = {}
        self.stage = 0
        self._known_stages = {entry.entry_id for entry in quest.entries}

    def set_stage(self, stage: int) -> None:
        if stage not in self._known_stages and stage != 0:
            raise ValueError(f"Stage {stage} is absent from the journal.")
        self.stage = stage

    def set_global(self, name: str, value: str) -> None:
        name, value = name.strip().casefold(), value.strip()
        if not name:
            raise ValueError("Enter a global name.")
        if value.casefold() in {"true", "false"}:
            self.globals[name] = value.casefold() == "true"
        else:
            try:
                self.globals[name] = int(value)
            except ValueError:
                self.globals[name] = value

    def reset(self) -> None:
        self.stage = 0
        self.globals.clear()

    def _update_conditions(self, preview: DialoguePreview) -> None:
        preview.conditions.state.globals = self.globals
        preview.conditions.state.plot = {self.quest.tag.casefold(): self.stage}

    def events(self) -> tuple[PreviewEvent, ...]:
        if self.index is None:
            return ()
        refs = self.index.for_quest(self.quest.tag)
        by_dialogue: dict[tuple[Resource, str], list[Evidence]] = defaultdict(list)
        events: set[PreviewEvent] = set()
        for ref in refs:
            if ref.resource.kind == _NCS:
                if ref.kind == "NCS condition":
                    continue
                target = ref.stage if ref.writes and ref.stage in self._known_stages else None
                events.add(PreviewEvent("Manual trigger" if target is not None else "Unverified",
                                       f"{ref.module} · {ref.file}", ref.detail, target))
            else:
                by_dialogue[ref.resource, ref.node].append(ref)
        for preview in self.dialogues:
            self._update_conditions(preview)
            reachable = preview.reachable()
            for node_key, certain in reachable.items():
                node = preview.nodes[node_key]
                matches = by_dialogue[preview.resource, node_key]
                # Include reached lines, and distinguish their attached actions from
                # independently callable scripts. Nothing is executed here.
                status = "Reachable" if certain else "Possible"
                source = f"{preview.resource.module} · {preview.resource.file} / {node_key}"
                text = node.text.strip() or "(No spoken text)"
                written = [ref for ref in matches if ref.writes and ref.stage in self._known_stages]
                if written:
                    for ref in written:
                        events.add(PreviewEvent(status, f"{source} → Stage {ref.stage}",
                                               f"{text}\n{ref.detail}", ref.stage))
                else:
                    events.add(PreviewEvent(status, source, text))
                for script in node.scripts:
                    events.add(PreviewEvent(status, f"{source} · {script}.ncs", "Action attached to this dialogue node."))
                for link in node.links:
                    for condition in link.conditions:
                        events.add(PreviewEvent(status, f"{source} · {condition.script}.ncs",
                                                f"Condition consulted for link to {link.target}."))
        order = {"Reachable": 0, "Possible": 1, "Manual trigger": 2, "Unverified": 3}
        return tuple(sorted(events, key=lambda e: (order[e.status], e.target is None, e.label, e.detail)))

    def step(self, event: PreviewEvent) -> None:
        if event.target is None:
            raise ValueError("Select a journal-write event with a destination stage.")
        if event not in self.events():
            raise ValueError("That event is no longer available in the preview.")
        self.set_stage(event.target)

    def summary(self) -> str:
        completed = any(e.entry_id == self.stage and e.end for e in self.quest.entries)
        state = f"Preview stage {self.stage}" + (" · Complete" if completed else "")
        if self.index is None:
            return state + "\nNo evidence index. Stage and global edits are preview-only."

        def ids(values):
            return ", ".join(map(str, values)) if values else "none"

        findings = assess(self.quest, self.index, self.stage)
        current = self.stage if self.stage in self._known_stages else (
            self.quest.entries[0].entry_id if self.quest.entries else 0)
        result = (
            f"{state}\n"
            f"Dead ends (non-completion stages without an indexed outgoing path): {ids(findings.dead_ends)}\n"
            f"Unreachable from stage {current} by indexed paths: {ids(findings.unreachable)}\n"
            f"No confirmed write: {ids(findings.missing_writes)}\n"
            "Possible = unknown condition; manual trigger = runtime event not established. "
            "Unset values use preview defaults; script side effects are not executed. "
            "Results describe indexed evidence, not complete engine reachability."
        )
        if self.failed:
            result += f"\n{self.failed} dialogue resources could not be previewed."
        if self.index.failures:
            result += f"\n{self.index.failures} index resources were unreadable."
        return result


def prepare_simulator(manager, game: str, quest: JournalQuestRecord,
                      index: EvidenceIndex | None) -> QuestSimulator:
    if not index:
        return QuestSimulator(quest, index)
    folder = _game_folder(manager, game)
    talktable_path = _child(folder, "dialog.tlk")
    talktable = TalkTable(talktable_path) if talktable_path else None

    @lru_cache(maxsize=4096)
    def text(ref: int) -> str:
        try:
            return talktable.string(ref) if talktable else ""
        except (OSError, ValueError, IndexError):
            return ""

    @lru_cache(maxsize=4096)
    def condition_source(resource: Resource) -> str:
        from pykotor.resource.formats.ncs import read_ncs
        from src.core.scripting.ncs_decompiler import decompile_ncs_source

        try:
            data = resource.load(manager, game)
            if data and len(data) <= 32_768:
                ncs = read_ncs(data)
                if len(ncs.instructions) <= 2500:
                    try:
                        source = decompile_ncs_source(ncs, game=game)
                    except Exception:
                        source = ""
                    return _simple_condition(ncs, game) or source.replace("GetScriptStringParameter(", "GetScriptString(")
        except Exception:
            pass
        return ""

    previews = []
    failed = 0
    for resource in index.dialogues(quest.tag):
        try:
            data = resource.load(manager, game)
            if not data:
                raise ValueError("Dialogue unavailable")
            preview = DialoguePreview.load(resource, data, text)
            sources = {}
            for script in preview.condition_scripts():
                if source := index.script(resource, script):
                    sources[script] = condition_source(source)
            preview.conditions = Conditions(sources)
            previews.append(preview)
        except Exception:
            failed += 1
    return QuestSimulator(quest, index, previews, failed)
