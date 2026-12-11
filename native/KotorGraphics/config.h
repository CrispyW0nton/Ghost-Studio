#pragma once

#include <windows.h>

namespace graphics {

enum Setting {
    Enabled, ToggleKey, FxaaOn, Fxaa, AoOn, Ao, BloomOn, Bloom, ToneOn, Tone, Exposure,
    GradeOn, Grade, Saturation, Contrast, Temperature, Tint, Lift, SharpenOn, Sharpen,
    FogOn, Fog, VignetteOn, Vignette, GrainOn, Grain, RaysOn, Rays, DayOn, Day, Hour,
    SettingCount
};

struct Config {
    float values[SettingCount];
    float operator[](Setting key) const noexcept { return values[key]; }
    float amount(Setting on, Setting strength) const noexcept { return values[on] * values[strength]; }
    bool active() const noexcept;
};

void StartConfig(HMODULE module) noexcept;
const Config& PollConfig(HWND window) noexcept;
void Disable(const char* reason) noexcept;
bool Disabled() noexcept;
bool Bypassed() noexcept;

}  // namespace graphics
