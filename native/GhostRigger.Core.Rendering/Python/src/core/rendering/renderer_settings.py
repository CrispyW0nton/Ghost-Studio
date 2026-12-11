"""Renderer settings read from GhostRigger settings.json."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from src.core.rendering.renderer_backend import RendererBackend, supported_renderer_backend


def _safe_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _safe_int(value: object, default: int, minimum: int = 1) -> int:
    try:
        return max(int(minimum), int(value))
    except Exception:
        return max(int(minimum), int(default))


def _safe_float(value: object, default: float, minimum: float = 0.0) -> float:
    try:
        return max(float(minimum), float(value))
    except Exception:
        return max(float(minimum), float(default))


@dataclass(frozen=True)
class LookSettings:
    """Editor-only look controls. Neutral defaults leave the legacy path alone."""

    ao_enabled: bool = False
    ao_strength: float = 0.65
    ao_radius: float = 0.35
    fxaa_enabled: bool = False
    fxaa_strength: float = 1.0
    grade_enabled: bool = False
    exposure: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    tint: tuple[float, float, float] = (1.0, 1.0, 1.0)
    tint_strength: float = 0.0
    vignette: float = 0.0
    film_tone_map: bool = False
    fog_enabled: bool = False
    distance_density: float = 0.025
    height_density: float = 0.06
    height_base: float = 0.0
    height_falloff: float = 0.5
    fog_color: tuple[float, float, float] = (0.53, 0.62, 0.68)
    time_enabled: bool = False
    time_hours: float = 12.0
    shafts_enabled: bool = False
    shafts_strength: float = 0.35

    @property
    def post_enabled(self) -> bool:
        return any((self.ao_enabled, self.fxaa_enabled, self.grade_enabled,
                    self.fog_enabled, self.shafts_enabled))

    @classmethod
    def from_dict(cls, values: object) -> "LookSettings":
        if not isinstance(values, dict):
            return cls()

        def number(value, default, low, high):
            try:
                value = float(value)
                return min(high, max(low, value)) if math.isfinite(value) else default
            except (TypeError, ValueError, OverflowError):
                return default
        defaults = asdict(cls())
        result = {}
        ranges = {
            "ao_strength": (0, 2), "ao_radius": (0.05, 3), "fxaa_strength": (0, 1),
            "exposure": (-3, 3), "contrast": (0.5, 1.5), "saturation": (0, 2),
            "tint_strength": (0, 1), "vignette": (0, 1),
            "distance_density": (0, 0.3), "height_density": (0, 0.3),
            "height_base": (-20, 20), "height_falloff": (0.05, 3),
            "time_hours": (0, 24), "shafts_strength": (0, 1),
        }
        for key, default in defaults.items():
            value = values.get(key, default)
            if isinstance(default, bool):
                if isinstance(value, str):
                    value = value.strip().lower()
                    result[key] = value in {"true", "yes", "on", "1"} if value in {
                        "true", "yes", "on", "1", "false", "no", "off", "0"
                    } else default
                else:
                    result[key] = bool(value) if isinstance(value, (bool, int)) and value in (0, 1) else default
            elif isinstance(default, tuple):
                result[key] = tuple(number(v, d, 0, 1) for v, d in zip(value, default)) \
                    if isinstance(value, (list, tuple)) and len(value) == 3 else default
            else:
                result[key] = number(value, default, *ranges[key])
        return cls(**result)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RendererSettings:
    backend: RendererBackend = RendererBackend.MODERNGL_GL330
    preferred_windows_backend: RendererBackend = RendererBackend.WGPU_D3D12
    allow_fallback: bool = True
    show_renderer_diagnostics: bool = True
    force_safe_mode: bool = False
    target_fps: int = 60
    idle_render_mode: str = "dirty_only"
    throttle_diagnostics: bool = True
    diagnostics_hz: float = 2.0
    overlay_dirty_rendering: bool = True
    bloom_enabled: bool = True
    bloom_threshold: float = 0.82
    bloom_strength: float = 0.18
    wgpu_enable_batching: bool = True
    wgpu_enable_instancing: bool = True
    wgpu_enable_frustum_culling: bool = True
    wgpu_enable_lazy_upload: bool = True
    wgpu_enable_texture_arrays: bool = False
    wgpu_enable_texture_atlas: bool = False
    wgpu_pick_on_demand_only: bool = True
    wgpu_cache_render_queue: bool = True
    wgpu_cache_draw_items: bool = True
    wgpu_profile_frames: bool = False
    wgpu_profile_gpu_frames: bool = False
    wgpu_dynamic_quality: bool = True
    wgpu_max_texture_memory_mb: int = 512
    wgpu_max_uploads_per_frame: int = 16
    dynamic_quality_large_scene_threshold: int = 5000
    dynamic_quality_simplify_while_navigating: bool = True
    look: LookSettings = LookSettings()

    @classmethod
    def from_settings(cls, settings: dict | None) -> "RendererSettings":
        values = dict((settings or {}).get("renderer") or {})
        wgpu_values = dict(values.get("wgpu") or {})
        dynamic_quality = dict(values.get("dynamic_quality") or {})
        return cls(
            backend=supported_renderer_backend(values.get("backend", RendererBackend.MODERNGL_GL330.value)),
            preferred_windows_backend=supported_renderer_backend(
                values.get("preferred_windows_backend", RendererBackend.WGPU_D3D12.value)
            ),
            allow_fallback=_safe_bool(values.get("allow_fallback", True), True),
            show_renderer_diagnostics=_safe_bool(values.get("show_renderer_diagnostics", True), True),
            force_safe_mode=_safe_bool(values.get("force_safe_mode", False), False),
            target_fps=_safe_int(values.get("target_fps", 60), 60),
            idle_render_mode=str(values.get("idle_render_mode", "dirty_only") or "dirty_only"),
            throttle_diagnostics=_safe_bool(values.get("throttle_diagnostics", True), True),
            diagnostics_hz=_safe_float(values.get("diagnostics_hz", 2.0), 2.0, minimum=0.1),
            overlay_dirty_rendering=_safe_bool(values.get("overlay_dirty_rendering", True), True),
            bloom_enabled=_safe_bool(values.get("bloom_enabled", True), True),
            bloom_threshold=min(2.0, _safe_float(values.get("bloom_threshold", 0.82), 0.82)),
            bloom_strength=min(1.0, _safe_float(values.get("bloom_strength", 0.18), 0.18)),
            wgpu_enable_batching=_safe_bool(wgpu_values.get("enable_batching", values.get("wgpu_enable_batching", True)), True),
            wgpu_enable_instancing=_safe_bool(wgpu_values.get("enable_instancing", values.get("wgpu_enable_instancing", True)), True),
            wgpu_enable_frustum_culling=_safe_bool(wgpu_values.get("enable_frustum_culling", values.get("wgpu_enable_frustum_culling", True)), True),
            wgpu_enable_lazy_upload=_safe_bool(wgpu_values.get("enable_lazy_upload", values.get("wgpu_enable_lazy_upload", True)), True),
            wgpu_enable_texture_arrays=_safe_bool(wgpu_values.get("enable_texture_arrays", values.get("wgpu_enable_texture_arrays", False)), False),
            wgpu_enable_texture_atlas=_safe_bool(wgpu_values.get("enable_texture_atlas", values.get("wgpu_enable_texture_atlas", False)), False),
            wgpu_pick_on_demand_only=_safe_bool(wgpu_values.get("pick_on_demand_only", values.get("wgpu_pick_on_demand_only", True)), True),
            wgpu_cache_render_queue=_safe_bool(wgpu_values.get("cache_render_queue", values.get("wgpu_cache_render_queue", True)), True),
            wgpu_cache_draw_items=_safe_bool(wgpu_values.get("cache_draw_items", values.get("wgpu_cache_draw_items", True)), True),
            wgpu_profile_frames=_safe_bool(
                wgpu_values.get(
                    "profile_cpu_frames",
                    wgpu_values.get("profile_frames", values.get("wgpu_profile_frames", False)),
                ),
                False,
            ),
            wgpu_profile_gpu_frames=_safe_bool(wgpu_values.get("profile_gpu_frames", values.get("wgpu_profile_gpu_frames", False)), False),
            wgpu_dynamic_quality=_safe_bool(wgpu_values.get("dynamic_quality", values.get("wgpu_dynamic_quality", True)), True),
            wgpu_max_texture_memory_mb=_safe_int(wgpu_values.get("max_texture_memory_mb", values.get("wgpu_max_texture_memory_mb", 512)), 512),
            wgpu_max_uploads_per_frame=_safe_int(wgpu_values.get("max_uploads_per_frame", values.get("wgpu_max_uploads_per_frame", 16)), 16),
            dynamic_quality_large_scene_threshold=_safe_int(
                dynamic_quality.get("large_scene_threshold", values.get("dynamic_quality_large_scene_threshold", 5000)),
                5000,
            ),
            dynamic_quality_simplify_while_navigating=_safe_bool(
                dynamic_quality.get("simplify_while_navigating", values.get("dynamic_quality_simplify_while_navigating", True)),
                True,
            ),
            look=LookSettings.from_dict(values.get("look")),
        )

    def to_settings_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend.value,
            "preferred_windows_backend": self.preferred_windows_backend.value,
            "allow_fallback": self.allow_fallback,
            "show_renderer_diagnostics": self.show_renderer_diagnostics,
            "force_safe_mode": self.force_safe_mode,
            "target_fps": self.target_fps,
            "idle_render_mode": self.idle_render_mode,
            "throttle_diagnostics": self.throttle_diagnostics,
            "diagnostics_hz": self.diagnostics_hz,
            "overlay_dirty_rendering": self.overlay_dirty_rendering,
            "bloom_enabled": self.bloom_enabled,
            "bloom_threshold": self.bloom_threshold,
            "bloom_strength": self.bloom_strength,
            "look": self.look.to_dict(),
            "wgpu": {
                "enable_batching": self.wgpu_enable_batching,
                "enable_instancing": self.wgpu_enable_instancing,
                "enable_frustum_culling": self.wgpu_enable_frustum_culling,
                "enable_lazy_upload": self.wgpu_enable_lazy_upload,
                "enable_texture_arrays": self.wgpu_enable_texture_arrays,
                "enable_texture_atlas": self.wgpu_enable_texture_atlas,
                "pick_on_demand_only": self.wgpu_pick_on_demand_only,
                "cache_render_queue": self.wgpu_cache_render_queue,
                "cache_draw_items": self.wgpu_cache_draw_items,
                "profile_frames": self.wgpu_profile_frames,
                "profile_cpu_frames": self.wgpu_profile_frames,
                "profile_gpu_frames": self.wgpu_profile_gpu_frames,
                "dynamic_quality": self.wgpu_dynamic_quality,
                "max_texture_memory_mb": self.wgpu_max_texture_memory_mb,
                "max_uploads_per_frame": self.wgpu_max_uploads_per_frame,
            },
            "dynamic_quality": {
                "enabled": self.wgpu_dynamic_quality,
                "large_scene_threshold": self.dynamic_quality_large_scene_threshold,
                "simplify_while_navigating": self.dynamic_quality_simplify_while_navigating,
            },
        }

    @staticmethod
    def apply_defaults(settings: dict) -> dict:
        renderer = settings.setdefault("renderer", {})
        defaults = RendererSettings().to_settings_dict()
        for key, value in defaults.items():
            renderer.setdefault(key, value)
        renderer["backend"] = supported_renderer_backend(renderer.get("backend")).value
        renderer["preferred_windows_backend"] = supported_renderer_backend(
            renderer.get("preferred_windows_backend")
        ).value
        wgpu = renderer.setdefault("wgpu", {})
        for key, value in defaults["wgpu"].items():
            wgpu.setdefault(key, value)
        dynamic_quality = renderer.setdefault("dynamic_quality", {})
        for key, value in defaults["dynamic_quality"].items():
            dynamic_quality.setdefault(key, value)
        return settings
