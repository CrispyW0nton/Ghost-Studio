"""Named, versioned editor-preview looks. No game files are changed."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from src.core.rendering.renderer_settings import LookSettings


DEFAULT = LookSettings()
BUILTINS: dict[str, LookSettings] = {
    "Retail": DEFAULT,
    "Clear day": replace(DEFAULT, time_enabled=True, time_hours=12, ao_enabled=True,
                         fxaa_enabled=True, grade_enabled=True, contrast=1.06, saturation=1.08),
    "Golden hour": replace(DEFAULT, time_enabled=True, time_hours=17.5, ao_enabled=True,
                           fxaa_enabled=True, grade_enabled=True, exposure=0.25,
                           tint=(1.0, 0.83, 0.62), tint_strength=0.32, contrast=1.08, vignette=0.18,
                           fog_enabled=True, distance_density=0.008, height_density=0.01,
                           fog_color=(0.86, 0.63, 0.43), shafts_enabled=True),
    "Night": replace(DEFAULT, time_enabled=True, time_hours=0, fxaa_enabled=True,
                     grade_enabled=True, exposure=-0.35, tint=(0.57, 0.73, 1.0),
                     tint_strength=0.32, saturation=0.78, vignette=0.25),
    "Swamp": replace(DEFAULT, time_enabled=True, time_hours=8, ao_enabled=True,
                     fxaa_enabled=True, grade_enabled=True, saturation=0.82,
                     tint=(0.68, 0.93, 0.67), tint_strength=0.3, fog_enabled=True,
                     distance_density=0.035, height_density=0.16, height_base=1.2,
                     fog_color=(0.36, 0.48, 0.31)),
    "Sith tomb": replace(DEFAULT, ao_enabled=True, ao_strength=1.1, fxaa_enabled=True,
                         grade_enabled=True, exposure=-0.25, contrast=1.17, saturation=0.75,
                         tint=(1.0, 0.66, 0.48), tint_strength=0.22, vignette=0.45,
                         fog_enabled=True, distance_density=0.015, height_density=0.035,
                         fog_color=(0.34, 0.18, 0.14)),
    "Space station": replace(DEFAULT, ao_enabled=True, fxaa_enabled=True, grade_enabled=True,
                             contrast=1.12, saturation=0.8, tint=(0.70, 0.86, 1.0),
                             tint_strength=0.24, vignette=0.1),
}


def load_presets(directory: Path) -> tuple[dict[str, LookSettings], list[str]]:
    presets = dict(BUILTINS)
    errors = []
    for path in sorted(directory.glob("*.json"), key=lambda p: p.name.casefold()):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            name = data["name"]
            if data["version"] != 1 or not isinstance(name, str) or not name.strip():
                raise ValueError("Invalid preset header")
            if not isinstance(data["look"], dict):
                raise ValueError("Invalid look settings")
            if name.casefold() in {key.casefold() for key in presets}:
                raise ValueError("Duplicate preset name")
            presets[name] = LookSettings.from_dict(data["look"])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"{path.name}: {exc}")
    return presets, errors


def save_preset(directory: Path, name: str, look: LookSettings) -> Path:
    name = name.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}", name):
        raise ValueError("Use 1–64 letters, numbers, spaces, hyphens or underscores.")
    if name.casefold() in {key.casefold() for key in BUILTINS}:
        raise ValueError("Choose a name other than a built-in preset.")
    directory.mkdir(parents=True, exist_ok=True)
    existing, _ = load_presets(directory)
    if name.casefold() in {key.casefold() for key in existing}:
        raise ValueError("That preset name already exists.")
    path = directory / f"{name}.json"
    data = json.dumps({"version": 1, "name": name, "look": look.to_dict()}, indent=2, allow_nan=False)
    with path.open("x", encoding="utf-8") as file:
        file.write(data + "\n")
    return path
