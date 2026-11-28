"""Image-space helpers for the ``rootway_v2`` lightmap profile (numpy only, no Blender).

The profile follows a Cycles bake chain that was tuned over many engine-look reviews:

* lightmaps are baked as linear diffuse light ``E`` (direct + indirect, no albedo) and encoded for an engine that draws
  ``albedo x lightmap x 2``:  ``stored = clip(((E + ambient) x gain) ^ (1 / 2.2) / 2, 0, 1)``.  Light above about
  ``4.6 x albedo`` burns out, as it will in game;
* self-illuminated surfaces get a flat stored 0.5, so the multiply shows their albedo as stored;
* margins are counted in pixels at the final lightmap size.

Raster convention (same as ``LightmapRasterizer``): texel ``(x, y)`` has its centre at
``u = (x + 0.5) / res``, ``v = 1 - (y + 0.5) / res``; row 0 is v = 1.
"""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np

try:  # scipy gives exact nearest-texel fills; the fallback is an iterative numpy dilation
    from scipy import ndimage as _ndimage
except Exception:  # pragma: no cover - optional dependency
    _ndimage = None

ROOTWAY_GAIN = 1.41
ROOTWAY_AMBIENT_FLOOR = (0.085, 0.10, 0.13)
SELFILLUM_STORED = 0.5


def encode_rootway(E: np.ndarray, gain: float = ROOTWAY_GAIN, ambient: Sequence[float] = ROOTWAY_AMBIENT_FLOOR) -> np.ndarray:
    """Linear diffuse light -> stored lightmap value in [0, 1] for ``albedo x lightmap x 2``."""

    amb = np.asarray(tuple(ambient)[:3], dtype=np.float32)
    value = (np.maximum(np.asarray(E, dtype=np.float32), 0.0) + amb) * float(gain)
    return np.clip(np.power(value, 1.0 / 2.2) / 2.0, 0.0, 1.0)


