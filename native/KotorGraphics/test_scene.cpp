#include <windows.h>
#include <GL/gl.h>

#include <array>
#include <cstdio>
#include <cstring>
#include <vector>

namespace {

constexpr int Width = 640, Height = 360;
using Pixels = std::vector<unsigned char>;

bool Settings(bool enable) {
    FILE* file = nullptr;
    if (fopen_s(&file, "test-settings.tmp", "wb") || !file) return false;
    const char* values = enable ?
        "[graphics]\nfxaa_on=1\nao_on=1\nbloom_on=1\ntone_on=1\nexposure=0.25\ngrade_on=1\n"
        "temperature=0.2\nsharpen_on=1\nfog_on=1\nvignette_on=1\ngrain_on=1\nrays_on=1\nday_on=1\nhour=20\n"
        : "[graphics]\nenabled=1\n";
    const bool wrote = std::fputs(values, file) >= 0;
    const bool closed = std::fclose(file) == 0;
    return wrote && closed && MoveFileExW(L"test-settings.tmp", L"ghost_graphics.ini",
                                           MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH);
}

void Cube() {
    constexpr GLfloat points[][3] = {
        {-1, -1, -1}, {-1, -1, 1}, {-1, 1, -1}, {-1, 1, 1},
        {1, -1, -1}, {1, -1, 1}, {1, 1, -1}, {1, 1, 1},
    };
    constexpr int faces[][4] = {{0, 2, 6, 4}, {1, 5, 7, 3}, {0, 1, 3, 2}, {4, 6, 7, 5}, {2, 3, 7, 6}, {0, 4, 5, 1}};
    constexpr GLfloat normals[][3] = {{0, 0, -1}, {0, 0, 1}, {-1, 0, 0}, {1, 0, 0}, {0, 1, 0}, {0, -1, 0}};
    glBegin(GL_QUADS);
    for (int i = 0; i < 6; ++i) {
        glNormal3fv(normals[i]);
        for (int vertex : faces[i]) glVertex3fv(points[vertex]);
    }
    glEnd();
}

void Scene() {
    glViewport(0, 0, Width, Height);
    glClearColor(0.61f, 0.72f, 0.82f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
    glMatrixMode(GL_PROJECTION);
    glLoadIdentity();
    glFrustum(-0.16, 0.16, -0.09, 0.09, 0.18, 85.0);
    glMatrixMode(GL_MODELVIEW);
    glLoadIdentity();
    glEnable(GL_DEPTH_TEST);
    glEnable(GL_LIGHTING);
    glEnable(GL_LIGHT0);
    glEnable(GL_COLOR_MATERIAL);
    glEnable(GL_NORMALIZE);
    constexpr GLfloat light[] = {-0.4f, 1.0f, 0.8f, 0.0f};
    glLightfv(GL_LIGHT0, GL_POSITION, light);
    glPushMatrix();
    glTranslatef(-0.9f, 0.06f, -4.0f);
    glRotatef(24.0f, 1.0f, 1.0f, 0.0f);
    glColor3f(0.92f, 0.39f, 0.18f);
    Cube();
    glPopMatrix();
    glPushMatrix();
    glTranslatef(1.25f, -0.2f, -5.6f);
    glRotatef(-27.0f, 0.5f, 1.0f, 0.0f);
    glColor3f(0.24f, 0.84f, 0.49f);
    Cube();
    glPopMatrix();
    glPushMatrix();
    glTranslatef(3.0f, 0.75f, -12.0f);
    glRotatef(-35.0f, 1.0f, 0.0f, 0.0f);
    glColor3f(0.64f, 0.51f, 0.93f);
    Cube();
    glPopMatrix();
}

bool Hud(bool identityBoundary) {
    glMatrixMode(GL_PROJECTION);
    if (identityBoundary) {
        glLoadIdentity();
        glOrtho(0, Width, 0, Height, -1, 1);
    } else {
        glPushMatrix();
        glOrtho(0, Width, 0, Height, -1, 1);
        glPopMatrix();
        glLoadIdentity();
        glOrtho(0, Width, 0, Height, -1, 1);
    }
    GLint viewport[4]{};
    glGetIntegerv(GL_VIEWPORT, viewport);
    GLboolean mask[4]{};
    glGetBooleanv(GL_COLOR_WRITEMASK, mask);
    if (viewport[0] != 0 || viewport[1] != 0 || viewport[2] != Width || viewport[3] != Height ||
        !mask[0] || !mask[1] || !mask[2] || !mask[3] || !glIsEnabled(GL_LIGHTING) || !glIsEnabled(GL_DEPTH_TEST)) return false;
    glMatrixMode(GL_MODELVIEW);
    glLoadIdentity();
    glDisable(GL_LIGHTING);
    glDisable(GL_DEPTH_TEST);
    glColor3ub(21, 225, 235);
    glBegin(GL_QUADS);
    glVertex2i(16, 14);
    glVertex2i(200, 14);
    glVertex2i(200, 76);
    glVertex2i(16, 76);
    glEnd();
    return glGetError() == GL_NO_ERROR;
}

Pixels Read() {
    Pixels pixels(static_cast<size_t>(Width) * Height * 3);
    glReadPixels(0, 0, Width, Height, GL_RGB, GL_UNSIGNED_BYTE, pixels.data());
    return pixels;
}

bool Save(const char* path, const Pixels& rgb) {
    FILE* file = nullptr;
    if (fopen_s(&file, path, "wb") || !file) return false;
    BITMAPFILEHEADER header{};
    BITMAPINFOHEADER info{};
    header.bfType = 0x4d42;
    header.bfOffBits = sizeof(header) + sizeof(info);
    header.bfSize = header.bfOffBits + static_cast<DWORD>(rgb.size());
    info.biSize = sizeof(info);
    info.biWidth = Width;
    info.biHeight = Height;
    info.biPlanes = 1;
    info.biBitCount = 24;
    info.biSizeImage = static_cast<DWORD>(rgb.size());
    bool wrote = std::fwrite(&header, sizeof(header), 1, file) == 1 && std::fwrite(&info, sizeof(info), 1, file) == 1;
    std::array<unsigned char, 3 * Width> row{};
    for (int y = 0; y < Height && wrote; ++y) {
        for (int x = 0; x < Width; ++x) {
            const size_t dest = 3 * x;
            const size_t source = 3 * Width * y + dest;
            row[dest] = rgb[source + 2];
            row[dest + 1] = rgb[source + 1];
            row[dest + 2] = rgb[source];
        }
        wrote = std::fwrite(row.data(), row.size(), 1, file) == 1;
    }
    const bool closed = std::fclose(file) == 0;
    return wrote && closed;
}

bool Compare(const Pixels& before, const Pixels& after, const char* path) {
    int sceneChanges = 0, hudChanges = 0;
    for (int y = 0; y < Height; ++y) {
        for (int x = 0; x < Width; ++x) {
            const size_t offset = (y * Width + x) * 3;
            if (std::memcmp(before.data() + offset, after.data() + offset, 3) == 0) continue;
            if (x >= 16 && x < 200 && y >= 14 && y < 76) ++hudChanges;
            else ++sceneChanges;
        }
    }
    const size_t hud = (25 * Width + 26) * 3;
    const bool hudDrawn = before[hud + 1] > 200 && before[hud] < 50;
    std::printf("%s: scene changed %d pixels, HUD changed %d pixels.\n", path, sceneChanges, hudChanges);
    return hudDrawn && hudChanges == 0 && sceneChanges > 100;
}

bool Run(HDC dc) {
    const auto* version = reinterpret_cast<const char*>(glGetString(GL_VERSION));
    std::printf("Hidden GL context: %s\n", version ? version : "unavailable");
    if (!Settings(false)) return false;
    Pixels before, afterOrtho, afterIdentity, bypassed, menuOff, menuOn;
    for (int i = 0; i < 60; ++i) {
        if (i == 15 || i == 45) {
            if (!Settings(i == 15)) return false;
            Sleep(1100);
        }
        if (i == 12 || i == 42) {
            glDisable(GL_DEPTH_TEST);
            glClearColor(0.25f, 0.5f, 0.75f, 1.0f);
            glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
            (i == 12 ? menuOff : menuOn) = Read();
        } else {
            Scene();
            if (!Hud(i % 2 == 0)) return false;
            if (i == 9) before = Read();
            if (i == 29) afterOrtho = Read();
            if (i == 34) afterIdentity = Read();
            if (i == 59) bypassed = Read();
        }
        if (!SwapBuffers(dc)) return false;
    }
    const bool files = Save("before.bmp", before) && Save("after.bmp", afterOrtho) &&
                       Save("after_identity.bmp", afterIdentity) && Save("all_off.bmp", bypassed);
    const bool ortho = Compare(before, afterOrtho, "glOrtho boundary");
    const bool identity = Compare(before, afterIdentity, "identity projection boundary");
    std::printf("All off pixel match: %s. Menu pixel match: %s.\n", before == bypassed ? "yes" : "no",
                menuOff == menuOn ? "yes" : "no");
    return files && ortho && identity && before == bypassed && menuOff == menuOn;
}

}  // namespace

int main() {
    wchar_t path[MAX_PATH]{};
    const DWORD length = GetModuleFileNameW(nullptr, path, ARRAYSIZE(path));
    if (!length || length >= ARRAYSIZE(path)) return 2;
    wchar_t* file = wcsrchr(path, L'\\');
    if (!file) return 2;
    *file = L'\0';
    if (!SetCurrentDirectoryW(path) || GetFileAttributesW(L"before.bmp") != INVALID_FILE_ATTRIBUTES ||
        GetFileAttributesW(L"ghost_graphics.ini") != INVALID_FILE_ATTRIBUTES) {
        std::fprintf(stderr, "Run the fixture in a fresh build directory.\n");
        return 2;
    }
    const HINSTANCE instance = GetModuleHandleW(nullptr);
    WNDCLASSW klass{};
    klass.style = CS_OWNDC;
    klass.lpfnWndProc = DefWindowProcW;
    klass.hInstance = instance;
    klass.lpszClassName = L"Ghost Graphics GL Test";
    if (!RegisterClassW(&klass)) return 2;
    const HWND window = CreateWindowW(klass.lpszClassName, L"Ghost Graphics Test", WS_POPUP, 0, 0, Width, Height,
                                      nullptr, nullptr, instance, nullptr);
    if (!window) return 2;
    const HDC dc = GetDC(window);
    PIXELFORMATDESCRIPTOR descriptor{};
    descriptor.nSize = sizeof(descriptor);
    descriptor.nVersion = 1;
    descriptor.dwFlags = PFD_DRAW_TO_WINDOW | PFD_SUPPORT_OPENGL | PFD_DOUBLEBUFFER;
    descriptor.iPixelType = PFD_TYPE_RGBA;
    descriptor.cColorBits = 24;
    descriptor.cDepthBits = 24;
    const int format = ChoosePixelFormat(dc, &descriptor);
    if (!format || !SetPixelFormat(dc, format, &descriptor)) return 2;
    const HGLRC context = wglCreateContext(dc);
    if (!context || !wglMakeCurrent(dc, context)) return 2;
    const bool passed = Run(dc);
    wglMakeCurrent(nullptr, nullptr);
    wglDeleteContext(context);
    ReleaseDC(window, dc);
    DestroyWindow(window);
    return passed ? 0 : 1;
}
