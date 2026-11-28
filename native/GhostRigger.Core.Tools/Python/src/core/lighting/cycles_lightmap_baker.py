"""Cycles lightmap bake for the ``rootway_v2`` profile: headless Blender bakes linear diffuse light (direct + indirect)
into each target's UV2, Ghost reduces, filters and encodes it (``lightmap_rootway``).

Blender is found from ``settings.blender_executable``, then ``GHOST_BLENDER``, then a standard install
(``Blender Foundation/Blender <version>``, preferring ``ROOTWAY_BLENDER_VERSIONS``).  The GPU is used only when none of
the lock files in ``settings.gpu_lock_paths`` / ``GHOST_GPU_LOCKS`` (``;``-separated) exists; otherwise the bake runs on
the CPU and says so.  Linear results are cached by a hash of geometry, lights and bake settings, so an unchanged room
is reused and a room whose meshes or lights changed is baked again (gain and ambient apply at encode and never force a
re-bake).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import numpy as np

from . import lightmap_rootway as rw

JOB_SCRIPT = Path(__file__).with_name("cycles_lightmap_job_blender.py")
ROOTWAY_BLENDER_VERSIONS = ("5.3", "4.5", "5.2", "5.1", "5.0", "4.4", "4.3", "4.2")
DONE_LINE = "GHOST CYCLES BAKE DONE"
# Watts per unit of authored intensity: a diffuse bake of 1.0 at 1 m from a point light facing the surface.
# Measured with cycles_lightmap_job_blender.py (power_per_unit=1, 1 m, normal incidence).
POWER_PER_UNIT = 4.0 * np.pi * np.pi
CACHE_VERSION = "rootway_v2.2"


@dataclass
class CyclesBakeMesh:
    """One mesh of the bake scene in world space.  ``uv2`` (per vertex) is required for targets."""

    name: str
    vertices: np.ndarray
    faces: np.ndarray
    normals: np.ndarray | None = None
    uv2: np.ndarray | None = None
    albedo: tuple[float, float, float] = (0.5, 0.5, 0.5)
    alpha: float = 1.0
    cast_shadow: bool = True
    selfillum: tuple[float, float, float] = (0.0, 0.0, 0.0)
    emits: bool = False
    target: bool = False


@dataclass
class CyclesLightmap:
    name: str
    linear: np.ndarray            # (res, res, 3) linear diffuse light after reduction and filtering
    coverage: np.ndarray          # (res, res) texels owned by a triangle (any sub-texel covered)
    texel_island: np.ndarray      # (res, res) island id per covered texel at the final size, -1 elsewhere
    cached: bool = False
    device: str = ""
    messages: list[str] = field(default_factory=list)


def resolve_blender(explicit: str = "") -> str:
    for candidate in (explicit, os.environ.get("GHOST_BLENDER", "")):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    roots = [Path(os.environ.get(k, "")) / "Blender Foundation" for k in ("ProgramFiles", "ProgramW6432") if os.environ.get(k)]
    found: dict[str, Path] = {}
    for root in roots:
        if root.is_dir():
            for d in root.iterdir():
                exe = d / "blender.exe"
                if exe.is_file() and d.name.lower().startswith("blender "):
                    found[d.name.split(" ", 1)[1]] = exe
    for version in ROOTWAY_BLENDER_VERSIONS:
        if version in found:
            return str(found[version])
    if found:
        return str(found[sorted(found)[-1]])
    raise FileNotFoundError("No Blender found for the rootway_v2 Cycles bake; set blender_executable or GHOST_BLENDER.")


def gpu_locked(lock_paths: Sequence[str]) -> str:
    paths = [p for p in lock_paths if p] + [p for p in os.environ.get("GHOST_GPU_LOCKS", "").split(";") if p]
    for p in paths:
        if Path(p).exists():
            return p
    return ""


def _job_hash(meshes: Sequence[CyclesBakeMesh], lights: Sequence[dict], params: dict) -> str:
    h = hashlib.sha256(CACHE_VERSION.encode())
    h.update(json.dumps(params, sort_keys=True).encode())
    h.update(json.dumps(list(lights), sort_keys=True, default=float).encode())
    for m in meshes:
        h.update(json.dumps([m.name, m.albedo, m.alpha, m.cast_shadow, m.selfillum, m.emits, m.target], default=float).encode())
        for arr in (m.vertices, m.faces, m.normals, m.uv2):
            if arr is not None:
                h.update(np.ascontiguousarray(np.asarray(arr, dtype=np.float32)).tobytes())
    return h.hexdigest()[:24]


class CyclesLightmapBaker:
    def __init__(self, cache_dir: str | Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.last_log = ""

    def bake(self, meshes: Sequence[CyclesBakeMesh], lights: Sequence[dict], settings) -> dict[str, CyclesLightmap]:
        res = int(settings.resolution)
        ss = max(1, int(getattr(settings, "rootway_supersample", 2)))
        margin = max(1, int(getattr(settings, "padding_pixels", 8)))
        params = {
            "resolution": res,
            "supersample": ss,
            "samples": int(getattr(settings, "rootway_samples", 192)),
            "bounces": int(getattr(settings, "rootway_bounces", 4)),
            "margin": margin,
            "denoise": bool(getattr(settings, "rootway_denoise", True)),
            "selfillum_emit_strength": float(getattr(settings, "rootway_selfillum_emit_strength", 1.0)),
        }
        key = _job_hash(meshes, lights, params)
        cache_dir = self.cache_dir or Path(getattr(settings, "rootway_cache_dir", "") or (Path(settings.output_dir_path()) / "rootway_cache"))
        cache_file = cache_dir / f"{key}.npz"
        targets = [i for i, m in enumerate(meshes) if m.target]
        out: dict[str, CyclesLightmap] = {}
        if bool(getattr(settings, "rootway_reuse", True)) and cache_file.is_file():
            with np.load(cache_file) as npz:          # copy out and close: Windows keeps an open npz locked
                data = {k: npz[k] for k in npz.files}
            for i in targets:
                m = meshes[i]
                out[m.name] = CyclesLightmap(m.name, data[f"L{i}"].astype(np.float32), data[f"C{i}"], data[f"I{i}"], cached=True,
                                             device=str(data["device"]), messages=[f"rootway_v2: reused cached bake {key}"])
            return out

        bake_res = res * ss
        lock = gpu_locked(tuple(getattr(settings, "gpu_lock_paths", ()) or ()))
        device = "CPU" if (lock or not bool(getattr(settings, "use_gpu_acceleration", True))) else "GPU"
        meta = {
            "bake_resolution": bake_res,
            "samples": params["samples"],
            "bounces": params["bounces"],
            "margin_pixels": margin * ss,
            "device": device,
            "gpu_name": str(getattr(settings, "rootway_gpu_name", "") or ""),
            "power_per_unit": float(POWER_PER_UNIT),
            "selfillum_emit_strength": params["selfillum_emit_strength"],
            "meshes": [
                {"name": m.name, "albedo": [float(c) for c in m.albedo], "alpha": float(m.alpha), "cast_shadow": bool(m.cast_shadow),
                 "selfillum": [float(c) for c in m.selfillum], "emits": bool(m.emits), "target": bool(m.target)}
                for m in meshes
            ],
            "lights": list(lights),
        }
        arrays = {"meta": np.array(json.dumps(meta))}
        for i, m in enumerate(meshes):
            arrays[f"v{i}"] = np.asarray(m.vertices, dtype=np.float32)
            arrays[f"f{i}"] = np.asarray(m.faces, dtype=np.int32)
            if m.normals is not None and len(m.normals) == len(m.vertices):
                arrays[f"n{i}"] = np.asarray(m.normals, dtype=np.float32)
            if m.target:
                if m.uv2 is None or len(m.uv2) != len(m.vertices):
                    raise ValueError(f"{m.name}: a bake target needs a per-vertex UV2 stream.")
                arrays[f"uv{i}"] = np.asarray(m.uv2, dtype=np.float32)
        blender = resolve_blender(str(getattr(settings, "blender_executable", "") or ""))
        timeout = float(getattr(settings, "rootway_timeout_seconds", 1800))
        with tempfile.TemporaryDirectory(prefix="ghost_rootway_") as tmp:
            job, result = Path(tmp) / "job.npz", Path(tmp) / "out.npz"
            np.savez(job, **arrays)
            cmd = [blender, "-b", "--factory-startup", "--python-exit-code", "1", "--python", str(JOB_SCRIPT), "--", str(job), str(result)]
            t0 = time.time()
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
            self.last_log = (proc.stdout or "")[-4000:] + (proc.stderr or "")[-2000:]
            if DONE_LINE not in (proc.stdout or "") or not result.is_file():
                tail = "\n".join(self.last_log.strip().splitlines()[-12:])
                raise RuntimeError(f"Cycles lightmap bake failed (exit {proc.returncode}); no '{DONE_LINE}' line:\n{tail}")
            with np.load(result) as npz:              # copy out and close before the temp folder is removed
                data = {k: npz[k] for k in npz.files}
            used = str(data["device"])
            seconds = time.time() - t0
            for i in targets:
                m = meshes[i]
                E_ss = np.asarray(data[f"E{i}"], dtype=np.float32)
                cov_ss = rw.triangle_texel_map(m.uv2, m.faces, bake_res) >= 0
                E, cov = rw.reduce_supersampled(E_ss, cov_ss, ss)
                islands = rw.face_islands(np.asarray(m.faces), m.uv2)
                tmap = rw.triangle_texel_map(m.uv2, m.faces, res)
                texel_island = np.where(tmap >= 0, islands[np.clip(tmap, 0, None)], -1).astype(np.int32)
                # texels covered only at the bake size (thin triangles) belong to the island of their nearest owner
                if cov.any() and (cov & (texel_island < 0)).any():
                    texel_island = rw.nearest_fill(texel_island[..., None].astype(np.float32).repeat(3, 2),
                                                   texel_island >= 0, 2)[..., 0].round().astype(np.int32)
                    texel_island[~cov] = -1
                if params["denoise"]:
                    E = rw.island_denoise(E, texel_island)
                E = rw.nearest_fill(E, cov, margin)
                msg = [f"rootway_v2: Cycles {used} bake, {params['samples']} samples, {ss}x supersample, {seconds:.0f} s"
                       + (f"; GPU lock {lock} held, baked on the CPU" if lock else "")]
                out[m.name] = CyclesLightmap(m.name, E, cov, texel_island, device=used, messages=msg)
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            pack = {"device": np.array(next(iter(out.values())).device if out else "")}
            for i in targets:
                lm = out[meshes[i].name]
                pack[f"L{i}"], pack[f"C{i}"], pack[f"I{i}"] = lm.linear.astype(np.float16), lm.coverage, lm.texel_island
            np.savez_compressed(cache_file, **pack)
        except OSError:
            pass
        return out


__all__ = ("CyclesBakeMesh", "CyclesLightmap", "CyclesLightmapBaker", "POWER_PER_UNIT", "resolve_blender", "gpu_locked")
