"""Clip gate for an attachment on an animated KOTOR model: does NODE pass through any other mesh in any animation?

    python scripts/mdl_anim_clip.py MODEL.mdl --node kja_hkwl [--exclude L_lower_arm ...]
        [--held w_blstrrfl_001.mdl:rhand] [--samples 24] [--anim NAME ...] [--game K2]

Poses the model at up to SAMPLES key times of every animation (plus the bind pose): orientation keys are absolute,
position keys are offsets from the rest position (KOTOR animation convention). NODE's subtree meshes are then tested
against every other rendered, non-skin mesh (minus --exclude, e.g. the part NODE is mounted on) and against held
models hooked at a dummy (--held MODEL:HOOK): edges of each side against the other side's triangles. Skin meshes are
not posed and not tested (listed in the summary). Exit 0 = no intersection anywhere.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def qmat(q):
    x, y, z, w = q
    n = (x * x + y * y + z * z + w * w) ** 0.5 or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def sample(ctl, t, quat):
    times, vals = ctl["times"], ctl["values"]
    if len(times) == 1 or t <= times[0]:
        return vals[0]
    for i in range(1, len(times)):
        if t <= times[i]:
            a, b = np.array(vals[i - 1], float), np.array(vals[i], float)
            u = (t - times[i - 1]) / ((times[i] - times[i - 1]) or 1.0)
            if quat and np.dot(a, b) < 0:
                b = -b
            v = a + (b - a) * u
            return v / (np.linalg.norm(v) or 1.0) if quat else v
    return vals[-1]


def tris_world(node, R, t):
    v = np.array(node.vertices, float) @ R.T + t
    return v[np.array(node.faces, int)]


def edges_of(tris):
    e = np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]])
    return e[:, 0], e[:, 1]


def seg_tri_hits(p0, p1, tris, eps=1e-9):
    """Boolean per segment: does p0->p1 cross any triangle (Moller-Trumbore, segment-limited)."""
    if len(p0) == 0 or len(tris) == 0:
        return np.zeros(len(p0), bool)
    d = (p1 - p0)[:, None, :]
    v0, e1, e2 = tris[None, :, 0], (tris[:, 1] - tris[:, 0])[None], (tris[:, 2] - tris[:, 0])[None]
    h = np.cross(d, e2)
    a = np.einsum("ijk,ijk->ij", e1, h)
    ok = np.abs(a) > eps
    f = np.where(ok, 1.0 / np.where(ok, a, 1.0), 0.0)
    s = p0[:, None, :] - v0
    u = f * np.einsum("ijk,ijk->ij", s, h)
    q = np.cross(s, e1)
    v = f * np.einsum("ijk,ijk->ij", d, q)
    tt = f * np.einsum("ijk,ijk->ij", e2, q)
    hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (tt > 1e-6) & (tt < 1 - 1e-6)
    return hit.any(axis=1)


def box_cull(tris, lo, hi, pad=0.002):
    m = (tris.max(axis=1) >= lo - pad).all(axis=1) & (tris.min(axis=1) <= hi + pad).all(axis=1)
    return tris[m]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mdl")
    ap.add_argument("--mdx", default="")
    ap.add_argument("--node", required=True)
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--held", action="append", default=[], help="MODEL.mdl:HOOK")
    ap.add_argument("--samples", type=int, default=24)
    ap.add_argument("--anim", action="append", default=[])
    ap.add_argument("--game", default="K2")
    a = ap.parse_args()
    from src.io.mdl_auto_import import load_mdl_auto

    m = load_mdl_auto(a.mdl, mdx_path=a.mdx or str(Path(a.mdl).with_suffix(".mdx")), game_hint=a.game)
    nodes = list(m.all_nodes() if callable(m.all_nodes) else m.all_nodes)
    att = m.find_node(a.node)
    if att is None:
        raise SystemExit(f"no node {a.node}")
    sub, stack = set(), [att]
    while stack:
        n = stack.pop(); sub.add(id(n)); stack.extend(n.children or [])
    excl = {x.lower() for x in a.exclude}
    meshes = lambda pred: [n for n in nodes if n.is_mesh and not n.is_skin and n.vertices and n.faces and pred(n)]
    att_meshes = meshes(lambda n: id(n) in sub)
    body = meshes(lambda n: id(n) not in sub and n.name.lower() not in excl and getattr(n, "render", True))
    skins = [n.name for n in nodes if n.is_mesh and n.is_skin]
    held = []
    for spec in a.held:
        path, hook = spec.rsplit(":", 1)
        hm = load_mdl_auto(path, mdx_path=str(Path(path).with_suffix(".mdx")), game_hint=a.game)
        hn = list(hm.all_nodes() if callable(hm.all_nodes) else hm.all_nodes)
        loc = {}
        for n in hn:  # rest chain inside the held model, relative to its root
            R, t = np.eye(3), np.zeros(3)
            chain, p = [], n
            while p is not None and p is not hm.root_node:
                chain.append(p); p = p.parent
            for c in reversed(chain):
                t = R @ np.array(c.position, float) + t; R = R @ qmat(c.rotation)
            loc[id(n)] = (R, t)
        held += [(hook, f"{Path(path).stem}:{n.name}", n, loc[id(n)]) for n in hn
                 if n.is_mesh and not n.is_skin and n.vertices and n.faces and getattr(n, "render", True)]

    def pose(anim, t):
        by = {}
        if anim is not None:
            an = anim.nodes() if callable(anim.nodes) else anim.nodes
            by = {x.name.lower(): {c.get("name"): c for c in (x.controllers or [])}
                  for x in (an.values() if isinstance(an, dict) else an)}
        world = {}
        def walk(n, R, tr):
            c = by.get(n.name.lower(), {})
            pos = np.array(n.position, float)
            if "position" in c and len(c["position"]["values"][0]) == 3:
                pos = pos + np.array(sample(c["position"], t, False), float)
            rot = n.rotation
            if "orientation" in c and len(c["orientation"]["values"][0]) == 4:
                rot = sample(c["orientation"], t, True)
            tr2 = R @ pos + tr; R2 = R @ qmat(rot)
            world[id(n)] = (R2, tr2)
            for ch in n.children or []:
                walk(ch, R2, tr2)
        walk(m.root_node, np.eye(3), np.zeros(3))
        return world

    def test(world):
        A = np.concatenate([tris_world(n, *world[id(n)]) for n in att_meshes])
        lo, hi = A.reshape(-1, 3).min(0), A.reshape(-1, 3).max(0)
        a0, a1 = edges_of(A)
        hit = {}
        others = [(n.name, tris_world(n, *world[id(n)])) for n in body]
        for hook, label, n, (Rl, tl) in held:
            hn = m.find_node(hook)
            if hn is None:
                continue
            Rh, th = world[id(hn)]
            others.append((label, tris_world(n, Rh @ Rl, Rh @ tl + th)))
        for name, B in others:
            Bc = box_cull(B, lo, hi)
            if not len(Bc):
                continue
            b0, b1 = edges_of(Bc)
            ac = box_cull(A, Bc.reshape(-1, 3).min(0), Bc.reshape(-1, 3).max(0))
            k = int(seg_tri_hits(a0, a1, Bc).sum()) + int(seg_tri_hits(b0, b1, ac).sum())
            if k:
                hit[name] = k
        return hit

    rows, samples = [], 0
    bind = test(pose(None, 0.0)); samples += 1
    if bind:
        rows.append(("<bind>", 0.0, bind))
    for an in m.animations:
        if a.anim and an.name not in a.anim:
            continue
        nd = an.nodes() if callable(an.nodes) else an.nodes
        ts = sorted({tt for x in (nd.values() if isinstance(nd, dict) else nd) for c in (x.controllers or [])
                     for tt in c.get("times", [])} | {0.0, float(getattr(an, "length", 0.0) or 0.0)})
        if len(ts) > a.samples:
            ts = [ts[round(i * (len(ts) - 1) / (a.samples - 1))] for i in range(a.samples)]
        worst = None
        for t in ts:
            samples += 1
            h = test(pose(an, t))
            if h and (worst is None or sum(h.values()) > sum(worst[1].values())):
                worst = (t, h)
        if worst:
            rows.append((an.name, worst[0], worst[1]))
    print(f"{a.node}: {len(att_meshes)} mesh(es) vs {len(body)} body meshes + {len(held)} held; excluded {sorted(excl)}; "
          f"skins not tested {skins}; {samples} poses over {len(m.animations)} animations")
    for name, t, h in sorted(rows, key=lambda r: -sum(r[2].values())):
        print(f"  CLIP {name:16s} t={t:6.3f}  " + ", ".join(f"{k} x{v}" for k, v in sorted(h.items(), key=lambda kv: -kv[1])))
    print("PASS: no intersection" if not rows else f"FAIL: {len(rows)} pose groups intersect")
    return 0 if not rows else 1


if __name__ == "__main__":
    sys.exit(main())
