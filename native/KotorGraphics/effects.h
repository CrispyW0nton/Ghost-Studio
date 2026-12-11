#pragma once

#include <windows.h>

namespace graphics {

PROC RealProc(const char* name) noexcept;
void AllowHiddenFixture() noexcept;
void ObserveDraw() noexcept;
void BeforeProjection() noexcept;
void BeforeProjectionMatrix(const double* matrix) noexcept;
void BeforeSwap(HDC dc) noexcept;
void OnDeleteContext(HGLRC context) noexcept;

}  // namespace graphics
