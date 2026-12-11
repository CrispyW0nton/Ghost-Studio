"""Optional screen-space look pass and procedural preview sun.

Scene/output are display-referred RGBA8; depth is raw OpenGL [0,1].
The pass owns its attachments and never samples the target it writes.
"""

from __future__ import annotations

import logging
import math
from typing import NamedTuple

import moderngl
import numpy as np

from src.adapters.rendering.moderngl_bloom import _FULLSCREEN_VERT
from src.core.rendering.renderer_settings import LookSettings
from src.math.gpu_math import _mat4_tobytes

log = logging.getLogger(__name__)


class PreviewSun(NamedTuple):
    direction: tuple[float, float, float]  # world-space direction toward sun
    color: tuple[float, float, float]
    intensity: float
    ambient: float
    sky: tuple[float, float, float]

    def light_record(self) -> dict:
        return {
            "enabled": 1, "kind": 1, "ambient_only": 0, "pos": (0.0, 0.0, 0.0),
            "dir": tuple(-v for v in self.direction), "color": self.color,
            "radius": 1.0, "intensity": self.intensity, "cone_cos": 0.0, "area_size": 0.0,
        }


def preview_sun(hours: float) -> PreviewSun:
    angle = (hours - 6.0) * math.tau / 24.0
    altitude = math.sin(angle)
    day = min(1.0, max(0.0, (altitude + 0.12) / 0.65))
    day = day * day * (3.0 - 2.0 * day)
    warm = min(1.0, max(0.0, 1.0 - abs(altitude) / 0.45))
    dawn = warm * min(1.0, max(0.0, (altitude + 0.2) / 0.22))

    def mix(a, b, amount):
        return tuple(x + (y - x) * amount for x, y in zip(a, b))

    sky = mix((0.025, 0.045, 0.11), (0.39, 0.64, 0.85), day)
    sky = mix(sky, (0.68, 0.39, 0.26), dawn * 0.8)
    color = mix((1.0, 0.95, 0.82), (1.0, 0.48, 0.23), warm)
    return PreviewSun((math.cos(angle), 0.0, altitude), color,
                      max(0.0, altitude) ** 0.55 * 1.05, 0.10 + 0.30 * day, sky)


