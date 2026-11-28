# Map Studio lightmap baker: legacy vs the Rootway method (2026-11-27)

The Rootway method is the headless Cycles bake chain that lit a dressed, multi-room cave map over many review rounds
(Blender 4.5, per-node lightmaps, director-tuned gain and ambient floor, engine-look review renders). This note compares
it with Ghost Studio's Map Studio baker (`core/workflow/map_studio_lightmap_apply.py` plus `core/lighting/*`) and lists
what the new `rootway_v2` profile changes. The legacy profile is unchanged and stays selectable.

Status: the director approved the A/B board on 2026-11-27. `rootway_v2` is the Map Studio default
(`DEFAULT_MAP_STUDIO_BAKE_PROFILE`): the controller uses it when no profile is named, and the Environment tab's lightmap
panel has a "Baker" choice (Rootway v2 / Legacy). A headless `apply_imported_surface_lightmap` call without settings
still uses the legacy `LightmapBakeSettings()`.

A/B (procedural room, 256 px, same UV2 and lights): legacy drew 38 of 236 thin wall faces black and left 60 of 484 wall
triangles without a texel of their own. rootway_v2 drew none black and left 5 of 484 at its 512 px bake. It added
bounce light, soft shadows and see-through card shadows, and baked in 2 to 3 s per surface on the GPU.

| Topic | Legacy Map Studio baker | Rootway method | `rootway_v2` in Ghost |
|---|---|---|---|
| Lighting solve | CPU numpy, direct light only; `use_indirect_approximation` adds a flat `0.08 x diffuse`; shadows are one hard ray per texel (Python BVH, or Open3D when installed) | Cycles path tracing, direct + indirect diffuse (real bounce light), soft shadows from light size | Cycles bake through headless Blender (direct + indirect, soft shadows, coloured bounce from each surface's albedo); the old solver stays for `legacy` |
| UV2 generation and packing | xatlas, padding given in **pixels at the final lightmap size** (good); existing UV2 is used as-is with no margin check | copies UV0 to `LightmapUV`, `average_islands_scale` + `pack_islands(margin=0.004)`: 8 px at 2048 but about 2 px at 512, too tight | xatlas as before, padding at least the margin in pixels; a UV2 margin report (island widths and gaps in pixels at the final size) for generated and existing UV2 |
| Rasterization of thin triangles | texel-centre test only: a triangle narrower than a texel gets no texels and is filled by dilation from whatever island is nearest | Cycles bake raster (4.5); 5.3 improves thin triangles and margins | bake at 2x the final size and reduce with a coverage-weighted 2x2 average, so sub-texel triangles keep their own light |
| Margin and dilation | `pad_islands` then `dilate`: two passes of 3x3 **mean** fill in a per-pixel Python loop; averages across neighbouring islands and is slow at 512+ | Cycles `bake.margin = 8` px (extend) | Cycles margin in pixels at bake size with `ADJACENT_FACES`, then a nearest-texel fill (no averaging across islands) to the margin |
| Samples and denoise | 1 sample per texel (the `samples_per_texel` setting is not used by the solver); no denoise | 192 samples, OptiX denoise | 192 samples (setting), OpenImageDenoise or OptiX denoise (setting) |
| Encode | Reinhard tone map `x / (1 + x)` then gamma 2.2; the surface diffuse colour is multiplied in (`include_diffuse`) although the game multiplies the albedo again | `stored = clip(((E + ambient) x gain)^(1/2.2) / 2)` for the engine's `albedo x lightmap x 2`; gain 1.41; light above about 4.6 x albedo burns out as it will in game | the Rootway encode: gain (1.41) and an RGB ambient floor (world ambient when the module sets one, else 0.085/0.10/0.13); no diffuse multiply |
| Light falloff | `(1 - d/r)^2 x 0.45 x intensity`, no inverse square | Cycles inverse square x window `clamp(1 - (d/r)^2)^2`, zero at the range | the same windowed inverse-square law; authored intensity = irradiance at 1 m |
| Self-illuminated parts | baked like any surface | glowing nodes (`_g` regex) get a flat 0.5 lightmap so the multiply shows their albedo as stored | surfaces with a non-zero `selfillum` colour or a name matching `selfillum_pattern` get a flat 0.5; in the bake they also emit, so their glow spills onto neighbours |
| Alpha cards | opaque occluders | alpha cut kept; see-through shadows | surfaces with `alpha < 1` or a transparency hint cast partial (see-through) shadows; per-texel alpha cut needs the texture and is not wired yet |
| Skipped materials | none | `--skip-mat` regex drops nodes from the bake | `skip_pattern` regex drops surfaces from the bake scene and refuses them as bake targets |
| Per-room reuse / rebake | every apply re-bakes | `--reuse` loads saved linear lightmaps; `--rebake=<regex>` forces rooms | a content-hash cache of the linear bake (geometry, lights, settings): unchanged rooms are reused automatically, a room whose lights or meshes changed re-bakes; a room's surfaces bake in one Blender run |
| Output | RGBA TPC (vanilla `001ebo1` contract, embedded TXI) + TGA (Pillow, bottom-origin descriptor 0x08) | PNG per node | unchanged TPC/TGA writer |
| Review | Map Studio viewport | `k2look`: albedo x lightmap x 2, emission-only Cycles renders and a contact sheet | the A/B board renders the same k2look views for both profiles |

## Open items not changed here

- TPC row order. The Map Studio TPC payload is written top row first (row 0 = v 1), the TGA sidecar bottom-origin. That
  matches Ghost's own viewport and PyKotor, but has no in-game proof (`engine_game_proof: False`). A retail check
  through PyKotor failed because PyKotor did not decode the 001EBO MDX vertex streams; repeat it with Ghost's own MDL
  reader before trusting either orientation.
- Engine composite. The Rootway encode assumes `albedo x lightmap x 2`. Ghost's reverse-engineering notes model the
  engine as `D x (v0 + LM)` (DC-1, never observed in game). The `kotor_engine` lighting model is untouched.
