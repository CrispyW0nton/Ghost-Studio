#include "config.h"

#include <atomic>
#include <charconv>
#include <cmath>
#include <cstring>
#include <cwchar>

namespace graphics {
namespace {

struct Spec { const char* key; float minimum, maximum, initial; };
constexpr Spec specs[] = {
    {"enabled", 0, 1, 1}, {"toggle_key", 112, 123, 122},
    {"fxaa_on", 0, 1, 0}, {"fxaa", 0, 1, .75f},
    {"ao_on", 0, 1, 0}, {"ao", 0, 1, .35f},
    {"bloom_on", 0, 1, 0}, {"bloom", 0, 1, .22f},
    {"tone_on", 0, 1, 0}, {"tone", 0, 1, .75f}, {"exposure", -2, 2, 0},
    {"grade_on", 0, 1, 0}, {"grade", 0, 1, 1}, {"saturation", 0, 2, 1},
    {"contrast", .5f, 1.5f, 1}, {"temperature", -1, 1, 0}, {"tint", -1, 1, 0},
    {"lift", -.25f, .25f, 0}, {"sharpen_on", 0, 1, 0}, {"sharpen", 0, 1, .18f},
    {"fog_on", 0, 1, 0}, {"fog", 0, 1, .22f}, {"vignette_on", 0, 1, 0},
    {"vignette", 0, 1, .24f}, {"grain_on", 0, 1, 0}, {"grain", 0, 1, .18f},
    {"rays_on", 0, 1, 0}, {"rays", 0, 1, .25f}, {"day_on", 0, 1, 0},
    {"day", 0, 1, .45f}, {"hour", 0, 24, 12},
};
static_assert(sizeof(specs) / sizeof(*specs) == SettingCount);

wchar_t iniPath[32768], logPath[32768];
Config settings{};
std::atomic<bool> disabled{false};
bool bypassed = false;
bool wasDown = false;
bool knownFile = false;
bool polled = false;
ULONGLONG lastPoll = 0;
FILETIME stamp{};

HANDLE OpenLog() noexcept {
    if (!*logPath) return INVALID_HANDLE_VALUE;
    const HANDLE log = CreateFileW(logPath, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr,
                                   OPEN_ALWAYS, FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    if (log == INVALID_HANDLE_VALUE) return log;
    BY_HANDLE_FILE_INFORMATION info{};
    if (GetFileInformationByHandle(log, &info) && !(info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT)) return log;
    CloseHandle(log);
    return INVALID_HANDLE_VALUE;
}

Config Defaults() noexcept {
    Config result{};
    for (int i = 0; i < SettingCount; ++i) result.values[i] = specs[i].initial;
    return result;
}

char* Trim(char* text) noexcept {
    while (*text == ' ' || *text == '\t' || *text == '\r') ++text;
    char* end = text + std::strlen(text);
    while (end != text && (end[-1] == ' ' || end[-1] == '\t' || end[-1] == '\r')) --end;
    *end = '\0';
    return text;
}

void Reload() noexcept {
    HANDLE file = CreateFileW(iniPath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (file == INVALID_HANDLE_VALUE) {
        if (GetLastError() == ERROR_FILE_NOT_FOUND && knownFile) {
            settings = Defaults();
            knownFile = false;
        }
        return;
    }
    FILETIME current{};
    LARGE_INTEGER size{};
    if (!GetFileTime(file, nullptr, nullptr, &current) || (knownFile && CompareFileTime(&current, &stamp) == 0) ||
        !GetFileSizeEx(file, &size) || size.QuadPart < 0 || size.QuadPart > 65536) {
        CloseHandle(file);
        return;
    }
    char bytes[65537];
    DWORD count = 0;
    const auto wanted = static_cast<DWORD>(size.QuadPart);
    const BOOL read = ReadFile(file, bytes, wanted, &count, nullptr);
    CloseHandle(file);
    if (!read || count != wanted || std::memchr(bytes, 0, count)) return;
    bytes[count] = '\0';
    char* cursor = bytes + (count >= 3 && std::memcmp(bytes, "\xef\xbb\xbf", 3) == 0 ? 3 : 0);
    bool inSection = false;
    Config next = Defaults();
    while (cursor) {
        char* nextLine = std::strchr(cursor, '\n');
        if (nextLine) *nextLine++ = '\0';
        char* line = Trim(cursor);
        cursor = nextLine;
        if (*line == '[') {
            inSection = _stricmp(line, "[graphics]") == 0;
            continue;
        }
        if (!inSection || !*line || *line == ';' || *line == '#') continue;
        char* equal = std::strchr(line, '=');
        if (!equal) continue;
        *equal = '\0';
        const char* key = Trim(line);
        const char* start = Trim(equal + 1);
        if (*start == '+') ++start;
        const char* end = start + std::strlen(start);
        for (int i = 0; i < SettingCount; ++i) {
            const Spec& spec = specs[i];
            if (_stricmp(key, spec.key) != 0) continue;
            float value = 0;
            const auto parsed = std::from_chars(start, end, value);
            if (parsed.ec == std::errc{} && parsed.ptr == end && std::isfinite(value) &&
                value >= spec.minimum && value <= spec.maximum &&
                ((i != Enabled && i != ToggleKey && !std::strstr(spec.key, "_on")) || value == std::floor(value))) {
                next.values[i] = value;
            }
            break;
        }
    }
    settings = next;
    stamp = current;
    knownFile = true;
}

}  // namespace

bool Config::active() const noexcept {
    return values[Enabled] != 0 &&
           (amount(FxaaOn, Fxaa) || amount(AoOn, Ao) || amount(BloomOn, Bloom) || amount(ToneOn, Tone) ||
            amount(GradeOn, Grade) || amount(SharpenOn, Sharpen) || amount(FogOn, Fog) ||
            amount(VignetteOn, Vignette) || amount(GrainOn, Grain) || amount(RaysOn, Rays) || amount(DayOn, Day));
}

void StartConfig(HMODULE module) noexcept {
    settings = Defaults();
    const DWORD length = GetModuleFileNameW(module, iniPath, ARRAYSIZE(iniPath));
    if (!length || length >= ARRAYSIZE(iniPath)) return;
    wchar_t* name = std::wcsrchr(iniPath, L'\\');
    if (!name || name - iniPath + 24 >= ARRAYSIZE(iniPath)) return;
    name[1] = L'\0';
    wcscpy_s(logPath, iniPath);
    wcscat_s(logPath, L"ghost_graphics.log");
    wcscat_s(iniPath, L"ghost_graphics.ini");
    HANDLE log = OpenLog();
    if (log != INVALID_HANDLE_VALUE) {
        SetEndOfFile(log);
        CloseHandle(log);
    }
}

const Config& PollConfig(HWND window) noexcept {
    const ULONGLONG now = GetTickCount64();
    if (*iniPath && (!polled || now - lastPoll >= 1000)) {
        lastPoll = now;
        polled = true;
        Reload();
    }
    const bool down = window == GetForegroundWindow() &&
                      (GetAsyncKeyState(static_cast<int>(settings[ToggleKey])) & 0x8000) != 0;
    if (down && !wasDown) bypassed = !bypassed;
    wasDown = down;
    return settings;
}

bool Disabled() noexcept { return disabled.load(std::memory_order_relaxed); }
bool Bypassed() noexcept { return bypassed; }

void Disable(const char* reason) noexcept {
    if (disabled.exchange(true, std::memory_order_relaxed)) return;
    HANDLE log = OpenLog();
    if (log == INVALID_HANDLE_VALUE) return;
    DWORD written = 0;
    LARGE_INTEGER zero{};
    SetFilePointerEx(log, zero, nullptr, FILE_END);
    WriteFile(log, reason, static_cast<DWORD>(std::strlen(reason)), &written, nullptr);
    WriteFile(log, "\r\n", 2, &written, nullptr);
    CloseHandle(log);
}

}  // namespace graphics