def triangle_texel_map(uvs: np.ndarray, faces: np.ndarray, res: int) -> np.ndarray:
    """Triangle index covering each texel centre (-1 = empty), vectorized per triangle."""

    uvs = np.asarray(uvs, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    out = np.full((res, res), -1, dtype=np.int32)
    if len(faces) == 0:
        return out
    px = uvs[:, 0] * res - 0.5            # texel-space x of each UV
    py = (1.0 - uvs[:, 1]) * res - 0.5     # texel-space y (row) of each UV
    for t, (a, b, c) in enumerate(faces):
        xs = px[[a, b, c]]
        ys = py[[a, b, c]]
        x0, x1 = max(0, int(math.floor(xs.min()))), min(res - 1, int(math.ceil(xs.max())))
        y0, y1 = max(0, int(math.floor(ys.min()))), min(res - 1, int(math.ceil(ys.max())))
        if x1 < x0 or y1 < y0:
            continue
        gx, gy = np.meshgrid(np.arange(x0, x1 + 1, dtype=np.float64), np.arange(y0, y1 + 1, dtype=np.float64))
        d = (ys[1] - ys[2]) * (xs[0] - xs[2]) + (xs[2] - xs[1]) * (ys[0] - ys[2])
        if abs(d) < 1e-12:
            continue
        b0 = ((ys[1] - ys[2]) * (gx - xs[2]) + (xs[2] - xs[1]) * (gy - ys[2])) / d
        b1 = ((ys[2] - ys[0]) * (gx - xs[2]) + (xs[0] - xs[2]) * (gy - ys[2])) / d
        inside = (b0 >= -1e-9) & (b1 >= -1e-9) & (1.0 - b0 - b1 >= -1e-9)
        out[y0:y1 + 1, x0:x1 + 1][inside] = t
    return out


def face_islands(faces: np.ndarray, uvs: np.ndarray | None = None) -> np.ndarray:
    """Island id per face: faces that share a UV2 vertex belong to one island.  With ``uvs``, vertices at the same UV2
    position count as shared too (atlas generators weld coincident positions, so one chart can span faces that share
    no vertex index)."""

    faces = np.asarray(faces, dtype=np.int64)
    if uvs is not None and len(faces):
        key = np.round(np.asarray(uvs, dtype=np.float64) * 65536.0).astype(np.int64)
        _, canon = np.unique(key, axis=0, return_inverse=True)
        faces = np.asarray(canon, dtype=np.int64).reshape(-1)[faces]
    parent = list(range(int(faces.max()) + 1 if len(faces) else 0))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b, c in faces:
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = ra
    roots = np.array([find(int(a)) for a in faces[:, 0]], dtype=np.int64)
    _, ids = np.unique(roots, return_inverse=True)
    return ids.astype(np.int32)


def margin_report(uvs: np.ndarray, faces: np.ndarray, res: int, margin_px: int) -> dict:
    """UV2 checks in pixels at the final lightmap size: thin triangles, islands with no texel of their own, and gaps
    between islands (bilinear filtering reads one texel across a gap under 2 px)."""

    uvs = np.asarray(uvs, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    if len(faces) == 0:
        return {"islands": 0}
    island = face_islands(faces, uvs)
    tmap = triangle_texel_map(uvs, faces, res)
    p = np.stack([uvs[:, 0] * res, (1.0 - uvs[:, 1]) * res], 1)
    a, b, c = p[faces[:, 0]], p[faces[:, 1]], p[faces[:, 2]]
    area = 0.5 * np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1]))
    perim = np.linalg.norm(b - a, axis=1) + np.linalg.norm(c - b, axis=1) + np.linalg.norm(a - c, axis=1)
    in_diameter = np.where(perim > 0, 4.0 * area / np.maximum(perim, 1e-12), 0.0)
    texel_island = np.where(tmap >= 0, island[np.clip(tmap, 0, None)], -1)
    n_islands = int(island.max()) + 1
    own = np.bincount(texel_island[texel_island >= 0], minlength=n_islands)
    gaps = []
    if _ndimage is not None and n_islands > 1:
        for i in range(n_islands):
            mine = texel_island == i
            if not mine.any():
                continue
            others = (texel_island >= 0) & ~mine
            ys, xs = np.nonzero(mine)
            pad = max(4, 2 * int(margin_px) + 2)
            y0, y1 = max(0, ys.min() - pad), min(res, ys.max() + pad + 1)
            x0, x1 = max(0, xs.min() - pad), min(res, xs.max() + pad + 1)
            if not others[y0:y1, x0:x1].any():
                continue
            dist = _ndimage.distance_transform_edt(~others[y0:y1, x0:x1])
            gaps.append(float(dist[mine[y0:y1, x0:x1]].min()) - 1.0)   # empty texels between the two islands
    gaps_arr = np.asarray(gaps, dtype=np.float64)
    return {
        "resolution": int(res),
        "margin_pixels": int(margin_px),
        "islands": n_islands,
        "triangles": int(len(faces)),
        "thin_triangles_under_1px": int((in_diameter < 1.0).sum()),
        "islands_without_own_texel": int((own == 0).sum()),
        "texel_coverage": round(float((tmap >= 0).mean()), 4),
        "min_island_gap_px": round(float(gaps_arr.min()), 2) if gaps_arr.size else None,
        "islands_closer_than_2px": int((gaps_arr < 2.0).sum()) if gaps_arr.size else 0,
        "islands_closer_than_margin": int((gaps_arr < float(margin_px)).sum()) if gaps_arr.size else 0,
    }


def nearest_fill(image: np.ndarray, mask: np.ndarray, max_px: int) -> np.ndarray:
    """Copy each empty texel within ``max_px`` from its nearest valid texel (no averaging across islands)."""

    out = np.array(image, dtype=np.float32, copy=True)
    mask = np.asarray(mask, dtype=bool)
    if mask.all() or not mask.any() or max_px <= 0:
        return out
    if _ndimage is not None:
        dist, (iy, ix) = _ndimage.distance_transform_edt(~mask, return_indices=True)
        fill = (~mask) & (dist <= float(max_px))
        out[fill] = out[iy[fill], ix[fill]]
        return out
    cur = mask.copy()
    for _ in range(int(max_px)):
        grown = cur.copy()
        for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0)):
            src = np.roll(np.roll(cur, dy, 0), dx, 1)
            vals = np.roll(np.roll(out, dy, 0), dx, 1)
            take = src & ~grown
            out[take] = vals[take]
            grown |= take
        cur = grown
    return out


