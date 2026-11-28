"""Blender-side half of the rootway_v2 lightmap bake.  Run by Blender, never imported by Ghost Studio:

    blender -b --factory-startup --python-exit-code 1 --python cycles_lightmap_job_blender.py -- <job.npz> <out.npz>

The job holds world-space meshes (``v<i>``, ``f<i>``, optional ``n<i>`` normals and ``uv<i>`` UV2 for bake targets) and a
JSON ``meta`` record: meshes (albedo, alpha, shadow casting, self-illumination, target flag), point lights (colour,
intensity = irradiance at 1 m, range, soft size) and bake settings.  Each target's diffuse light (direct + indirect, no
colour) is baked into its UV2 at ``bake_resolution`` and written as ``E<i>`` in Ghost's raster order (row 0 = v 1).
A light's emission is windowed by ``clamp(1 - (d / range)^2)^2`` on top of Cycles' inverse square, so it is zero at
its range as the engine's lights are.  Prints ``GHOST CYCLES BAKE DONE`` when every target is written.
"""

import json
import math
import sys
import time

import bpy
import numpy as np

argv = sys.argv[sys.argv.index("--") + 1:]
job = np.load(argv[0], allow_pickle=False)
out_path = argv[1]
meta = json.loads(str(job["meta"]))
res = int(meta["bake_resolution"])
# Watts that give a diffuse-bake value of 1.0 at 1 m on a surface facing the light (measured, see calibrate()).
P_UNIT = float(meta.get("power_per_unit", 4.0 * math.pi * math.pi))

for ob in list(bpy.data.objects):
    bpy.data.objects.remove(ob, do_unlink=True)
sc = bpy.context.scene
sc.render.engine = "CYCLES"
device = str(meta.get("device", "GPU")).upper()
gpu_name = str(meta.get("gpu_name", ""))
used_gpu = False
if device == "GPU":
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        for kind in ("OPTIX", "CUDA"):
            prefs.compute_device_type = kind
            prefs.get_devices()
            hits = [d for d in prefs.devices if d.type == kind and (not gpu_name or gpu_name in d.name)]
            if hits:
                for d in prefs.devices:
                    d.use = d in hits
                used_gpu = True
                break
    except Exception as exc:  # pragma: no cover - depends on the machine
        print("GPU unavailable:", exc, flush=True)
sc.cycles.device = "GPU" if used_gpu else "CPU"
sc.cycles.samples = int(meta.get("samples", 192))
sc.cycles.use_denoising = False          # Cycles does not denoise bake passes; Ghost filters the result instead
sc.cycles.max_bounces = int(meta.get("bounces", 4))
sc.cycles.diffuse_bounces = int(meta.get("bounces", 4))
sc.cycles.transparent_max_bounces = 16
sc.render.bake.margin = int(meta.get("margin_pixels", 8))
try:
    sc.render.bake.margin_type = "ADJACENT_FACES"
except Exception:
    pass
sc.render.bake.use_clear = True
if sc.world is None:
    sc.world = bpy.data.worlds.new("ghost_bake_world")
sc.world.use_nodes = True
bg = next((n for n in sc.world.node_tree.nodes if n.type == "BACKGROUND"), None)
if bg is not None:
    bg.inputs[1].default_value = 0.0      # sealed rooms: the ambient floor is added at encode, not by a sky


def material(name, albedo, alpha, emit, emit_strength):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    dif = nt.nodes.new("ShaderNodeBsdfDiffuse")
    dif.inputs["Color"].default_value = (*albedo, 1.0)
    shader = dif.outputs[0]
    if emit and emit_strength > 0.0:
        em = nt.nodes.new("ShaderNodeEmission")
        em.inputs["Color"].default_value = (*emit, 1.0)
        em.inputs["Strength"].default_value = float(emit_strength)
        add = nt.nodes.new("ShaderNodeAddShader")
        nt.links.new(shader, add.inputs[0])
        nt.links.new(em.outputs[0], add.inputs[1])
        shader = add.outputs[0]
    if alpha < 0.999:
        # see-through for shadow and bounce rays, solid for the bake's own camera ray
        tr = nt.nodes.new("ShaderNodeBsdfTransparent")
        mix = nt.nodes.new("ShaderNodeMixShader")
        lp = nt.nodes.new("ShaderNodeLightPath")
        mx = nt.nodes.new("ShaderNodeMath")
        mx.operation = "MAXIMUM"
        mx.inputs[0].default_value = float(alpha)
        nt.links.new(lp.outputs["Is Camera Ray"], mx.inputs[1])
        nt.links.new(mx.outputs[0], mix.inputs["Fac"])
        nt.links.new(tr.outputs[0], mix.inputs[1])
        nt.links.new(shader, mix.inputs[2])
        shader = mix.outputs[0]
    nt.links.new(shader, out.inputs["Surface"])
    return m


