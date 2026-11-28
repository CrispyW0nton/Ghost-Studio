"""Engine-look review renders for Map Studio lightmap A/Bs.  Run by Blender:

    blender -b --factory-startup --python-exit-code 1 --python k2look_render_blender.py -- <scene.npz> <out_dir>

``scene.npz`` holds a JSON ``meta`` (surfaces with texture paths and alpha, lightmap sets, cameras) and per surface
``v<i>`` world vertices, ``f<i>`` faces, ``uv0_<i>`` and ``uv2_<i>`` per-vertex UVs.  Every surface draws
``albedo x lightmap x 2`` on the stored values (emission only, Standard view, no lights), the picture the engine draws.
One JPEG per lightmap set and camera: ``<out_dir>/<set>_<camera>.jpg``.
"""

import json
import math
import sys
from pathlib import Path

import bpy
import numpy as np
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:]
data = np.load(argv[0], allow_pickle=False)
out = Path(argv[1])
out.mkdir(parents=True, exist_ok=True)
meta = json.loads(str(data["meta"]))
for ob in list(bpy.data.objects):
    bpy.data.objects.remove(ob, do_unlink=True)
sc = bpy.context.scene
sc.render.engine = "CYCLES"
sc.cycles.device = "CPU"
sc.cycles.samples = int(meta.get("samples", 16))
sc.cycles.use_denoising = False
sc.cycles.max_bounces = 0
sc.cycles.transparent_max_bounces = 8
sc.view_settings.view_transform = "Standard"
sc.view_settings.look = "None"
sc.view_settings.exposure = 0.0
sc.render.resolution_x, sc.render.resolution_y = meta.get("size", (1280, 720))
sc.render.image_settings.file_format = "JPEG"
sc.render.image_settings.quality = 92
if sc.world is None:
    sc.world = bpy.data.worlds.new("w")
sc.world.use_nodes = True
bg = next((n for n in sc.world.node_tree.nodes if n.type == "BACKGROUND"), None)
if bg is not None:
    bg.inputs[1].default_value = 0.0


def image(path, linear_filter=True, extend=False):
    img = bpy.data.images.load(path, check_existing=True)
    img.colorspace_settings.name = "Non-Color"
    return img


mats = []
for i, s in enumerate(meta["surfaces"]):
    me = bpy.data.meshes.new(s["name"])
    me.from_pydata(data[f"v{i}"].astype(float).tolist(), [], data[f"f{i}"].astype(int).tolist())
    me.update()
    corner_vertex = np.empty(len(me.loops), np.int64)
    me.loops.foreach_get("vertex_index", corner_vertex)
    for layer_name, key in (("UV0", f"uv0_{i}"), ("UV2", f"uv2_{i}")):
        layer = me.uv_layers.new(name=layer_name)
        layer.data.foreach_set("uv", data[key].astype(np.float32)[corner_vertex].ravel())
    m = bpy.data.materials.new("k2_" + s["name"])
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    uv0 = nt.nodes.new("ShaderNodeUVMap"); uv0.uv_map = "UV0"
    uv2 = nt.nodes.new("ShaderNodeUVMap"); uv2.uv_map = "UV2"
    alb = nt.nodes.new("ShaderNodeTexImage"); alb.image = image(s["texture"]); alb.extension = "REPEAT"
    lm = nt.nodes.new("ShaderNodeTexImage"); lm.extension = "EXTEND"; lm.interpolation = "Linear"
    lm.name = "LM"
    mul = nt.nodes.new("ShaderNodeVectorMath"); mul.operation = "MULTIPLY"
    sca = nt.nodes.new("ShaderNodeVectorMath"); sca.operation = "SCALE"; sca.inputs["Scale"].default_value = 2.0
    gam = nt.nodes.new("ShaderNodeGamma"); gam.inputs["Gamma"].default_value = 2.2
    em = nt.nodes.new("ShaderNodeEmission")
    om = nt.nodes.new("ShaderNodeOutputMaterial")
    nt.links.new(uv0.outputs["UV"], alb.inputs["Vector"])
    nt.links.new(uv2.outputs["UV"], lm.inputs["Vector"])
    nt.links.new(alb.outputs["Color"], mul.inputs[0]); nt.links.new(lm.outputs["Color"], mul.inputs[1])
    nt.links.new(mul.outputs["Vector"], sca.inputs[0]); nt.links.new(sca.outputs["Vector"], gam.inputs["Color"])
    nt.links.new(gam.outputs["Color"], em.inputs["Color"])
    shader = em.outputs[0]
    if float(s.get("alpha", 1.0)) < 0.999:
        tr = nt.nodes.new("ShaderNodeBsdfTransparent"); mx = nt.nodes.new("ShaderNodeMixShader")
        mx.inputs["Fac"].default_value = float(s["alpha"])
        nt.links.new(tr.outputs[0], mx.inputs[1]); nt.links.new(shader, mx.inputs[2]); shader = mx.outputs[0]
    nt.links.new(shader, om.inputs["Surface"])
    me.materials.append(m)
    ob = bpy.data.objects.new(s["name"], me)
    sc.collection.objects.link(ob)
    mats.append((m, s))

cams = []
for c in meta["cameras"]:
    cd = bpy.data.cameras.new(c["name"])
    cd.angle = math.radians(float(c.get("fov", 70)))
    cd.clip_start = 0.02
    co = bpy.data.objects.new(c["name"], cd)
    co.location = Vector(c["location"])
    co.rotation_euler = (Vector(c["target"]) - Vector(c["location"])).to_track_quat("-Z", "Y").to_euler()
    sc.collection.objects.link(co)
    cams.append(co)

count = 0
for set_name, lm_paths in meta["lightmap_sets"].items():
    for m, s in mats:
        m.node_tree.nodes["LM"].image = image(lm_paths[s["name"]])
    for co in cams:
        sc.camera = co
        sc.render.filepath = str(out / f"{set_name}_{co.name}.jpg")
        bpy.ops.render.render(write_still=True)
        count += 1
print("K2LOOK DONE", count, "views", flush=True)