_LOOK_FRAG = """
#version 330
uniform sampler2D u_scene;
uniform sampler2D u_depth;
uniform vec2 u_pixel;
uniform mat4 u_inv_vp;
uniform vec3 u_eye;
uniform vec3 u_forward;
uniform float u_proj_y;
uniform bool u_ao;
uniform float u_ao_strength;
uniform float u_ao_radius;
uniform bool u_fxaa;
uniform float u_fxaa_strength;
uniform bool u_grade;
uniform float u_exposure;
uniform float u_contrast;
uniform float u_saturation;
uniform vec3 u_tint;
uniform float u_tint_strength;
uniform float u_vignette;
uniform bool u_film;
uniform bool u_fog;
uniform float u_distance_density;
uniform float u_height_density;
uniform float u_height_base;
uniform float u_height_falloff;
uniform vec3 u_fog_color;
uniform bool u_shafts;
uniform float u_shafts_strength;
uniform vec3 u_sun_screen;
uniform vec3 u_sun_color;
in vec2 v_uv;
out vec4 fragColor;

float luma(vec3 c) { return dot(c, vec3(0.2126, 0.7152, 0.0722)); }
float depthAt(vec2 uv) { return texture(u_depth, uv).r; }
vec3 worldAt(vec2 uv, float depth) {
    // Depth is nearest-filtered; reconstruct at the sampled texel center.
    uv = clamp((floor(uv/u_pixel)+0.5)*u_pixel, 0.5*u_pixel, 1.0-0.5*u_pixel);
    vec4 h = u_inv_vp * vec4(uv * 2.0 - 1.0, depth * 2.0 - 1.0, 1.0);
    return h.xyz / h.w;
}
vec3 deltaAt(vec2 uv, vec3 p) {
    return worldAt(uv, depthAt(uv)) - p;
}
bool inside(vec2 uv) {
    return all(greaterThanEqual(uv, vec2(0.0))) && all(lessThanEqual(uv, vec2(1.0)));
}

vec3 fxaa(vec2 uv, vec3 center) {
    vec3 nw = texture(u_scene, uv + vec2(-1, 1) * u_pixel).rgb;
    vec3 ne = texture(u_scene, uv + vec2(1, 1) * u_pixel).rgb;
    vec3 sw = texture(u_scene, uv + vec2(-1, -1) * u_pixel).rgb;
    vec3 se = texture(u_scene, uv + vec2(1, -1) * u_pixel).rgb;
    float m = luma(center), a = luma(nw), b = luma(ne), c = luma(sw), d = luma(se);
    float low = min(m, min(min(a,b), min(c,d)));
    float high = max(m, max(max(a,b), max(c,d)));
    if (high - low < max(0.035, high * 0.125)) return center;
    vec2 dir = vec2(-((a+b)-(c+d)), (a+c)-(b+d));
    float reduce = max((a+b+c+d) * 0.03125, 0.0078125);
    dir = clamp(dir / (min(abs(dir.x), abs(dir.y)) + reduce),
                vec2(-8.0), vec2(8.0)) * u_pixel;
    vec3 first = 0.5 * (texture(u_scene, uv - dir/6.0).rgb + texture(u_scene, uv + dir/6.0).rgb);
    vec3 second = first*0.5 + 0.25*(texture(u_scene, uv-dir*0.5).rgb + texture(u_scene, uv+dir*0.5).rgb);
    float candidate = luma(second);
    return mix(center, (candidate < low || candidate > high) ? first : second, u_fxaa_strength);
}

float ambientOcclusion(vec3 p) {
    vec2 x = vec2(u_pixel.x, 0.0), y = vec2(0.0, u_pixel.y);
    vec3 r = deltaAt(v_uv+x, p), l = -deltaAt(v_uv-x, p);
    vec3 t = deltaAt(v_uv+y, p), b = -deltaAt(v_uv-y, p);
    vec3 dx = dot(r,r) < dot(l,l) ? r : l;
    vec3 dy = dot(t,t) < dot(b,b) ? t : b;
    vec3 crossNorm = cross(dx, dy);
    float normSq = dot(crossNorm, crossNorm);
    if (normSq < 1e-14) return 1.0;
    vec3 n = crossNorm * inversesqrt(normSq);
    if (dot(n, u_eye-p) < 0.0) n = -n;
    float z = max(dot(p-u_eye, u_forward), 0.02);
    float radiusPx = clamp(u_ao_radius * u_proj_y / (2.0*z*u_pixel.y), 2.0, 80.0);
    float occ = 0.0;
    for (int i=0; i<16; ++i) {
        float a = (float(i % 8) + (i>=8 ? 0.5 : 0.0)) * 0.78539816;
        float ring = i < 8 ? 0.38 : 0.9;
        vec2 uv = v_uv + vec2(cos(a), sin(a))*radiusPx*ring*u_pixel;
        if (!inside(uv)) continue;
        float depth = depthAt(uv);
        if (depth >= 1.0) continue;
        vec3 v = worldAt(uv, depth)-p;
        float dist = length(v);
        if (dist < 0.002 || dist > u_ao_radius) continue;
        occ += max(0.0, dot(n, v/dist)-0.08) * (1.0-smoothstep(0.0,u_ao_radius,dist));
    }
    return clamp(1.0 - occ*u_ao_strength/8.0, 0.15, 1.0);
}

float fogAmount(vec3 p) {
    float dist = length(p-u_eye);
    float layer = 0.0;
    for (int i=0; i<4; ++i) {
        float z = mix(u_eye.z, p.z, (float(i)+0.5)/4.0);
        layer += exp(-max(0.0, z-u_height_base)*u_height_falloff);
    }
    return 1.0-exp(-dist*(u_distance_density + u_height_density*layer*0.25));
}

vec3 sunShafts() {
    if (u_sun_screen.z <= 0.0) return vec3(0.0);
    vec2 delta = u_sun_screen.xy-v_uv;
    float glow = 0.0;
    for (int i=1; i<=16; ++i) {
        float t = float(i)/16.0;
        vec2 uv = v_uv + delta*t;
        if (inside(uv) && depthAt(uv)>=1.0) glow += 1.0;
    }
    return u_sun_color * (glow/16.0) * exp(-length(delta)*3.4) *
           u_sun_screen.z * u_shafts_strength;
}

void main() {
    vec4 source = texture(u_scene, v_uv);
    vec3 c = source.rgb;
    if (u_fxaa) c = fxaa(v_uv, c);
    if (u_ao || u_fog) {
        float depth = depthAt(v_uv);
        if (depth < 1.0) {
            vec3 p = worldAt(v_uv, depth);
            if (u_ao) c *= ambientOcclusion(p);
            if (u_fog) c = mix(c, u_fog_color, fogAmount(p));
        }
    }
    if (u_shafts) c += sunShafts();
    if (u_grade) {
        c *= exp2(u_exposure);
        c = max(vec3(0.0), (c-0.5)*u_contrast+0.5);
        c = max(vec3(0.0), mix(vec3(luma(c)), c, u_saturation));
        c *= mix(vec3(1.0),u_tint,u_tint_strength);
        // Filmic shoulder/toe for the existing display-referred target.
        if (u_film) c = (c*(2.51*c+0.03))/(c*(2.43*c+0.59)+0.14);
        float edge = smoothstep(0.3, 0.71, length(v_uv-0.5));
        c *= 1.0-u_vignette*edge*0.8;
    }
    fragColor = vec4(clamp(c, 0.0, 1.0),source.a);
}
"""