def reduce_supersampled(E: np.ndarray, coverage: np.ndarray, factor: int) -> tuple[np.ndarray, np.ndarray]:
    """Average ``factor x factor`` blocks, weighting covered sub-texels; a final texel is covered when any of its
    sub-texels is, so a triangle thinner than a final texel still owns the texels it crosses."""

    if factor <= 1:
        return np.asarray(E, dtype=np.float32), np.asarray(coverage, dtype=bool)
    h, w = coverage.shape
    r = h // factor
    blocks = np.asarray(E, dtype=np.float32).reshape(r, factor, r, factor, 3)
    cov = np.asarray(coverage, dtype=np.float32).reshape(r, factor, r, factor)
    n = cov.sum(axis=(1, 3))
    weighted = (blocks * cov[..., None]).sum(axis=(1, 3)) / np.maximum(n, 1.0)[..., None]
    plain = blocks.mean(axis=(1, 3))
    return np.where((n > 0)[..., None], weighted, plain).astype(np.float32), n > 0


def island_denoise(E: np.ndarray, texel_island: np.ndarray, radius: int = 2, sigma_rel: float = 0.25) -> np.ndarray:
    """Edge-preserving filter that never mixes islands: a joint bilateral over a (2r+1)^2 window whose weights are
    zero across island boundaries and fall off with relative luminance difference (keeps shadow edges)."""

    E = np.asarray(E, dtype=np.float32)
    lum = E.mean(axis=2)
    acc = np.zeros_like(E)
    wsum = np.zeros(lum.shape, dtype=np.float32)
    valid = texel_island >= 0
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            sh = np.roll(np.roll(E, dy, 0), dx, 1)
            sl = np.roll(np.roll(lum, dy, 0), dx, 1)
            si = np.roll(np.roll(texel_island, dy, 0), dx, 1)
            spatial = math.exp(-(dy * dy + dx * dx) / (2.0 * max(radius, 1) ** 2))
            rel = (sl - lum) / (np.maximum(lum, sl) * sigma_rel + 1e-4)
            w = spatial * np.exp(-0.5 * rel * rel) * (si == texel_island)
            acc += sh * w[..., None]
            wsum += w
    out = np.where(valid[..., None], acc / np.maximum(wsum, 1e-8)[..., None], E)
    return out.astype(np.float32)


def bilinear_sample(image: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """GPU-style bilinear lookup (clamp to edge) at UV coordinates, in the raster convention above."""

    res = image.shape[0]
    x = np.asarray(u, dtype=np.float64) * res - 0.5
    y = (1.0 - np.asarray(v, dtype=np.float64)) * res - 0.5
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0)[..., None]
    fy = (y - y0)[..., None]
    x0c, x1c = np.clip(x0, 0, res - 1), np.clip(x0 + 1, 0, res - 1)
    y0c, y1c = np.clip(y0, 0, res - 1), np.clip(y0 + 1, 0, res - 1)
    top = image[y0c, x0c] * (1 - fx) + image[y0c, x1c] * fx
    bot = image[y1c, x0c] * (1 - fx) + image[y1c, x1c] * fx
    return top * (1 - fy) + bot * fy


__all__ = (
    "ROOTWAY_AMBIENT_FLOOR",
    "ROOTWAY_GAIN",
    "SELFILLUM_STORED",
    "bilinear_sample",
    "encode_rootway",
    "face_islands",
    "island_denoise",
    "margin_report",
    "nearest_fill",
    "reduce_supersampled",
    "triangle_texel_map",
)
