#include "config.h"
#include "effects.h"

#include <GL/gl.h>
#include <cstring>
#include <cwchar>
#include <exception>

#if !defined(_M_IX86)
#error Build the KOTOR OpenGL proxy with MSVC for x86.
#endif

extern "C" const char GhostGraphicsMarker[] = "GhostStudio.KotorGraphics.x86.v1";
#pragma comment(linker, "/include:_GhostGraphicsMarker")

namespace {

HMODULE self = nullptr, systemGl = nullptr;
INIT_ONCE initialized = INIT_ONCE_STATIC_INIT;
volatile LONG ready = 0;
decltype(&SwapBuffers) gdiSwap = nullptr;
thread_local bool inPrimitive = false;

#define ENTRY(name, ordinal) FARPROC real_##name = nullptr, slot_##name = nullptr;
#include "proxy_exports.inc"
#undef ENTRY

#define REAL(name) reinterpret_cast<decltype(&::name)>(real_##name)

void APIENTRY Begin(GLenum mode) noexcept {
    if (!inPrimitive) graphics::ObserveDraw();
    REAL(glBegin)(mode);
    inPrimitive = true;
}

void APIENTRY End() noexcept {
    REAL(glEnd)();
    inPrimitive = false;
}

void APIENTRY DrawArrays(GLenum mode, GLint first, GLsizei count) noexcept {
    if (count > 0 && !inPrimitive) graphics::ObserveDraw();
    REAL(glDrawArrays)(mode, first, count);
}

void APIENTRY DrawElements(GLenum mode, GLsizei count, GLenum kind, const GLvoid* indices) noexcept {
    if (count > 0 && !inPrimitive) graphics::ObserveDraw();
    REAL(glDrawElements)(mode, count, kind, indices);
}

void APIENTRY CallList(GLuint list) noexcept {
    if (!inPrimitive) graphics::ObserveDraw();
    REAL(glCallList)(list);
}

void APIENTRY CallLists(GLsizei count, GLenum kind, const GLvoid* lists) noexcept {
    if (count > 0 && !inPrimitive) graphics::ObserveDraw();
    REAL(glCallLists)(count, kind, lists);
}

void APIENTRY Ortho(GLdouble l, GLdouble r, GLdouble b, GLdouble t, GLdouble n, GLdouble f) noexcept {
    if (!inPrimitive && l != r && b != t && n != f) graphics::BeforeProjection();
    REAL(glOrtho)(l, r, b, t, n, f);
}

void APIENTRY LoadIdentity() noexcept {
    if (!inPrimitive) graphics::BeforeProjection();
    REAL(glLoadIdentity)();
}

void APIENTRY LoadMatrixd(const GLdouble* matrix) noexcept {
    if (!inPrimitive) graphics::BeforeProjectionMatrix(matrix);
    REAL(glLoadMatrixd)(matrix);
}

void APIENTRY LoadMatrixf(const GLfloat* matrix) noexcept {
    if (matrix && !inPrimitive && matrix[11] == 0.0f && matrix[15] == 1.0f) graphics::BeforeProjection();
    REAL(glLoadMatrixf)(matrix);
}

BOOL WINAPI WglSwap(HDC dc) noexcept {
    if (!inPrimitive) graphics::BeforeSwap(dc);
    return reinterpret_cast<decltype(&SwapBuffers)>(real_wglSwapBuffers)(dc);
}

BOOL WINAPI GdiSwap(HDC dc) noexcept {
    if (!inPrimitive) graphics::BeforeSwap(dc);
    return gdiSwap(dc);
}

BOOL WINAPI DeleteContext(HGLRC context) noexcept {
    const BOOL deleted = REAL(wglDeleteContext)(context);
    if (deleted) graphics::OnDeleteContext(context);
    return deleted;
}

BOOL WINAPI MakeCurrent(HDC dc, HGLRC context) noexcept {
    const BOOL result = REAL(wglMakeCurrent)(dc, context);
    if (result) inPrimitive = false;
    return result;
}

// The retail executables import GDI SwapBuffers directly, bypassing wglSwapBuffers.
void RouteGameSwap() noexcept {
    wchar_t path[MAX_PATH]{};
    const DWORD length = GetModuleFileNameW(nullptr, path, ARRAYSIZE(path));
    if (!length || length >= ARRAYSIZE(path)) return;
    const wchar_t* name = std::wcsrchr(path, L'\\');
    if (!name) return;
    const bool fixture = _wcsicmp(name + 1, L"ghost_graphics_test.exe") == 0;
    if (fixture) graphics::AllowHiddenFixture();
    if (!fixture && _wcsicmp(name + 1, L"swkotor.exe") != 0 && _wcsicmp(name + 1, L"swkotor2.exe") != 0) return;

    const HMODULE gdi = GetModuleHandleW(L"gdi32.dll");
    if (!gdi) return;
    gdiSwap = reinterpret_cast<decltype(gdiSwap)>(GetProcAddress(gdi, "SwapBuffers"));
    if (!gdiSwap) return;

    auto* base = reinterpret_cast<BYTE*>(GetModuleHandleW(nullptr));
    const auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE || dos->e_lfanew < sizeof(IMAGE_DOS_HEADER)) return;
    const auto* pe = reinterpret_cast<const IMAGE_NT_HEADERS32*>(base + dos->e_lfanew);
    if (pe->Signature != IMAGE_NT_SIGNATURE || pe->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR32_MAGIC) return;
    const auto& directory = pe->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!directory.VirtualAddress || directory.Size < sizeof(IMAGE_IMPORT_DESCRIPTOR)) return;
    const auto* imports = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR*>(base + directory.VirtualAddress);
    const auto count = directory.Size / sizeof(*imports);
    for (DWORD i = 0; i < count && imports[i].Name; ++i) {
        const IMAGE_IMPORT_DESCRIPTOR& entry = imports[i];
        if (_stricmp(reinterpret_cast<const char*>(base + entry.Name), "gdi32.dll") != 0 ||
            !entry.OriginalFirstThunk || !entry.FirstThunk) continue;
        const auto* names = reinterpret_cast<const IMAGE_THUNK_DATA32*>(base + entry.OriginalFirstThunk);
        auto* thunks = reinterpret_cast<IMAGE_THUNK_DATA32*>(base + entry.FirstThunk);
        for (; names->u1.AddressOfData; ++names, ++thunks) {
            if (IMAGE_SNAP_BY_ORDINAL32(names->u1.Ordinal)) continue;
            const auto* import = reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(base + names->u1.AddressOfData);
            if (std::strcmp(reinterpret_cast<const char*>(import->Name), "SwapBuffers") != 0) continue;
            auto* slot = reinterpret_cast<PVOID volatile*>(&thunks->u1.Function);
            const auto original = reinterpret_cast<PVOID>(gdiSwap);
            if (*slot != original) return;
            DWORD protection = 0;
            if (VirtualProtect(thunks, sizeof(*thunks), PAGE_READWRITE, &protection)) {
                InterlockedCompareExchangePointer(slot, reinterpret_cast<PVOID>(GdiSwap), original);
                DWORD ignored = 0;
                VirtualProtect(thunks, sizeof(*thunks), protection, &ignored);
            }
            return;
        }
    }
}