class ModernGLLookPass:
    """Lazily allocate a sampleable scene/depth target and a separate output."""

    def __init__(self) -> None:
        self.program = self.vao = None
        self.scene = self.color = self.depth = self.output = self.result = None
        self.size = (0, 0)
        self.failed = False

    def _release_targets(self) -> None:
        for resource in (self.scene, self.output, self.color, self.depth, self.result):
            if resource is not None:
                try:
                    resource.release()
                except Exception:
                    log.debug("Look target release failed", exc_info=True)
        self.scene = self.color = self.depth = self.output = self.result = None
        self.size = (0, 0)

    def release(self) -> None:
        self._release_targets()
        for resource in (self.vao, self.program):
            if resource is not None:
                try:
                    resource.release()
                except Exception:
                    log.debug("Look shader release failed", exc_info=True)
        self.program = self.vao = None

    def prepare(self, ctx, width: int, height: int):
        if self.failed:
            return None
        try:
            if self.program is None:
                self.program = ctx.program(vertex_shader=_FULLSCREEN_VERT, fragment_shader=_LOOK_FRAG)
                self.vao = ctx.vertex_array(self.program, [])
            if self.size != (width, height):
                self._release_targets()
                self.size = (width, height)
                self.color = ctx.texture(self.size, 4)
                self.depth = ctx.depth_texture(self.size)
                self.result = ctx.texture(self.size, 4)
                self.depth.compare_func = ""
                self.depth.filter = (moderngl.NEAREST, moderngl.NEAREST)
                self.color.filter = (moderngl.LINEAR, moderngl.LINEAR)
                for tex in (self.color, self.depth, self.result):
                    tex.repeat_x = tex.repeat_y = False
                self.scene = ctx.framebuffer(color_attachments=[self.color], depth_attachment=self.depth)
                self.output = ctx.framebuffer(color_attachments=[self.result])
            return self.scene
        except Exception:
            log.warning("Look pass setup failed; using the original renderer", exc_info=True)
            self.failed = True
            self.release()
            return None

    def apply(self, ctx, blend_submission, look: LookSettings, proj, view, eye, target, sun: PreviewSun | None):
        """Render after bloom, before readback. The scene/depth remain untouched."""
        if self.failed or self.output is None:
            return self.scene
        try:
            vp = np.asarray(proj) @ np.asarray(view)
            inv_vp = np.linalg.inv(vp)
            forward = np.asarray(target, dtype=float)-np.asarray(eye, dtype=float)
            forward /= max(1e-8, np.linalg.norm(forward))
            direction = sun.direction if sun is not None else (0.4839, 0.3519, 0.7918)
            clip = vp @ np.array((*direction, 0.0))
            screen = (0.5, 0.5, 0.0)
            if clip[3] > 1e-6:
                xy = clip[:2]/clip[3]*0.5+0.5
                visible = max(0.0, 1.0-max(abs(xy[0]-0.5), abs(xy[1]-0.5))*1.6)
                screen = (*map(float, xy), visible * (min(1.0, sun.intensity) if sun is not None else 1.0))

            self.output.use()
            ctx.viewport = (0, 0, *self.size)
            ctx.disable(moderngl.DEPTH_TEST | moderngl.CULL_FACE)
            blend_submission.apply(ctx, enabled=False)
            ctx.wireframe = False
            self.color.use(location=0)
            self.depth.use(location=1)
            self.program["u_inv_vp"].write(_mat4_tobytes(inv_vp))
            values = {
                "u_scene": 0, "u_depth": 1, "u_pixel": (1/self.size[0], 1/self.size[1]),
                "u_eye": tuple(eye), "u_forward": tuple(forward), "u_proj_y": float(proj[1, 1]),
                "u_ao": look.ao_enabled, "u_ao_strength": look.ao_strength, "u_ao_radius": look.ao_radius,
                "u_fxaa": look.fxaa_enabled, "u_fxaa_strength": look.fxaa_strength,
                "u_grade": look.grade_enabled, "u_exposure": look.exposure, "u_contrast": look.contrast,
                "u_saturation": look.saturation, "u_tint": look.tint, "u_tint_strength": look.tint_strength,
                "u_vignette": look.vignette, "u_film": look.film_tone_map,
                "u_fog": look.fog_enabled, "u_distance_density": look.distance_density,
                "u_height_density": look.height_density, "u_height_base": look.height_base,
                "u_height_falloff": look.height_falloff, "u_fog_color": look.fog_color,
                "u_shafts": look.shafts_enabled, "u_shafts_strength": look.shafts_strength,
                "u_sun_screen": screen, "u_sun_color": sun.color if sun is not None else (1.0, 0.94, 0.82),
            }
            for name, value in values.items():
                self.program[name].value = value
            self.vao.render(mode=moderngl.TRIANGLES, vertices=3)
            return self.output
        except Exception:
            log.warning("Look post-processing failed; displaying the scene", exc_info=True)
            self.failed = True
            return self.scene
        finally:
            self.scene.use()
            ctx.enable(moderngl.DEPTH_TEST)
