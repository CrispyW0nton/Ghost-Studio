"""Read a dialogue graph from its original GFF and preview its branches."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Callable

from pykotor.resource.formats.gff import GFFContent, GFFStruct, bytes_gff, read_gff

from src.core.modules.map_studio_pie_dialogue import _localized_text


def resref(value: object) -> str:
    name = str(value or "").strip().casefold()
    return "" if name in {"****", "null"} else name


@dataclass(frozen=True, slots=True)
class Condition:
    script: str
    parameters: tuple[int, int, int, int, int, str]
    negated: bool

    @property
    def key(self) -> tuple[str, tuple[int, int, int, int, int, str]]:
        return self.script, self.parameters


@dataclass(frozen=True, slots=True)
class Link:
    target: str
    conditions: tuple[Condition, ...]
    either: bool


@dataclass(frozen=True, slots=True)
class Node:
    key: str
    struct: GFFStruct
    text: str
    tlk_voice: str
    links: tuple[Link, ...]

    @property
    def speaker(self) -> str:
        return self.struct.acquire("Speaker", "") or (
            "Player" if self.key.startswith("R") else "Conversation owner"
        )

    @property
    def voice(self) -> str:
        return resref(self.struct.acquire("VO_ResRef", "")) or self.tlk_voice

    @property
    def sound(self) -> str:
        return resref(self.struct.acquire("Sound", ""))

    @property
    def scripts(self) -> tuple[str, ...]:
        return tuple(name for label in ("Script", "Script2")
                     if (name := resref(self.struct.acquire(label, ""))))


def _links(struct: GFFStruct, field_name: str, prefix: str) -> tuple[Link, ...]:
    links = []
    for row in struct.acquire(field_name, []):
        conditions = []
        for active, suffix, string_suffix, negate in (
            ("Active", "", "A", "Not"), ("Active2", "b", "B", "Not2")
        ):
            script = resref(row.acquire(active, ""))
            if script:
                parameters = tuple(int(row.acquire(f"Param{i}{suffix}", 0)) for i in range(1, 6))
                parameters += (str(row.acquire(f"ParamStr{string_suffix}", "")),)
                conditions.append(Condition(script, parameters, bool(row.acquire(negate, 0))))
        links.append(Link(f"{prefix}{row.acquire('Index', -1)}", tuple(conditions),
                          bool(row.acquire("Logic", 0))))
    return tuple(links)


class Dialogue:
    def __init__(
        self, payload: bytes, text: Callable[[int], str] | None = None,
        voice: Callable[[int], str] | None = None,
    ) -> None:
        self.gff = read_gff(payload)
        if self.gff.content != GFFContent.DLG:
            raise ValueError("Expected a DLG resource.")
        self.nodes: dict[str, Node] = {}
        self.starters = _links(self.gff.root, "StartingList", "E")
        for prefix, field_name, links_name, target in (
            ("E", "EntryList", "RepliesList", "R"), ("R", "ReplyList", "EntriesList", "E")
        ):
            for index, struct in enumerate(self.gff.root.acquire(field_name, [])):
                key = f"{prefix}{index}"
                localized = struct.acquire("Text", None)
                stringref = getattr(localized, "stringref", -1)
                self.nodes[key] = Node(key, struct, _localized_text(localized, text),
                                       voice(stringref) if voice and stringref >= 0 else "",
                                       _links(struct, links_name, target))

    def to_bytes(self) -> bytes:
        return bytes(bytes_gff(self.gff))

    def reachable(self, states: "Conditions | None" = None) -> set[str]:
        seen: set[str] = set()
        todo = list(self.starters)
        while todo:
            link = todo.pop()
            if link.target in seen or link.target not in self.nodes:
                continue
            if states is not None and states.link(link)[0] is False:
                continue
            seen.add(link.target)
            todo.extend(self.nodes[link.target].links)
        return seen

    def condition_scripts(self) -> set[str]:
        links = (*self.starters, *(link for node in self.nodes.values() for link in node.links))
        return {condition.script for link in links for condition in link.conditions}


@dataclass(slots=True)
class PreviewState:
    globals: dict[str, int | bool | str] = field(default_factory=dict)
    party: set[int] = field(default_factory=set)
    plot: dict[str, int] = field(default_factory=dict)


_RETURN = re.compile(r"int StartingConditional\s*\(\s*\)\s*\{\s*return\s+([^;]+);\s*\}")
_VALUE = r'(?:-?\d+|TRUE|FALSE|"(?:[^"\\]|\\.)*"|GetScript(?:String|Parameter)\(\s*[1-5]?\s*\))'
_PREDICATE = re.compile(
    rf"(!\s*)?(GetGlobalBoolean|GetGlobalNumber|GetGlobalString|GetIsNPCPartyMember|"
    rf"IsNPCPartyMember|GetJournalEntry)\(\s*({_VALUE})\s*\)"
    rf"(?:\s*(==|!=|>=|<=|>|<)\s*({_VALUE}))?"
)


def _literal(token: str, condition: Condition) -> int | str | None:
    if token == "TRUE":
        return 1
    if token == "FALSE":
        return 0
    if token.startswith('"'):
        import json

        try:
            return json.loads(token)
        except ValueError:
            return None
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if re.fullmatch(r"GetScriptString\(\s*\)", token):
        return condition.parameters[-1]
    if match := re.fullmatch(r"GetScriptParameter\(\s*([1-5])\s*\)", token):
        return condition.parameters[int(match[1]) - 1]
    return None


def _predicate(source: str, state: PreviewState, condition: Condition) -> bool | None:
    match = _RETURN.fullmatch(source.strip())
    if not match:
        return None
    expression = match[1].strip()
    if expression in {"0", "1", "TRUE", "FALSE"}:
        return expression in {"1", "TRUE"}
    check = _PREDICATE.fullmatch(expression)
    if not check:
        return None
    negate, name, argument, operation, expected = check.groups()
    argument = _literal(argument, condition)
    if name in {"GetIsNPCPartyMember", "IsNPCPartyMember"} and isinstance(argument, int):
        value = argument in state.party
    elif name == "GetJournalEntry" and isinstance(argument, str):
        value = state.plot.get(argument.casefold(), 0)
    elif name.startswith("GetGlobal") and isinstance(argument, str):
        default = "" if name == "GetGlobalString" else 0
        value = state.globals.get(argument.casefold(), default)
        if isinstance(value, str) != isinstance(default, str):
            return None
    else:
        return None
    if negate:
        if name == "GetGlobalString":
            return None
        value = not value
    if not operation:
        return bool(value) if not isinstance(value, str) else None
    other = _literal(expected, condition)
    if other is None or isinstance(value, str) != isinstance(other, str):
        return None
    import operator

    compare = {"==": operator.eq, "!=": operator.ne, ">": operator.gt, "<": operator.lt,
               ">=": operator.ge, "<=": operator.le}
    return compare[operation](value, other)


def decompile_conditions(
    dialogue: Dialogue, load: Callable[[str], bytes | None], game: str,
) -> dict[str, str]:
    from pykotor.resource.formats.ncs import read_ncs

    from src.core.scripting.ncs_decompiler import decompile_ncs_source

    sources = {}
    for name in sorted(dialogue.condition_scripts()):
        try:
            if payload := load(name):
                sources[name] = decompile_ncs_source(read_ncs(payload), game=game)
        except (Exception, RecursionError):
            # A retailer-specific or unsupported program requires a manual answer.
            continue
    return sources


class Conditions:
    def __init__(self, sources: dict[str, str]) -> None:
        self.sources = sources
        self.state = PreviewState()
        self.answers: dict[tuple[str, tuple[int, int, int, int, int, str]], bool] = {}

    def link(self, link: Link) -> tuple[bool | None, tuple[Condition, ...]]:
        unknown = []
        for condition in link.conditions:
            value = self.answers.get(condition.key)
            if value is None:
                value = _predicate(self.sources.get(condition.script, ""), self.state, condition)
            if value is None:
                unknown.append(condition)
            elif (value != condition.negated) == link.either:
                return link.either, ()
        return (None, tuple(unknown)) if unknown else (not link.either or not link.conditions, ())


@dataclass(frozen=True, slots=True)
class Branch:
    owner: str
    target: str
    available: bool | None
    unknown: tuple[Condition, ...]


@dataclass(frozen=True, slots=True)
class Step:
    node: Node
    branches: tuple[Branch, ...]
    selected: int


@dataclass(frozen=True, slots=True)
class Route:
    steps: tuple[Step, ...]
    starters: tuple[Branch, ...]
    selected_start: int
    end: str


def build_route(dialogue: Dialogue, choices: dict[str, int], states: Conditions | None = None) -> Route:
    def branches(owner: str, links: tuple[Link, ...]) -> tuple[Branch, ...]:
        result = []
        for link in links:
            value, unknown = states.link(link) if states else (True, ())
            if link.target in dialogue.nodes:
                result.append(Branch(owner, link.target, value, unknown))
        return tuple(result)

    def choose(owner: str, options: tuple[Branch, ...]) -> int:
        picked = choices.get(owner, -1)
        if 0 <= picked < len(options) and options[picked].available is not False:
            return picked
        return next((i for i, branch in enumerate(options) if branch.available is True),
                    next((i for i, branch in enumerate(options) if branch.available is None), -1))

    starters = branches("", dialogue.starters)
    selected_start = choose("", starters)
    current = starters[selected_start].target if selected_start >= 0 else ""
    steps: list[Step] = []
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        node = dialogue.nodes[current]
        options = branches(current, node.links)
        selected = choose(current, options)
        steps.append(Step(node, options, selected))
        current = options[selected].target if selected >= 0 else ""
    end = f"Loop returns to {current}" if current else "End of route"
    if not steps:
        end = "No available starter"
    elif not current and steps[-1].branches:
        end = "No available branch"
    return Route(tuple(steps), starters, selected_start, end)