BOOL CALLBACK Resolve(PINIT_ONCE, PVOID, PVOID*) noexcept {
    wchar_t path[MAX_PATH]{};
    UINT length = GetSystemWow64DirectoryW(path, ARRAYSIZE(path));
    if (!length) length = GetSystemDirectoryW(path, ARRAYSIZE(path));
    if (!length || length >= ARRAYSIZE(path) - 14) return FALSE;
    wcscat_s(path, L"\\opengl32.dll");
    systemGl = LoadLibraryExW(path, nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!systemGl || systemGl == self) return FALSE;

#define ENTRY(name, ordinal) real_##name = slot_##name = GetProcAddress(systemGl, #name); if (!real_##name) return FALSE;
#include "proxy_exports.inc"
#undef ENTRY

    graphics::StartConfig(self);
#define HOOK(name, replacement) slot_##name = reinterpret_cast<FARPROC>(replacement)
    HOOK(glBegin, Begin);
    HOOK(glEnd, End);
    HOOK(glDrawArrays, DrawArrays);
    HOOK(glDrawElements, DrawElements);
    HOOK(glCallList, CallList);
    HOOK(glCallLists, CallLists);
    HOOK(glLoadIdentity, LoadIdentity);
    HOOK(glLoadMatrixd, LoadMatrixd);
    HOOK(glLoadMatrixf, LoadMatrixf);
    HOOK(glOrtho, Ortho);
    HOOK(wglSwapBuffers, WglSwap);
    HOOK(wglDeleteContext, DeleteContext);
    HOOK(wglMakeCurrent, MakeCurrent);
#undef HOOK
    RouteGameSwap();
    InterlockedExchange(&ready, 1);
    return TRUE;
}

void __cdecl Initialize() noexcept {
    if (!InitOnceExecuteOnce(&initialized, Resolve, nullptr, nullptr)) std::terminate();
}

}  // namespace

namespace graphics {

PROC RealProc(const char* name) noexcept { return GetProcAddress(systemGl, name); }

}  // namespace graphics

// Preserve the caller's arguments on the first call, then tail-forward with the original ABI.
#define ENTRY(name, ordinal) \
    extern "C" __declspec(naked) void __cdecl proxy_##name() { \
        __asm cmp dword ptr [ready], 0 \
        __asm jne resolved \
        __asm pushfd \
        __asm pushad \
        __asm call Initialize \
        __asm popad \
        __asm popfd \
        __asm resolved: \
        __asm jmp dword ptr [slot_##name] \
    }
#include "proxy_exports.inc"
#undef ENTRY

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) self = instance;
    return TRUE;
}