objects = []
for i, rec in enumerate(meta["meshes"]):
    verts = job[f"v{i}"].astype(np.float64)
    faces = job[f"f{i}"].astype(np.int64)
    me = bpy.data.meshes.new(f"m{i}")
    me.from_pydata(verts.tolist(), [], faces.tolist())
    me.update()
    if f"n{i}" in job.files:
        try:
            me.normals_split_custom_set_from_vertices(job[f"n{i}"].astype(np.float64).tolist())
        except Exception:
            pass
    if f"uv{i}" in job.files:
        uv = job[f"uv{i}"].astype(np.float32)
        layer = me.uv_layers.new(name="UV2")
        corner_vertex = np.empty(len(me.loops), np.int64)
        me.loops.foreach_get("vertex_index", corner_vertex)
        layer.data.foreach_set("uv", uv[corner_vertex].ravel())
        me.uv_layers.active = layer
    emit = rec.get("selfillum") if rec.get("emits") else None
    me.materials.append(material(f"mat{i}", rec.get("albedo", (0.5, 0.5, 0.5)), float(rec.get("alpha", 1.0)), emit,
                                 float(meta.get("selfillum_emit_strength", 1.0))))
    ob = bpy.data.objects.new(rec.get("name", f"mesh{i}")[:60], me)
    sc.collection.objects.link(ob)
    if not rec.get("cast_shadow", True):
        try:
            ob.visible_shadow = False
        except Exception:
            pass
    objects.append(ob)

for k, L in enumerate(meta["lights"]):
    ld = bpy.data.lights.new(L.get("name", f"light{k}")[:60], "POINT")
    ld.color = tuple(float(c) for c in L["color"])
    ld.energy = max(0.0, float(L["intensity"])) * P_UNIT
    ld.shadow_soft_size = float(L.get("soft_size", 0.1))
    try:
        ld.use_shadow = bool(L.get("casts_shadows", True))
    except Exception:
        pass
    try:
        ld.cycles.cast_shadow = bool(L.get("casts_shadows", True))
    except Exception:
        pass
    rng = float(L.get("range", 0.0))
    if rng > 0.0:
        try:
            ld.use_nodes = True
            nt = ld.node_tree
            em = next(n for n in nt.nodes if n.type == "EMISSION")
            lp = nt.nodes.new("ShaderNodeLightPath")

            def op(kind, a, b, clamp=False):
                m = nt.nodes.new("ShaderNodeMath")
                m.operation, m.use_clamp = kind, clamp
                for j, v in enumerate((a, b)):
                    if isinstance(v, (int, float)):
                        m.inputs[j].default_value = v
                    else:
                        nt.links.new(v, m.inputs[j])
                return m.outputs[0]

            q = op("POWER", op("DIVIDE", lp.outputs["Ray Length"], rng), 2.0)
            q = op("POWER", op("SUBTRACT", 1.0, q, True), 2.0)
            nt.links.new(q, em.inputs["Strength"])
        except Exception as exc:
            print("light window unavailable, unwindowed:", L.get("name"), exc, flush=True)
    lo = bpy.data.objects.new(ld.name, ld)
    lo.location = tuple(float(c) for c in L["position"])
    sc.collection.objects.link(lo)

results = {}
t0 = time.time()
targets = [i for i, rec in enumerate(meta["meshes"]) if rec.get("target")]
for i in targets:
    ob = objects[i]
    img = bpy.data.images.new(f"lm{i}", res, res, alpha=False, float_buffer=True)
    for m in ob.data.materials:
        tn = m.node_tree.nodes.new("ShaderNodeTexImage")
        tn.image = img
        m.node_tree.nodes.active = tn
    for o in sc.objects:
        o.select_set(False)
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob
    bpy.ops.object.bake(type="DIFFUSE", pass_filter={"DIRECT", "INDIRECT"}, uv_layer="UV2",
                        margin=int(meta.get("margin_pixels", 8)), use_clear=True)
    px = np.empty(res * res * 4, np.float32)
    img.pixels.foreach_get(px)
    results[f"E{i}"] = px.reshape(res, res, 4)[::-1, :, :3].copy()   # Blender row 0 = v 0; Ghost row 0 = v 1
    print(f"BAKED {meta['meshes'][i].get('name')} {time.time() - t0:.1f}s", flush=True)
np.savez_compressed(out_path, device=np.array(sc.cycles.device), **results)
print("GHOST CYCLES BAKE DONE", len(results), "targets on", sc.cycles.device, flush=True)
