"""A/B of Map Studio's lightmap bake profiles (legacy vs rootway_v2) on a procedural fixture room.

    python scripts/lighting/map_studio_lightmap_ab.py <out_dir> [--res=256] [--blender=<blender.exe>]
        [--gpu-lock=<lock file>] [--lock-label=<text>]

The fixture is an 8 x 6 x 3.5 m room built in memory (never a game module): floor, ceiling, walls with a 5 cm
baseboard, a 4 cm ledge and three 4 cm pipes (thin UV2 islands at 256 px), a pillar, a crate, a self-illuminated panel
(``panel_g``) and a half see-through grate, lit by three authored room lights.  Both profiles bake every surface
through ``apply_imported_surface_lightmap`` on the same UV2 (the legacy pass generates it, rootway_v2 reuses it).
Outputs: lightmaps per profile, k2look renders (albedo x lightmap x 2), seam / thin-island metrics, ``report.json`` and
``board.jpg``.  ``--gpu-lock``: the 3090 lock file; the harness takes it for the rootway_v2 bake when the GPU is idle
and free, otherwise rootway_v2 bakes on the CPU.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
for project in ("GhostRigger.Core.Workflow", "GhostRigger.Core.Rendering", "GhostRigger.Core.Scene", "GhostRigger.Core.Math"):
    sys.path.insert(0, str(ROOT / "native" / project / "Python"))
sys.path.insert(0, str(ROOT))

from src.core.lighting import lightmap_rootway as rw  # noqa: E402
from src.core.lighting.cycles_lightmap_baker import resolve_blender  # noqa: E402
from src.core.lighting.lightmap_bake_settings import LightmapBakeSettings  # noqa: E402
from src.core.modules.authored_imported_mesh import ImportedMeshRoomPrimitive, ImportedMeshSurface  # noqa: E402
from src.core.modules.authored_module_lighting import AuthoredRoomLight  # noqa: E402
from src.core.modules.authored_module_objects import AuthoredGameplayPlacement, ModuleEntryPoint  # noqa: E402
from src.core.modules.authored_module_project import (  # noqa: E402
    AuthoredModuleMetadata,
    AuthoredModuleProject,
    AuthoredRoomSpec,
)
from src.core.workflow.map_studio_lightmap_apply import apply_imported_surface_lightmap  # noqa: E402

ROOM = "lmab_room"


# ---------------------------------------------------------------------------------------------- fixture geometry
class Part:
    def __init__(self):
        self.v, self.n, self.uv, self.f = [], [], [], []

    def add(self, verts, normals, uvs, faces):
        base = len(self.v)
        self.v += [tuple(map(float, p)) for p in verts]
        self.n += [tuple(map(float, p)) for p in normals]
        self.uv += [tuple(map(float, p)) for p in uvs]
        self.f += [tuple(int(i) + base for i in t) for t in faces]
        return self

    def quad(self, p0, du, dv, nu=1, nv=1):
        p0, du, dv = (np.asarray(x, float) for x in (p0, du, dv))
        nrm = np.cross(du, dv)
        nrm /= np.linalg.norm(nrm)
        lu, lv = np.linalg.norm(du), np.linalg.norm(dv)
        verts, uvs, faces = [], [], []
        for j in range(nv + 1):
            for i in range(nu + 1):
                verts.append(p0 + du * i / nu + dv * j / nv)
                uvs.append((lu * i / nu, lv * j / nv))
        for j in range(nv):
            for i in range(nu):
                a = j * (nu + 1) + i
                faces += [(a, a + 1, a + nu + 2), (a, a + nu + 2, a + nu + 1)]
        return self.add(verts, [nrm] * len(verts), uvs, faces)

    def box(self, lo, hi, skip=()):
        (x0, y0, z0), (x1, y1, z1) = lo, hi
        sx, sy, sz = x1 - x0, y1 - y0, z1 - z0
        sides = {
            "-z": ((x0, y1, z0), (sx, 0, 0), (0, -sy, 0)), "+z": ((x0, y0, z1), (sx, 0, 0), (0, sy, 0)),
            "-y": ((x0, y0, z0), (sx, 0, 0), (0, 0, sz)), "+y": ((x1, y1, z0), (-sx, 0, 0), (0, 0, sz)),
            "-x": ((x0, y1, z0), (0, -sy, 0), (0, 0, sz)), "+x": ((x1, y0, z0), (0, sy, 0), (0, 0, sz)),
        }
        for k, (p, du, dv) in sides.items():
            if k not in skip:
                self.quad(p, du, dv, max(1, int(np.linalg.norm(du) / 1.0)), max(1, int(np.linalg.norm(dv) / 1.0)))
        return self

    def pipe(self, start, length, radius, sides=8):
        verts, norms, uvs, faces = [], [], [], []
        x0, y, z = start
        for k in range(sides + 1):
            a = 2 * np.pi * k / sides
            nrm = (0.0, np.cos(a), np.sin(a))
            for s in (0.0, 1.0):
                verts.append((x0 + s * length, y + radius * nrm[1], z + radius * nrm[2]))
                norms.append(nrm)
                uvs.append((s * length, radius * a))
        for k in range(sides):
            a = 2 * k
            faces += [(a, a + 2, a + 3), (a, a + 3, a + 1)]
        return self.add(verts, norms, uvs, faces)


def build_parts():
    L, W, H = 8.0, 6.0, 3.5
    walls = Part()
    walls.quad((0, 0, 0), (L, 0, 0), (0, 0, H), 8, 4)                 # south, faces +y
    walls.quad((L, W, 0), (-L, 0, 0), (0, 0, H), 8, 4)                # north, faces -y
    walls.quad((0, W, 0), (0, -W, 0), (0, 0, H), 6, 4)                # west, faces +x
    walls.quad((L, 0, 0), (0, W, 0), (0, 0, H), 6, 4)                 # east, faces -x
    for lo, hi in (((0, 0, 0), (L, 0.02, 0.05)), ((0, W - 0.02, 0), (L, W, 0.05)),
                   ((0, 0.02, 0), (0.02, W - 0.02, 0.05)), ((L - 0.02, 0.02, 0), (L, W - 0.02, 0.05))):
        walls.box(lo, hi, skip=("-z",))                                # 5 cm baseboard
    walls.box((1.0, W - 0.25, 1.2), (7.0, W, 1.24), skip=("+y",))       # 4 cm ledge on the north wall
    for y in (0.40, 0.55, 0.70):
        walls.pipe((0.2, y, 3.2), 7.6, 0.04)                           # 4 cm pipes under the ceiling
    parts = {
        "floor": (Part().quad((0, 0, 0), (L, 0, 0), (0, W, 0), 8, 6), "lmab_floor", (1, 1, 1), 1.0, False),
        "ceiling": (Part().quad((0, W, H), (L, 0, 0), (0, -W, 0), 8, 6), "lmab_ceil", (1, 1, 1), 1.0, False),
        "walls": (walls, "lmab_wall", (1, 1, 1), 1.0, False),
        "pillar": (Part().box((1.9, 3.1, 0), (2.5, 3.7, H), skip=("-z", "+z")), "lmab_metal", (1, 1, 1), 1.0, False),
        "crate": (Part().box((5.1, 1.0, 0), (6.1, 1.8, 0.9), skip=("-z",)), "lmab_crate", (1, 1, 1), 1.0, False),
        "panel_g": (Part().box((L - 0.05, 2.2, 2.0), (L, 3.8, 2.12), skip=("+x",)), "lmab_glow", (1, 1, 1), 1.0, True),
        "grate": (Part().quad((0.02, 1.2, 0.0), (0, 1.6, 0), (0, 0, 1.0), 2, 1), "lmab_grate", (1, 1, 1), 0.5, False),
    }
    return parts


def textures(out: Path) -> dict[str, Path]:
    rng = np.random.default_rng(7)
    n = 256
    yy, xx = np.mgrid[0:n, 0:n] / n

    def noise(scale=0.08):
        return rng.normal(0, scale, (n, n, 1))

    def save(name, rgb):
        p = out / f"{name}.png"
        Image.fromarray((np.clip(rgb, 0, 1) * 255).astype(np.uint8), "RGB").save(p)
        return p

    grout = ((xx * 2 % 1) < 0.03) | ((yy * 2 % 1) < 0.03)
    tex = {
        "lmab_floor": save("lmab_floor", np.where(grout[..., None], 0.18, 0.46) * np.array([1.0, 0.96, 0.88]) + noise()),
        "lmab_ceil": save("lmab_ceil", 0.30 * np.ones((n, n, 3)) * np.array([0.95, 0.97, 1.0]) + noise(0.04)),
        "lmab_wall": save("lmab_wall", np.where(((yy * 1.0 % 1) < 0.02)[..., None], 0.2, 0.42) * np.array([0.88, 0.95, 0.9]) + noise(0.05)),
        "lmab_metal": save("lmab_metal", (0.38 + 0.08 * np.sin(xx * 60)[..., None]) * np.array([0.85, 0.9, 1.0]) + noise(0.03)),
        "lmab_crate": save("lmab_crate", np.where(((yy * 4 % 1) < 0.05)[..., None], 0.18, 0.45) * np.array([1.0, 0.72, 0.45]) + noise(0.05)),
        "lmab_glow": save("lmab_glow", np.ones((n, n, 3)) * np.array([0.35, 0.9, 1.0])),
        "lmab_grate": save("lmab_grate", np.where((((xx * 8) % 1) < 0.25) | (((yy * 8) % 1) < 0.25), 0.4, 0.12)[..., None] * np.ones(3)),
    }
    return tex


def build_project(parts) -> AuthoredModuleProject:
    surfaces = []
    for name, (part, tex, diffuse, alpha, glow) in parts.items():
        surfaces.append(ImportedMeshSurface(
            name=name, texture=tex, vertices=tuple(part.v), faces=tuple(part.f), face_mats=tuple(0 for _ in part.f),
            uvs=tuple(part.uv), normals=tuple(part.n), diffuse=diffuse, alpha=alpha,
            selfillum=(0.35, 0.9, 1.0) if glow else (0.0, 0.0, 0.0), texture_names=(tex,), tex_count=1,
        ))
    primitive = ImportedMeshRoomPrimitive(room_resref=ROOM, surfaces=tuple(surfaces), source_model=ROOM, game="K2")
    lights = (
        AuthoredRoomLight(name="warm_key", room_resref=ROOM, position=(4.2, 2.8, 3.0), color=(1.0, 0.78, 0.5), radius=9.0, intensity=5.0),
        AuthoredRoomLight(name="cool_corner", room_resref=ROOM, position=(7.3, 5.4, 2.6), color=(0.45, 0.65, 1.0), radius=6.0, intensity=2.5),
        AuthoredRoomLight(name="red_low", room_resref=ROOM, position=(0.8, 5.2, 0.6), color=(1.0, 0.25, 0.2), radius=4.0, intensity=1.2),
    )
    return AuthoredModuleProject(
        metadata=AuthoredModuleMetadata(module_root="lmabtest", game="K2"),
        rooms=(AuthoredRoomSpec(room_resref=ROOM, primitive=primitive, position=(0.0, 0.0, 0.0)),),
        placements=AuthoredGameplayPlacement(entry_point=ModuleEntryPoint(area_resref="lmabtest")),
        lights=lights,
    )


# ---------------------------------------------------------------------------------------------- metrics
def seam_metrics(surface: ImportedMeshSurface, stored: np.ndarray) -> dict:
    """Value jumps across UV2 seams on flat surfaces (an edge shared in 3D by two coplanar faces whose UV2 differs
    there), sampled bilinearly 0.6 texel inside each side, in 8-bit steps.  Hard corners are left out: their two faces
    are lit differently on purpose.  Thin = a face whose UV2 in-diameter is under 1.5 px."""

    res = stored.shape[0]
    V = np.round(np.asarray(surface.vertices, float), 4)
    UV = np.asarray(surface.uvs_lm, float)
    F = np.asarray(surface.faces, int)
    fn = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])
    fn /= np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-12)
    p = np.stack([UV[:, 0] * res, (1 - UV[:, 1]) * res], 1)
    a, b, c = p[F[:, 0]], p[F[:, 1]], p[F[:, 2]]
    area = 0.5 * np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1]))
    per = np.linalg.norm(b - a, axis=1) + np.linalg.norm(c - b, axis=1) + np.linalg.norm(a - c, axis=1)
    thin = 4 * area / np.maximum(per, 1e-9) < 1.5
    # Thin faces as the GPU draws them: the bilinear lightmap value at each thin face's UV2 centroid.  Black
    # (stored < 8 of 255) means the face renders black in game whatever its albedo.
    cen = UV[F].mean(1)
    lum = rw.bilinear_sample(stored, cen[:, 0], cen[:, 1]).mean(1) * 255 if len(F) else np.zeros(0)
    black_thin = int(((lum < 8.0) & thin).sum())
    edges = {}
    for fi, tri in enumerate(F):
        for k in range(3):
            i, j = tri[k], tri[(k + 1) % 3]
            key = tuple(sorted((tuple(V[i]), tuple(V[j]))))
            edges.setdefault(key, []).append((fi, i, j))
    jumps, thin_jumps = [], []
    for sides in edges.values():
        if len(sides) != 2:
            continue
        (f1, i1, j1), (f2, i2, j2) = sides
        if float(np.dot(fn[f1], fn[f2])) < 0.98:
            continue                                                  # a hard corner, not a texture seam
        if tuple(V[i1]) != tuple(V[i2]):
            i2, j2 = j2, i2                                           # pair the edge ends by position
        if np.allclose(UV[i1], UV[i2], atol=1e-6) and np.allclose(UV[j1], UV[j2], atol=1e-6):
            continue                                                  # continuous in UV2: not a seam
        vals = []
        for f, i, j in ((f1, i1, j1), (f2, i2, j2)):
            mid = (UV[i] + UV[j]) / 2
            cen = UV[F[f]].mean(0)
            d = np.linalg.norm((cen - mid) * res)
            q = mid + (cen - mid) * min(1.0, 0.6 / max(d, 1e-9))
            vals.append(rw.bilinear_sample(stored, np.array([q[0]]), np.array([q[1]]))[0])
        jump = float(np.abs(vals[0] - vals[1]).mean() * 255)
        jumps.append(jump)
        if thin[f1] or thin[f2]:
            thin_jumps.append(jump)

    def stats(x):
        x = np.asarray(x)
        return {"count": int(x.size), "mean": round(float(x.mean()), 2) if x.size else None,
                "p95": round(float(np.percentile(x, 95)), 2) if x.size else None, "max": round(float(x.max()), 2) if x.size else None}

    return {"seams": stats(jumps), "thin_face_seams": stats(thin_jumps), "thin_faces": int(thin.sum()),
            "thin_faces_black": black_thin, "faces_black": int((lum < 8.0).sum()), "faces": int(len(F))}


# ---------------------------------------------------------------------------------------------- GPU lock
def take_gpu(lock: str, label: str) -> bool:
    if not lock or os.path.exists(lock):
        return False
    try:
        q = subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=20).stdout.strip().split(",")
        if int(q[0]) >= 15 or int(q[1]) >= 8000:
            return False
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"pid {os.getpid()} lane {label} {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
        os.close(fd)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------------------------- main
def main() -> None:
    args = sys.argv[1:]
    out = Path(args[0])
    opt = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in args[1:] if "=" in a}
    res = int(opt.get("--res", 256))
    blender = opt.get("--blender") or resolve_blender()
    lock = opt.get("--gpu-lock", "")
    if "--board-only" in args:
        return board_only(out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"exists already: {out}")
    for d in ("tex", "legacy", "rootway_v2", "k2look", "cache"):
        (out / d).mkdir(parents=True, exist_ok=True)
    parts = build_parts()
    tex = textures(out / "tex")
    means = {k: tuple(np.asarray(Image.open(p).convert("RGB"), float).reshape(-1, 3).mean(0) / 255) for k, p in tex.items()}
    project = build_project(parts)
    names = list(parts)
    report = {"resolution": res, "blender": blender, "surfaces": {}}

    legacy_settings = LightmapBakeSettings(   # what Map Studio's controller builds for the legacy profile
        resolution=res, bake_resolution=res, include_ambient=True, background_color=(64 / 255,) * 3,
        use_shadows=True, include_diffuse=True, output_format="tga", generate_manifest=False, preview_after_bake=False,
    )
    stored = {"legacy": {}, "rootway_v2": {}}
    for idx, name in enumerate(names):
        t0 = time.time()
        r = apply_imported_surface_lightmap(project, room_resref=ROOM, surface_role_or_index=idx,
                                            lightmap_resref=f"lmab_{idx}_lm", settings=legacy_settings)
        if not r.ok:
            raise SystemExit(f"legacy {name}: {r.errors}")
        project = r.project
        arr = np.frombuffer(r.sidecar.rgba_bytes, np.uint8).reshape(res, res, 4)[..., :3]
        Image.fromarray(arr, "RGB").save(out / "legacy" / f"{name}.png")
        stored["legacy"][name] = arr.astype(np.float32) / 255
        report["surfaces"][name] = {"legacy": {"seconds": round(time.time() - t0, 1), "warnings": list(r.warnings)[:6]}}
        print("legacy", name, report["surfaces"][name]["legacy"]["seconds"], "s", flush=True)

    owned = take_gpu(lock, opt.get("--lock-label", "GHOST-LM-V2 Map Studio lightmap A/B"))
    report["gpu_lock"] = "taken" if owned else ("held or busy: CPU bake" if lock else "not checked")
    try:
        v2_settings = LightmapBakeSettings.for_rootway(
            resolution=res, bake_resolution=res, output_format="tga", generate_manifest=False, preview_after_bake=False,
            blender_executable=blender, rootway_cache_dir=str(out / "cache"), use_gpu_acceleration=True,
            gpu_lock_paths=() if owned else ((lock,) if lock else ()), rootway_gpu_name="3090",
        )
        room = project.rooms[0].primitive
        for idx, name in enumerate(names):
            t0 = time.time()
            r = apply_imported_surface_lightmap(project, room_resref=ROOM, surface_role_or_index=idx,
                                                lightmap_resref=f"lmab_{idx}_lm", settings=v2_settings,
                                                albedo_lookup=lambda t: means.get(t))
            if not r.ok:
                raise SystemExit(f"rootway_v2 {name}: {r.errors}")
            arr = np.frombuffer(r.sidecar.rgba_bytes, np.uint8).reshape(res, res, 4)[..., :3]
            Image.fromarray(arr, "RGB").save(out / "rootway_v2" / f"{name}.png")
            stored["rootway_v2"][name] = arr.astype(np.float32) / 255
            rp = r.sidecar.proof.get("rootway", {})
            report["surfaces"][name]["rootway_v2"] = {"seconds": round(time.time() - t0, 1), "device": rp.get("device"),
                                                      "clipped_fraction": rp.get("clipped_fraction"), "messages": rp.get("messages")}
            report["surfaces"][name]["uv2"] = rp.get("margin_report")
            print("rootway_v2", name, report["surfaces"][name]["rootway_v2"]["seconds"], "s", rp.get("device"), flush=True)
            if room.surfaces[idx].uvs_lm != r.project.rooms[0].primitive.surfaces[idx].uvs_lm:
                raise SystemExit(f"{name}: UV2 changed between the passes; the A/B would not be like for like")
    finally:
        if owned:
            os.remove(lock)

    final = project.rooms[0].primitive
    for idx, name in enumerate(names):
        s = final.surfaces[idx]
        for prof in stored:
            report["surfaces"][name].setdefault(prof, {})["seam"] = seam_metrics(s, stored[prof][name])

    # k2look renders
    cams = [
        {"name": "A_corner", "location": [0.6, 0.6, 1.7], "target": [6.5, 5.0, 1.2], "fov": 75},
        {"name": "B_pipes", "location": [4.0, 2.4, 1.5], "target": [4.0, 0.3, 3.1], "fov": 70},
        {"name": "C_overview", "location": [7.3, 1.6, 2.7], "target": [2.0, 5.0, 0.4], "fov": 80},
        {"name": "D_ledge", "location": [4.0, 4.3, 0.9], "target": [4.0, 6.0, 1.0], "fov": 70},
    ]
    arrays = {}
    surf_meta = []
    for idx, name in enumerate(names):
        s = final.surfaces[idx]
        arrays[f"v{idx}"] = np.asarray(s.vertices, np.float32)
        arrays[f"f{idx}"] = np.asarray(s.faces, np.int32)
        arrays[f"uv0_{idx}"] = np.asarray(s.uvs, np.float32)
        arrays[f"uv2_{idx}"] = np.asarray(s.uvs_lm, np.float32)
        surf_meta.append({"name": name, "texture": str(tex[s.texture]), "alpha": float(s.alpha)})
    meta = {"surfaces": surf_meta, "cameras": cams, "size": [1280, 720], "samples": 16,
            "lightmap_sets": {p: {n: str(out / p / f"{n}.png") for n in names} for p in stored}}
    arrays["meta"] = np.array(json.dumps(meta))
    np.savez(out / "k2look_scene.npz", **arrays)
    renderer = Path(__file__).with_name("k2look_render_blender.py")
    proc = subprocess.run([blender, "-b", "--factory-startup", "--python-exit-code", "1", "--python", str(renderer), "--",
                           str(out / "k2look_scene.npz"), str(out / "k2look")], capture_output=True, text=True, errors="replace")
    if "K2LOOK DONE" not in proc.stdout:
        raise SystemExit("k2look render failed:\n" + "\n".join((proc.stdout + proc.stderr).splitlines()[-15:]))
    (out / "report.json").write_text(json.dumps(report, indent=1))
    board(out, names, cams, report, res, final)
    print("AB DONE", out, flush=True)


def board_only(out: Path) -> None:
    """Recompute the metrics and redraw board.jpg from a finished run (saved lightmaps, scene and renders); no bake."""

    from types import SimpleNamespace

    with np.load(out / "k2look_scene.npz") as data:
        arrays = {k: data[k] for k in data.files}
    meta = json.loads(str(arrays["meta"]))
    report = json.loads((out / "report.json").read_text())
    names = [s["name"] for s in meta["surfaces"]]
    surfaces = [SimpleNamespace(vertices=arrays[f"v{i}"], faces=arrays[f"f{i}"], uvs=arrays[f"uv0_{i}"],
                                uvs_lm=arrays[f"uv2_{i}"]) for i in range(len(names))]
    res = int(report["resolution"])
    for idx, name in enumerate(names):
        for prof in ("legacy", "rootway_v2"):
            stored = np.asarray(Image.open(out / prof / f"{name}.png").convert("RGB"), np.float32) / 255
            report["surfaces"][name][prof]["seam"] = seam_metrics(surfaces[idx], stored)
        report["surfaces"][name]["uv2"] = rw.margin_report(surfaces[idx].uvs_lm, surfaces[idx].faces, res, 8)
    (out / "report.json").write_text(json.dumps(report, indent=1))
    board(out, names, meta["cameras"], report, res, SimpleNamespace(surfaces=surfaces))
    print("BOARD DONE", out, flush=True)


# ---------------------------------------------------------------------------------------------- board
def board(out: Path, names, cams, report, res, final) -> None:
    try:
        font = ImageFont.truetype("arial.ttf", 22)
        big = ImageFont.truetype("arialbd.ttf", 34)
        small = ImageFont.truetype("arial.ttf", 18)
    except Exception:
        font = big = small = ImageFont.load_default()
    tw, th = 960, 540
    W = 2 * tw + 60
    rows = []
    for c in cams:
        rows.append([Image.open(out / "k2look" / f"{p}_{c['name']}.jpg").resize((tw, th)) for p in ("legacy", "rootway_v2")])
    # walls lightmap + thin-island crop with UV2 wireframe
    idx = names.index("walls")
    s = final.surfaces[idx]
    uv = np.asarray(s.uvs_lm, float)
    F = np.asarray(s.faces, int)
    p = np.stack([uv[:, 0] * res, (1 - uv[:, 1]) * res], 1)
    a, b, c = p[F[:, 0]], p[F[:, 1]], p[F[:, 2]]
    area = 0.5 * np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1]))
    per = np.linalg.norm(b - a, axis=1) + np.linalg.norm(c - b, axis=1) + np.linalg.norm(a - c, axis=1)
    thin = np.nonzero(4 * area / np.maximum(per, 1e-9) < 1.5)[0]
    crop = 40
    if len(thin):                                       # centre on the densest cluster of thin faces
        cen = p[F[thin]].mean(1)
        near = (np.abs(cen[:, None, :] - cen[None, :, :]).max(2) < crop / 2).sum(1)
        centre = cen[int(np.argmax(near))]
    else:
        centre = np.array([res / 2, res / 2])
    x0 = int(np.clip(centre[0] - crop / 2, 0, res - crop))
    y0 = int(np.clip(centre[1] - crop / 2, 0, res - crop))
    zoom = tw // 2 // crop
    crops = []
    for prof in ("legacy", "rootway_v2"):
        lm = Image.open(out / prof / "walls.png").convert("RGB")
        atlas = lm.resize((tw // 2, tw // 2), Image.NEAREST)
        cz = lm.crop((x0, y0, x0 + crop, y0 + crop)).resize((crop * zoom, crop * zoom), Image.NEAREST)
        d = ImageDraw.Draw(cz)
        for t in F:
            pts = [((p[k][0] - x0) * zoom, (p[k][1] - y0) * zoom) for k in t]
            d.line(pts + [pts[0]], fill=(255, 0, 255), width=1)
        da = ImageDraw.Draw(atlas)
        sc_ = (tw // 2) / res
        da.rectangle([x0 * sc_, y0 * sc_, (x0 + crop) * sc_, (y0 + crop) * sc_], outline=(255, 0, 255), width=2)
        crops.append((atlas, cz))
    head = 120
    text_h = 520
    H = head + len(rows) * (th + 40) + 40 + tw // 2 + 60 + text_h
    img = Image.new("RGB", (W, H), (14, 14, 16))
    d = ImageDraw.Draw(img)
    d.text((20, 18), "Ghost Studio Map Studio lightmaps: legacy vs rootway_v2 (proposed default)", fill=(240, 240, 240), font=big)
    d.text((20, 64), f"Procedural fixture room (no game module). Same UV2, same three authored lights, {res} px per surface. "
           "Views are k2look: albedo x lightmap x 2 on stored values, as the engine draws.", fill=(190, 190, 190), font=font)
    y = head
    for (c, pair) in zip(cams, rows):
        d.text((20, y), f"LEGACY  {c['name']}", fill=(255, 190, 120), font=font)
        d.text((tw + 40, y), f"ROOTWAY_V2  {c['name']}", fill=(140, 220, 255), font=font)
        img.paste(pair[0], (20, y + 30)); img.paste(pair[1], (tw + 40, y + 30))
        y += th + 40
    d.text((20, y), "walls lightmap atlas (magenta box = thin-island crop)  |  crop x%d with UV2 wireframe" % zoom, fill=(220, 220, 220), font=font)
    y += 32
    for k, (atlas, cz) in enumerate(crops):
        xo = 20 + k * (tw + 20)
        img.paste(atlas, (xo, y)); img.paste(cz, (xo + tw // 2, y))
    y += tw // 2 + 20
    lines = ["surface      | bake s legacy / v2 | faces drawn black (legacy -> v2) | thin faces (<1.5 px) drawn black (legacy -> v2) "
             "| UV2: islands, tris <1 px, islands with no own texel, min island gap px"]
    for n in names:
        r = report["surfaces"][n]
        L, V = r["legacy"], r["rootway_v2"]
        u = r.get("uv2") or {}
        Ls, Vs = L["seam"], V["seam"]
        lines.append(
            f"{n:<12} | {L['seconds']:>6} / {V['seconds']:<5} | {Ls.get('faces_black')} -> {Vs.get('faces_black')} of {Ls.get('faces')} "
            f"| {Ls.get('thin_faces_black')} -> {Vs.get('thin_faces_black')} of {Ls.get('thin_faces')} "
            f"| {u.get('islands')}, {u.get('thin_triangles_under_1px')}, {u.get('islands_without_own_texel')}, {u.get('min_island_gap_px')}")
    own = []
    for r_ in (res, 2 * res):
        t = rw.triangle_texel_map(uv, F, r_)
        own.append(len(F) - len(np.unique(t[t >= 0])))
    lines.append(f"walls triangles with no texel centre of their own (their light comes from a neighbour): legacy at {res} px "
                 f"{own[0]} of {len(F)}; rootway_v2 bakes at {2 * res} px: {own[1]} of {len(F)}. v2 is never black anyway "
                 "(ambient floor), so read the views too.")
    lines.append("v2 bake time includes Blender start; the first GPU bake of a session also compiles the OptiX kernels (about 2 min, once).")
    lines.append(f"rootway_v2: Cycles {report['surfaces'][names[0]]['rootway_v2'].get('device')}, 192 samples, 2x supersample, "
                 "island-aware filter, 8 px margin, gain 1.41, ambient floor 0.085/0.10/0.13; panel_g = flat 0.5 (self-illum); "
                 "grate = half see-through shadow.")
    lines.append("legacy: Ghost direct-light solver as Map Studio calls it (world ambient 64, diffuse multiply, Reinhard, hard shadows).")
    lines.append("Overall brightness is a setting (light intensity or rootway_gain); the comparison is about bounce, shadows, "
                 "thin islands and black faces.")
    for i, line in enumerate(lines):
        d.text((20, y + i * 26), line, fill=(225, 225, 225), font=small)
    img.save(out / "board.jpg", quality=90)


if __name__ == "__main__":
    main()
