"""Evidence-led quest preview with an isolated NWScript VM."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
import json
from typing import Callable, Iterable

from pykotor.extract.talktable import TalkTable
from pykotor.resource.formats.gff import GFFContent, read_gff
from pykotor.resource.formats.ncs import read_ncs

from src.core.modules.map_studio_pie_dialogue import _localized_text
from src.core.modules.map_studio_pie_nwscript_vm import (
    MapStudioPIEScriptContext, NCSExecutionError, NCSVirtualMachine, _function_table,
)
from src.core.scripting.data_authoring import JournalQuestRecord
from .dialogue_sim import Condition, Conditions, Link, resref
from .quest_graph import EvidenceIndex, Resource, _NCS, _child, _game_folder, dialogue_actions


_GlobalValue = int | bool | str
_Parameters = tuple[int, int, int, int, int, str]
_DEFAULT_PARAMETERS: _Parameters = (0, 0, 0, 0, 0, "")
_GLOBAL_TYPES = {"Number": int, "Boolean": bool, "String": str}
_GLOBALS = {f"{verb}Global{kind}": (verb, value_type)
            for kind, value_type in _GLOBAL_TYPES.items() for verb in ("Get", "Set")}
_GLOBALS["IncrementGlobalNumber"] = "Increment", int
_LOCAL_SETTERS = {"SetLocalBoolean", "SetLocalNumber"}
_PURE_ROUTINES = {"IntToString", "StringToInt", "IntToFloat", "FloatToInt", "GetStringLength",
                  "GetStringLowerCase", "GetStringUpperCase", "GetObjectByTag", "GetTag"}
_PREVIEW_OBJECTS = {"GetFirstPC": 2, "GetPCSpeaker": 2, "GetModule": 3, "GetArea": 4}


@lru_cache(maxsize=2)
def _void_routines(game: str) -> frozenset[str]:
    return frozenset(routine.name for routine in _function_table(game) if routine.returntype.name == "VOID")


@dataclass(frozen=True)
class PreviewEvent:
    status: str
    label: str
    detail: str
    target: int | None = None
    globals: tuple[tuple[str, _GlobalValue], ...] = ()
    journal: tuple[tuple[str, int], ...] = ()
    pictures: tuple[tuple[tuple[str, str], int], ...] = ()

    @property
    def can_step(self) -> bool:
        return (self.status in {"Reachable", "Manual trigger"}
                and bool(self.target is not None or self.globals or self.journal or self.pictures))


@dataclass
class PreviewLine:
    text: str
    actions: tuple[tuple[str, _Parameters], ...]
    links: tuple[Link, ...]
    journal: tuple[str, int] | None = None


def _links(rows, prefix: str, game: str) -> tuple[Link, ...]:
    links = []
    for row in rows:
        conditions = []
        for active, suffix, string_suffix, negate in (
            ("Active", "", "A", "Not"), ("Active2", "b", "B", "Not2")
        ):
            if game == "K1" and active == "Active2":
                break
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
    def load(cls, resource: Resource, payload: bytes, resolve, game: str = "K2") -> "DialoguePreview":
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
                tag = str(node.get("Quest", "") or "").casefold()
                nodes[f"{prefix}{i}"] = PreviewLine(
                    _localized_text(node.get("Text"), resolve),
                    dialogue_actions(node, game),
                    _links(node.get(outgoing, []), target, game),
                    (tag, int(node["QuestEntry"])) if tag and "QuestEntry" in node else None,
                )
        return cls(resource, nodes, _links(gff.root.get("StartingList", []), "E", game), Conditions({}))

    def condition_scripts(self) -> set[str]:
        return {condition.script for links in (self.starters, *(node.links for node in self.nodes.values()))
                for link in links for condition in link.conditions}

    def reachable(self) -> dict[str, bool]:
        """True = known pass; False = possible due to an unsupported predicate."""
        return {key: not dependencies for key, dependencies in self.reachable_conditions().items()}

    def reachable_conditions(self) -> dict[str, tuple[str, ...]]:
        ranks: dict[str, tuple[str, ...]] = {}
        queue = deque((link, ()) for link in self.starters)
        while queue:
            link, dependencies = queue.popleft()
            result, unknown = self.conditions.link(link)
            if result is False or link.target not in self.nodes:
                continue
            rank = tuple(dict.fromkeys((*dependencies, *(condition.script for condition in unknown))))
            if link.target in ranks and (not ranks[link.target] or rank):
                continue
            ranks[link.target] = rank
            queue.extend((child, rank) for child in self.nodes[link.target].links)
        return ranks


class _DialogueActions(MapStudioPIEScriptContext):
    def __init__(self, game: str, load: Callable, globals_: dict[str, _GlobalValue], journal: dict[str, int]) -> None:
        super().__init__(game=game)
        self.load = load
        self.globals = dict(globals_)
        self.journal = dict(journal)
        self.pictures: dict[tuple[str, str], int] = {}
        self.effects: list[str] = []
        self.dependencies: list[str] = []
        self.parameters = _DEFAULT_PARAMETERS
        self.run_script_var = -1
        self.stack: list[str] = []
        self._void = _void_routines(game)

    def object_tag(self, object_id: int) -> str:
        target = self.resolve_object(object_id)
        tag = super().object_tag(target)
        if tag:
            return tag
        return {0: "dialogue owner", 2: "player", 3: "module", 4: "area"}.get(target, str(target))

    def run(self, name: str, parameters: _Parameters, target: int = 0, script_var: int = -1) -> None:
        if name in self.stack or len(self.stack) >= 8:
            raise NCSExecutionError(f"script recursion through {name}.ncs")
        try:
            ncs = self.load(name)
        except (OSError, ValueError, IndexError, TypeError) as exc:
            raise NCSExecutionError(f"{name}.ncs could not be read ({exc})") from exc
        if ncs is None:
            raise NCSExecutionError(f"missing script {name}.ncs")
        previous = self.parameters, self.vm, self.self_object_id, self.run_script_var
        self.parameters, self.self_object_id, self.run_script_var = parameters, target, script_var
        self.stack.append(name)
        start = len(self.result.warnings)
        try:
            NCSVirtualMachine(ncs.instructions, self, instruction_budget=30_000).run()
            if len(self.result.warnings) != start:
                raise NCSExecutionError(self.result.warnings[start].split(": ", 1)[-1])
        finally:
            self.stack.pop()
            self.parameters, self.vm, self.self_object_id, self.run_script_var = previous

    def _write_journal(self, tag: str, stage: int, allow_lower: bool = False) -> None:
        if allow_lower or stage >= self.journal.get(tag, 0):
            self.journal[tag] = stage

    def call(self, name, params, saved_state):
        if name == "GetScriptParameter":
            index = int(params[0])
            if 1 <= index <= 5:
                return self.parameters[index - 1]
            raise NCSExecutionError(f"script parameter {index}")
        if name == "GetScriptStringParameter":
            return self.parameters[5]
        if name == "GetRunScriptVar":
            return self.run_script_var
        if name == "ExecuteScript":
            script = resref(params[0])
            self.run(script, _DEFAULT_PARAMETERS, self.resolve_object(params[1]), int(params[2]))
            return None
        if name in _PREVIEW_OBJECTS:
            return _PREVIEW_OBJECTS[name]
        if name in {"GetLocalBoolean", "GetLocalNumber"}:
            key = self.object_tag(params[0]), int(params[1])
            values = self.result.local_booleans if name == "GetLocalBoolean" else self.result.local_numbers
            if key in values:
                return values[key]
            raise NCSExecutionError(f"{name} on object {key[0] or params[0]}, index {key[1]}")
        if name in _GLOBALS:
            verb, value_type = _GLOBALS[name]
            key = str(params[0]).casefold()
            if verb == "Get":
                value = self.globals.get(key, value_type())
                if type(value) is not value_type:
                    raise NCSExecutionError(f"typed global {key}")
                return value
            value = value_type(params[1])
            if verb == "Increment":
                previous = self.globals.get(key, 0)
                if type(previous) is not int:
                    raise NCSExecutionError(f"numeric global {key}")
                value += previous
            self.globals[key] = value & 255 if value_type is int else value
        elif name == "GetJournalEntry":
            return self.journal.get(str(params[0]).casefold(), 0)
        elif name == "AddJournalQuestEntry":
            self._write_journal(str(params[0]).casefold(), int(params[1]), bool(int(params[2])))
        elif name == "RemoveJournalQuestEntry":
            self.journal[str(params[0]).casefold()] = 0
        elif name == "SetJournalQuestEntryPicture":
            self.pictures[(str(params[0]).casefold(), self.object_tag(params[1]))] = int(params[2])
        elif name in _LOCAL_SETTERS:
            super().call(name, params, saved_state)
        elif name in _PURE_ROUTINES or name == "AssignCommand":
            return super().call(name, params, saved_state)
        elif name not in self._void:
            raise NCSExecutionError(f"{name}({', '.join(map(repr, params))})")
        else:
            self.dependencies.append(f"{self.stack[-1]}.ncs · {name}")
            return None
        args = ", ".join(map(repr, params))
        self.effects.append(f"{self.stack[-1]}.ncs · {name}({args})")
        return None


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
                 dialogues: Iterable[DialoguePreview] = (), failed: int = 0, *, game: str = "K2",
                 script: Callable = lambda _context, _name: None) -> None:
        self.quest = quest
        self.index = index
        self.dialogues = tuple(dialogues)
        self.failed = failed
        self.globals: dict[str, int | bool | str] = {}
        self.journal: dict[str, int] = {}
        self.pictures: dict[tuple[str, str], int] = {}
        self.stage = 0
        self.game, self.script = game, script
        self._known_stages = {entry.entry_id for entry in quest.entries}
        self._events_key = None
        self._events: tuple[PreviewEvent, ...] = ()

    def set_stage(self, stage: int) -> None:
        if stage not in self._known_stages and stage != 0:
            raise ValueError(f"Stage {stage} is absent from the journal.")
        self.stage = stage
        self.journal[self.quest.tag.casefold()] = stage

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
        self.journal.clear()
        self.pictures.clear()

    def _update_conditions(self, preview: DialoguePreview) -> None:
        preview.conditions.state.globals = self.globals
        preview.conditions.state.plot = {**self.journal, self.quest.tag.casefold(): self.stage}

    def _preview_actions(self, preview: DialoguePreview, node: PreviewLine, label: str,
                         status: str, text: str) -> PreviewEvent:
        journal = {**self.journal, self.quest.tag.casefold(): self.stage}
        context = _DialogueActions(self.game, lambda name: self.script(preview.resource, name), self.globals, journal)
        if node.journal is not None:
            context._write_journal(*node.journal)
            context.effects.append(f"Dialogue journal entry {node.journal[0]} → {node.journal[1]}")
        for name, parameters in node.actions:
            start = len(context.effects), len(context.dependencies)
            try:
                context.run(name, parameters)
            except (NCSExecutionError, TypeError, ValueError, OverflowError) as exc:
                context.dependencies.append(f"{name}.ncs · {exc}")
                continue
            if start == (len(context.effects), len(context.dependencies)):
                context.effects.append(f"{name}.ncs ran with no tracked state change")
        changes = tuple((key, value) for key, value in context.globals.items()
                        if key not in self.globals or type(value) is not type(self.globals[key]) or self.globals[key] != value)
        stages = tuple((tag, value) for tag, value in context.journal.items() if journal.get(tag) != value)
        target = dict(stages).get(self.quest.tag.casefold())
        if target not in self._known_stages and target != 0:
            target = None
        dependencies = tuple(f"Depends on {item}" for item in dict.fromkeys(context.dependencies))
        if dependencies and status == "Reachable":
            status = "Possible"
        return PreviewEvent(status, label, "\n".join((text, *context.effects, *dependencies)), target,
                            changes, stages, tuple(context.pictures.items()))

    def events(self) -> tuple[PreviewEvent, ...]:
        if self.index is None:
            return ()
        key = self.stage, tuple((k, type(v), v) for k, v in self.globals.items()), tuple(self.journal.items())
        if key == self._events_key:
            return self._events
        refs = self.index.for_quest(self.quest.tag)
        events: set[PreviewEvent] = set()
        for ref in refs:
            if ref.resource.kind == _NCS:
                if ref.kind == "NCS condition":
                    continue
                target = ref.stage if ref.writes and ref.stage in self._known_stages else None
                events.add(PreviewEvent("Manual trigger" if target is not None else "Unverified",
                                       f"{ref.module} · {ref.file}", ref.detail, target))
        for preview in self.dialogues:
            self._update_conditions(preview)
            for node_key, conditions in preview.reachable_conditions().items():
                node = preview.nodes[node_key]
                status = "Possible" if conditions else "Reachable"
                source = f"{preview.resource.module} · {preview.resource.file} / {node_key}"
                text = node.text.strip() or "(No spoken text)"
                if conditions:
                    text += "\nDepends on " + ", ".join(f"{name}.ncs" for name in conditions)
                events.add(self._preview_actions(preview, node, source, status, text)
                           if node.actions or node.journal else PreviewEvent(status, source, text))
                for link in node.links:
                    for condition in link.conditions:
                        events.add(PreviewEvent(status, f"{source} · {condition.script}.ncs",
                                                f"Condition consulted for link to {link.target}."))
        order = {"Reachable": 0, "Possible": 1, "Manual trigger": 2, "Unverified": 3}
        self._events_key = key
        self._events = tuple(sorted(events, key=lambda e: (order[e.status], not e.can_step, e.label, e.detail)))
        return self._events

    def step(self, event: PreviewEvent) -> None:
        if not event.can_step:
            raise ValueError("Select an event with a confirmed preview state change.")
        if event not in self.events():
            raise ValueError("That event is no longer available in the preview.")
        self.globals.update(event.globals)
        self.journal.update(event.journal)
        self.pictures.update(event.pictures)
        if event.target is not None:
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
            f"No indexed write: {ids(findings.missing_writes)}\n"
            "Possible = unknown condition; manual trigger = runtime event not established. "
            "Unset values use preview defaults. The NWScript sandbox previews tracked state changes. "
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
        return QuestSimulator(quest, index, game=game)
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

    @lru_cache(maxsize=512)
    def program(source: Resource):
        payload = source.load(manager, game)
        return read_ncs(payload) if payload else None

    def load_script(context: Resource, name: str):
        source = index.script(context, name)
        return program(source) if source else None

    previews = []
    failed = 0
    for resource in index.dialogues(quest.tag):
        try:
            data = resource.load(manager, game)
            if not data:
                raise ValueError("Dialogue unavailable")
            preview = DialoguePreview.load(resource, data, text, game)
            sources = {}
            for script in preview.condition_scripts():
                if source := index.script(resource, script):
                    sources[script] = condition_source(source)
            preview.conditions = Conditions(sources)
            previews.append(preview)
        except Exception:
            failed += 1
    return QuestSimulator(quest, index, previews, failed, game=game, script=load_script)
