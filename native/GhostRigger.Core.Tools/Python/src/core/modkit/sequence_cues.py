"""Non-destructive timeline cues. Times are seconds relative to a dialogue node."""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, replace

LIGHTING = {"Dawn": 6.0, "Noon": 12.0, "Sunset": 17.5, "Midnight": 0.0}
EFFECTS = {
    "Monochrome": dict(grade_enabled=True, saturation=0.0),
    "Vignette": dict(grade_enabled=True, vignette=0.8),
    "Overexpose": dict(grade_enabled=True, exposure=2.0),
    "Mist": dict(fog_enabled=True, distance_density=0.06),
}
TRACKS = ("Sound", "Music", "Lighting", "Effect")


@dataclass(frozen=True)
class Cue:
    node: str
    track: str
    value: str
    delay: float = 0.0
    duration: float = 0.0

    def __post_init__(self):
        if not isinstance(self.node, str) or not self.node or self.track not in TRACKS:
            raise ValueError("Unknown cue node or track.")
        if not isinstance(self.value, str):
            raise ValueError("A cue needs a text value.")
        options = {"Lighting": LIGHTING, "Effect": EFFECTS}.get(self.track)
        if options is not None:
            if self.value not in options:
                raise ValueError(f"Unknown {self.track} preset.")
        elif not re.fullmatch(r"[\w-]{1,64}", self.value, re.ASCII):
            raise ValueError("Enter an audio resource name without a path or extension.")
        for seconds in (self.delay, self.duration):
            if type(seconds) not in (int, float) or not 0 <= seconds <= 86400 or not math.isfinite(seconds):
                raise ValueError("Cue times must be between 0 and 86400 seconds.")


@dataclass(frozen=True)
class Interval:
    track: str
    value: str
    start: float
    end: float
    node: str


def schedule(shots, cues: tuple[Cue, ...]) -> tuple[Interval, ...]:
    """Recompute on branch changes. Duration zero means through the end of this shot."""
    by_node = {(cue.node, cue.track): cue for cue in cues}
    result = []
    for shot in shots:
        node = shot.node
        end = shot.start + shot.duration
        if node.voice:
            result.append(Interval("Voice", node.voice, shot.start, end, node.key))
        for track in TRACKS:
            cue = by_node.get((node.key, track))
            if cue:
                start = shot.start + cue.delay
                if start >= end:
                    continue
                stop = start + cue.duration if cue.duration else end
                result.append(Interval(track, cue.value, start, stop, node.key))
            elif track == "Sound" and node.sound and node.sound.casefold() != node.voice.casefold():
                result.append(Interval(track, node.sound, shot.start, end, node.key))
    # Later cues take over a lane permanently, even after a seek or a loop.
    limit = shots[-1].start + shots[-1].duration if shots else 0.0
    next_start = {}
    for index in reversed(range(len(result))):
        cue = result[index]
        result[index] = replace(cue, end=min(cue.end, next_start.get(cue.track, limit)))
        next_start[cue.track] = cue.start
    return tuple(result)


def stage_look(original, lighting: str, effect: str):
    changes = dict(EFFECTS.get(effect, {}))
    if lighting:
        changes.update(time_enabled=True, time_hours=LIGHTING[lighting])
    return replace(original, **changes) if changes else original


def write_cues(game, source, cues) -> bytes:
    data = {"version": 1, "game": game, "dialogue": source.name, "module": source.module,
            "cues": [asdict(cue) for cue in cues]}
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def read_cues(data: bytes, game, source, nodes) -> tuple[Cue, ...]:
    doc = json.loads(data)
    if (not isinstance(doc, dict) or doc.get("version") != 1 or doc.get("game") != game
            or doc.get("dialogue") != source.name or doc.get("module") != source.module
            or not isinstance(doc.get("cues"), list)):
        raise ValueError("This preview file belongs to another conversation or version.")
    cues = tuple(Cue(**row) for row in doc["cues"])
    if any(cue.node not in nodes for cue in cues):
        raise ValueError("The dialogue is missing a referenced node.")
    if len({(cue.node, cue.track) for cue in cues}) != len(cues):
        raise ValueError("A shot can only start one cue per track.")
    return cues
