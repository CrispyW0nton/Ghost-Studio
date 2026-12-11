#include "effects.h"
#include "config.h"

#include <GL/gl.h>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <initializer_list>

namespace graphics {
namespace {

constexpr GLenum Texture0 = 0x84C0, ActiveTexture = 0x84E0, ClampToEdge = 0x812F;
constexpr GLenum CurrentProgram = 0x8B8D, VertexShader = 0x8B31, FragmentShader = 0x8B30;
constexpr GLenum CompileStatus = 0x8B81, LinkStatus = 0x8B82, ShadingLanguageVersion = 0x8B8C;
constexpr GLenum PixelUnpackBuffer = 0x88EC, PixelUnpackBinding = 0x88EF;
constexpr GLenum Depth24 = 0x81A6, CompareMode = 0x884C, FramebufferSrgb = 0x8DB9;
constexpr GLenum Framebuffer = 0x8D40, ReadFramebuffer = 0x8CA8, DrawFramebuffer = 0x8CA9;
constexpr GLenum FramebufferBinding = 0x8CA6, ReadFramebufferBinding = 0x8CAA;
constexpr GLenum ColorAttachment = 0x8CE0, FramebufferComplete = 0x8CD5, RasterizerDiscard = 0x8C89;
constexpr GLenum SampleAlphaToCoverage = 0x809E, SampleAlphaToOne = 0x809F, SampleCoverage = 0x80A0;
constexpr GLenum SamplerBinding = 0x8919;

#define LEGACY_GL(X) \
    X(wglGetCurrentContext) X(wglGetCurrentDC) X(wglGetProcAddress) \
    X(glGetIntegerv) X(glGetDoublev) X(glGetError) X(glGetString) \
    X(glPushAttrib) X(glPopAttrib) X(glDisable) X(glColorMask) X(glDepthMask) X(glPolygonMode) \
    X(glReadBuffer) X(glDrawBuffer) X(glViewport) X(glPixelTransferf) X(glPixelTransferi) \
    X(glGenTextures) X(glBindTexture) X(glTexParameteri) X(glTexImage2D) X(glCopyTexSubImage2D) \
    X(glBegin) X(glEnd) X(glVertex2f)

struct Legacy {
#define MEMBER(name) decltype(&::name) name = reinterpret_cast<decltype(&::name)>(RealProc(#name));
    LEGACY_GL(MEMBER)
#undef MEMBER
};

const Legacy& Gl() noexcept {
    static const Legacy api;
    return api;
}

template <typename T> T Extension(const char* name) noexcept {
    PROC proc = Gl().wglGetProcAddress(name);
    const auto value = reinterpret_cast<INT_PTR>(proc);
    return value == -1 || value <= 3 ? nullptr : reinterpret_cast<T>(proc);
}

struct Gpu {
    void (APIENTRY* activeTexture)(GLenum){};
    void (APIENTRY* bindBuffer)(GLenum, GLuint){};
    void (APIENTRY* bindSampler)(GLuint, GLuint){};
    GLuint (APIENTRY* createShader)(GLenum){};
    void (APIENTRY* shaderSource)(GLuint, GLsizei, const char* const*, const GLint*){};
    void (APIENTRY* compileShader)(GLuint){};
    void (APIENTRY* getShaderiv)(GLuint, GLenum, GLint*){};
    void (APIENTRY* getShaderInfoLog)(GLuint, GLsizei, GLsizei*, char*){};
    void (APIENTRY* deleteShader)(GLuint){};
    GLuint (APIENTRY* createProgram)(){};
    void (APIENTRY* attachShader)(GLuint, GLuint){};
    void (APIENTRY* linkProgram)(GLuint){};
    void (APIENTRY* getProgramiv)(GLuint, GLenum, GLint*){};
    void (APIENTRY* getProgramInfoLog)(GLuint, GLsizei, GLsizei*, char*){};
    void (APIENTRY* deleteProgram)(GLuint){};
    void (APIENTRY* useProgram)(GLuint){};
    GLint (APIENTRY* uniformLocation)(GLuint, const char*){};
    void (APIENTRY* uniform1i)(GLint, GLint){};
    void (APIENTRY* uniform4f)(GLint, GLfloat, GLfloat, GLfloat, GLfloat){};
    void (APIENTRY* genFramebuffers)(GLsizei, GLuint*){};
    void (APIENTRY* bindFramebuffer)(GLenum, GLuint){};
    void (APIENTRY* framebufferTexture)(GLenum, GLenum, GLenum, GLuint, GLint){};
    GLenum (APIENTRY* checkFramebuffer)(GLenum){};

    bool attempted = false, separateFbo = false, srgb = false, pbo = false, discard = false;
    GLuint program = 0, framebuffer = 0;
    enum Texture { Color, Depth, Sky, Result, TextureCount };
    GLuint textures[TextureCount]{};
    GLint width = 0, height = 0;
    enum Uniform { Image, DepthMap, SkyPoint, Mode, Screen, DepthRange, A, B, C, GradeValues, Finish, UniformCount };
    GLint uniforms[UniformCount]{};
};

struct Frame {
    bool perspective = false, applied = false;
    GLint viewport[4]{};
    GLfloat nearPlane = 0, farPlane = 0, depthMin = 0, depthMax = 1;
    unsigned ordinal = 0;
};

std::atomic<HGLRC> mainContext{nullptr};
Gpu gpu;
Frame frame;
bool allowHidden = false;

bool HasExtension(const char* list, const char* extension) noexcept {
    const size_t size = std::strlen(extension);
    while (list && *list) {
        const char* end = std::strchr(list, ' ');
        if ((end && static_cast<size_t>(end - list) == size && std::strncmp(list, extension, size) == 0) ||
            (!end && std::strcmp(list, extension) == 0)) return true;
        list = end ? end + 1 : nullptr;
    }
    return false;
}

const char* vertexSource = R"GLSL(
varying vec2 uv;
void main() {
    gl_Position = gl_Vertex;
    uv = gl_Vertex.xy * 0.5 + 0.5;
}
)GLSL";

const char* fragmentSource = R"GLSL(
uniform sampler2D image, depthMap, skyPoint;
uniform int mode;
uniform vec4 screen, depthRange, effectA, effectB, effectC, gradeValues, finishValues;
varying vec2 uv;
float luma(vec3 c) { return dot(c, vec3(0.299, 0.587, 0.114)); }
vec3 colorAt(vec2 q) { return texture2D(image, q).rgb; }
float rawDepth(vec2 q) {
    return clamp((texture2D(depthMap, q).r - depthRange.z) / (depthRange.w - depthRange.z), 0.0, 1.0);
}
float eyeDepth(vec2 q) {
    float n = depthRange.x, f = depthRange.y;
    return n * f / max(mix(f, n, rawDepth(q)), 0.001);
}
vec3 brightestSky() {
    vec3 best = vec3(0.5, 0.8, 0.0);
    for (int y = 0; y < 4; ++y) {
        for (int x = 0; x < 8; ++x) {
            vec2 q = vec2((float(x) + 0.5) / 8.0, 0.53 + float(y) * 0.115);
            float v = luma(colorAt(q)) * step(0.998, rawDepth(q));
            if (v > best.z) best = vec3(q, v);
        }
    }
    return best;
}
vec3 fxaa(vec3 center, vec2 p) {
    vec3 nw = colorAt(uv + vec2(-1.0,  1.0) * p), ne = colorAt(uv + p);
    vec3 sw = colorAt(uv - p), se = colorAt(uv + vec2(1.0, -1.0) * p);
    float a = luma(nw), b = luma(ne), c = luma(sw), d = luma(se);
    float m = luma(center), low = min(m, min(min(a, b), min(c, d))), high = max(m, max(max(a, b), max(c, d)));
    if (high - low < max(0.0312, high * 0.125)) return center;
    vec2 dir = vec2(c + d - a - b, a + c - b - d);
    float reduce = max((a + b + c + d) * 0.03125, 0.0078125);
    dir = clamp(dir / (min(abs(dir.x), abs(dir.y)) + reduce), -8.0, 8.0) * p;
    vec3 inner = 0.5 * (colorAt(uv - dir / 6.0) + colorAt(uv + dir / 6.0));
    vec3 outer = inner * 0.5 + 0.25 * (colorAt(uv - dir * 0.5) + colorAt(uv + dir * 0.5));
    float v = luma(outer);
    return v < low || v > high ? inner : outer;
}
vec3 bright(vec2 q) { return max(colorAt(q) - vec3(0.55), vec3(0.0)); }
float occluder(vec2 delta, float z) {
    float dz = z - eyeDepth(uv + delta);
    return smoothstep(z * 0.008, z * 0.04, dz) * (1.0 - smoothstep(z * 0.1, z * 0.28, dz));
}
void main() {
    if (mode == 1) { gl_FragColor = vec4(brightestSky(), 1.0); return; }
    vec4 source = texture2D(image, uv);
    if (mode == 2) { gl_FragColor = source; return; }
    vec2 pixel = screen.xy, dx = vec2(pixel.x, 0.0), dy = vec2(0.0, pixel.y);
    vec3 c = source.rgb;
    if (effectA.x > 0.0) c = mix(c, fxaa(c, pixel), effectA.x);
    if (effectB.x > 0.0) {
        vec3 avg = 0.25 * (colorAt(uv + dx) + colorAt(uv - dx) + colorAt(uv + dy) + colorAt(uv - dy));
        c += (source.rgb - avg) * effectB.x;
    }
    if (effectA.y > 0.0 && rawDepth(uv) < 0.998) {
        float z = eyeDepth(uv);
        float occ = occluder(4.0 * dx, z) + occluder(-4.0 * dx, z)
                  + occluder(4.0 * dy, z) + occluder(-4.0 * dy, z)
                  + occluder(7.0 * pixel, z) + occluder(-7.0 * pixel, z)
                  + occluder(7.0 * (dx - dy), z) + occluder(-7.0 * (dx - dy), z);
        c *= 1.0 - effectA.y * occ * 0.115;
    }
    if (effectA.z > 0.0) {
        vec3 glow = 4.0 * bright(uv)
                  + 2.0 * (bright(uv + 6.0 * dx) + bright(uv - 6.0 * dx) + bright(uv + 6.0 * dy) + bright(uv - 6.0 * dy))
                  + bright(uv + 11.0 * pixel) + bright(uv - 11.0 * pixel)
                  + bright(uv + 11.0 * (dx - dy)) + bright(uv - 11.0 * (dx - dy));
        c += glow * (effectA.z / 12.0);
    }
    if (effectB.y > 0.0 && rawDepth(uv) < 0.998) {
        float fog = smoothstep(depthRange.x, sqrt(depthRange.x * depthRange.y) * 2.5, eyeDepth(uv));
        vec3 tint = vec3(0.49, 0.55, 0.61) + gradeValues.z * vec3(0.15, 0.03, -0.15);
        c = mix(c, tint, fog * effectB.y);
    }
    if (effectC.x > 0.0) {
        vec3 light = screen.w > 0.5 ? texture2D(skyPoint, vec2(0.5)).rgb : brightestSky();
        if (light.z > 0.55) {
            vec2 stepToLight = (light.xy - uv) / 10.0;
            float rays = 0.0;
            for (int i = 1; i <= 10; ++i) {
                vec2 q = uv + stepToLight * float(i);
                rays += max(luma(colorAt(q)) - 0.65, 0.0) * step(0.998, rawDepth(q));
            }
            c += colorAt(light.xy) * rays * effectC.x * (1.0 - smoothstep(0.0, 0.95, distance(uv, light.xy))) * 0.15;
        }
    }
    if (effectA.w > 0.0) {
        vec3 v = max(c * exp2(effectC.w), vec3(0.0));
        vec3 filmic = v * (2.51 * v + 0.03) / (v * (2.43 * v + 0.59) + 0.14);
        c = mix(c, filmic, effectA.w);
    }
    if (effectC.z > 0.0) {
        vec3 grade = (mix(vec3(luma(c)), c, gradeValues.x) - 0.5) * gradeValues.y + 0.5;
        grade += (1.0 - clamp(grade, 0.0, 1.0)) * finishValues.x;
        grade *= vec3(1.0) + gradeValues.z * vec3(0.23, 0.04, -0.2) + gradeValues.w * vec3(0.10, -0.15, 0.10);
        c = mix(c, grade, effectC.z);
    }
    if (effectC.y > 0.0) {
        float daylight = 0.5 - 0.5 * cos(finishValues.y * 0.26179939);
        float dusk = 1.0 - smoothstep(0.0, 0.35, abs(daylight - 0.5));
        vec3 light = mix(vec3(0.63, 0.74, 1.05), vec3(1.02, 1.00, 0.92), daylight)
                   + dusk * vec3(0.22, 0.02, -0.17);
        c *= mix(vec3(1.0), light, effectC.y);
    }
    if (effectB.z > 0.0) c *= 1.0 - effectB.z * smoothstep(0.27, 0.72, length(uv - 0.5));
    if (effectB.w > 0.0) {
        float noise = fract(sin(dot(gl_FragCoord.xy + screen.z, vec2(12.9898, 78.233))) * 43758.5453);
        c += (noise - 0.5) * effectB.w * 0.14;
    }
    gl_FragColor = vec4(clamp(c, 0.0, 1.0), source.a);
}
)GLSL";

void ShaderFailure(bool program, GLuint object) noexcept {
    char message[512] = "OpenGL shader failure";
    constexpr char prefix[] = "OpenGL shader failure: ";
    std::memcpy(message, prefix, sizeof(prefix));
    auto log = program ? gpu.getProgramInfoLog : gpu.getShaderInfoLog;
    log(object, sizeof(message) - sizeof(prefix), nullptr, message + sizeof(prefix) - 1);
    for (char& c : message) if (c == '\r' || c == '\n') c = ' ';
    Disable(message);
}

GLuint Compile(GLenum type, const char* version, const char* source) noexcept {
    const GLuint shader = gpu.createShader(type);
    if (!shader) return 0;
    const char* parts[] = {version, source};
    gpu.shaderSource(shader, 2, parts, nullptr);
    gpu.compileShader(shader);
    GLint ok = 0;
    gpu.getShaderiv(shader, CompileStatus, &ok);
    if (ok) return shader;
    ShaderFailure(false, shader);
    gpu.deleteShader(shader);
    return 0;
}

bool InitializeGpu() noexcept {
    const auto& gl = Gl();
    gpu.attempted = true;
    const auto version = reinterpret_cast<const char*>(gl.glGetString(GL_VERSION));
    const auto extensions = reinterpret_cast<const char*>(gl.glGetString(GL_EXTENSIONS));
    int major = 0, minor = 0;
    if (!version || sscanf_s(version, "%d.%d", &major, &minor) != 2 || major < 2 || !extensions) {
        Disable("OpenGL 2.0 compatibility or newer is required.");
        return false;
    }
    const auto glsl = reinterpret_cast<const char*>(gl.glGetString(ShadingLanguageVersion));
    int shaderMajor = 0, shaderMinor = 0;
    if (!glsl || sscanf_s(glsl, "%d.%d", &shaderMajor, &shaderMinor) != 2 ||
        shaderMajor < 1 || (shaderMajor == 1 && shaderMinor < 10)) {
        Disable("GLSL 1.10 or newer is required.");
        return false;
    }
    const char* shaderVersion = shaderMajor > 1 || shaderMinor >= 20 ? "#version 120\n" : "#version 110\n";
    gpu.separateFbo = major >= 3 || HasExtension(extensions, "GL_ARB_framebuffer_object");
    const bool extFbo = HasExtension(extensions, "GL_EXT_framebuffer_object");
    gpu.srgb = major >= 3 || HasExtension(extensions, "GL_EXT_framebuffer_sRGB") ||
               HasExtension(extensions, "GL_ARB_framebuffer_sRGB");
    gpu.pbo = major > 2 || minor >= 1 || HasExtension(extensions, "GL_ARB_pixel_buffer_object") ||
              HasExtension(extensions, "GL_EXT_pixel_buffer_object");
    gpu.discard = major >= 3 || HasExtension(extensions, "GL_EXT_transform_feedback") ||
                  HasExtension(extensions, "GL_NV_transform_feedback");

#define LOAD(member, name) gpu.member = Extension<decltype(gpu.member)>(name); if (!gpu.member) { Disable("Missing OpenGL entry point: " name); return false; }
    LOAD(activeTexture, "glActiveTexture")
    if (gpu.pbo) { LOAD(bindBuffer, "glBindBuffer") }
    if (major > 3 || (major == 3 && minor >= 3) || HasExtension(extensions, "GL_ARB_sampler_objects")) {
        LOAD(bindSampler, "glBindSampler")
    }
    LOAD(createShader, "glCreateShader")
    LOAD(shaderSource, "glShaderSource")
    LOAD(compileShader, "glCompileShader")
    LOAD(getShaderiv, "glGetShaderiv")
    LOAD(getShaderInfoLog, "glGetShaderInfoLog")
    LOAD(deleteShader, "glDeleteShader")
    LOAD(createProgram, "glCreateProgram")
    LOAD(attachShader, "glAttachShader")
    LOAD(linkProgram, "glLinkProgram")
    LOAD(getProgramiv, "glGetProgramiv")
    LOAD(getProgramInfoLog, "glGetProgramInfoLog")
    LOAD(deleteProgram, "glDeleteProgram")
    LOAD(useProgram, "glUseProgram")
    LOAD(uniformLocation, "glGetUniformLocation")
    LOAD(uniform1i, "glUniform1i")
    LOAD(uniform4f, "glUniform4f")
    if (gpu.separateFbo) {
        LOAD(genFramebuffers, "glGenFramebuffers")
        LOAD(bindFramebuffer, "glBindFramebuffer")
        LOAD(framebufferTexture, "glFramebufferTexture2D")
        LOAD(checkFramebuffer, "glCheckFramebufferStatus")
    } else if (extFbo) {
        LOAD(genFramebuffers, "glGenFramebuffersEXT")
        LOAD(bindFramebuffer, "glBindFramebufferEXT")
        LOAD(framebufferTexture, "glFramebufferTexture2DEXT")
        LOAD(checkFramebuffer, "glCheckFramebufferStatusEXT")
    }
#undef LOAD

    const GLuint vertex = Compile(VertexShader, shaderVersion, vertexSource);
    const GLuint fragment = vertex ? Compile(FragmentShader, shaderVersion, fragmentSource) : 0;
    if (vertex && fragment) {
        gpu.program = gpu.createProgram();
        if (gpu.program) {
            gpu.attachShader(gpu.program, vertex);
            gpu.attachShader(gpu.program, fragment);
            gpu.linkProgram(gpu.program);
            GLint ok = 0;
            gpu.getProgramiv(gpu.program, LinkStatus, &ok);
            if (!ok) {
                ShaderFailure(true, gpu.program);
                gpu.deleteProgram(gpu.program);
                gpu.program = 0;
            }
        }
    }
    if (vertex) gpu.deleteShader(vertex);
    if (fragment) gpu.deleteShader(fragment);
    if (!gpu.program) {
        Disable("Could not create the OpenGL effects program.");
        return false;
    }
    const char* names[] = {"image", "depthMap", "skyPoint", "mode", "screen", "depthRange", "effectA", "effectB",
                           "effectC", "gradeValues", "finishValues"};
    static_assert(ARRAYSIZE(names) == Gpu::UniformCount);
    for (int i = 0; i < Gpu::UniformCount; ++i) gpu.uniforms[i] = gpu.uniformLocation(gpu.program, names[i]);
    gl.glGenTextures(Gpu::TextureCount, gpu.textures);
    if (gpu.genFramebuffers) gpu.genFramebuffers(1, &gpu.framebuffer);
    return true;
}

bool Okay(const char* operation) noexcept {
    const GLenum error = Gl().glGetError();
    if (error == GL_NO_ERROR) return true;
    char line[160];
    std::snprintf(line, sizeof(line), "%s (OpenGL error 0x%04X). Effects disabled.", operation, error);
    Disable(line);
    return false;
}

class State {
    GLint active_ = Texture0, program_ = 0, unpack_ = 0, drawFbo_ = 0, readFbo_ = 0;
    GLint textures_[3]{}, samplers_[3]{};
    bool pushed_ = false;

public:
    GLint drawBuffer = 0;

    bool Save() noexcept {
        const auto& gl = Gl();
        if (gpu.bindFramebuffer) {
            gl.glGetIntegerv(FramebufferBinding, &drawFbo_);
            if (gpu.separateFbo) gl.glGetIntegerv(ReadFramebufferBinding, &readFbo_);
            if (drawFbo_ != 0 || readFbo_ != 0) return false;
        }
        gl.glGetIntegerv(GL_DRAW_BUFFER, &drawBuffer);
        if (drawBuffer != GL_BACK && drawBuffer != GL_BACK_LEFT && drawBuffer != GL_FRONT && drawBuffer != GL_FRONT_LEFT) return false;
        gl.glGetIntegerv(ActiveTexture, &active_);
        gl.glGetIntegerv(CurrentProgram, &program_);
        if (gpu.pbo) gl.glGetIntegerv(PixelUnpackBinding, &unpack_);
        if (!Okay("Could not inspect the OpenGL pass state")) return false;
        gl.glPushAttrib(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT | GL_ENABLE_BIT | GL_POLYGON_BIT |
                        GL_SCISSOR_BIT | GL_PIXEL_MODE_BIT | GL_CURRENT_BIT | GL_VIEWPORT_BIT);
        pushed_ = Okay("Could not save OpenGL state");
        if (!pushed_) return false;
        for (int i = 0; i < 3; ++i) {
            gpu.activeTexture(Texture0 + i);
            gl.glGetIntegerv(GL_TEXTURE_BINDING_2D, &textures_[i]);
            if (gpu.bindSampler) {
                gl.glGetIntegerv(SamplerBinding, &samplers_[i]);
                gpu.bindSampler(i, 0);
            }
        }
        gpu.activeTexture(Texture0);
        if (gpu.pbo) gpu.bindBuffer(PixelUnpackBuffer, 0);
        for (GLenum feature : {GL_ALPHA_TEST, GL_BLEND, GL_COLOR_LOGIC_OP, GL_CULL_FACE, GL_DEPTH_TEST, GL_DITHER,
                               GL_FOG, GL_POLYGON_STIPPLE, GL_SCISSOR_TEST, GL_STENCIL_TEST}) gl.glDisable(feature);
        for (int i = 0; i < 6; ++i) gl.glDisable(GL_CLIP_PLANE0 + i);
        for (GLenum feature : {SampleAlphaToCoverage, SampleAlphaToOne, SampleCoverage}) gl.glDisable(feature);
        if (gpu.srgb) gl.glDisable(FramebufferSrgb);
        if (gpu.discard) gl.glDisable(RasterizerDiscard);
        gl.glPolygonMode(GL_FRONT_AND_BACK, GL_FILL);
        gl.glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
        gl.glDepthMask(GL_FALSE);
        for (GLenum scale : {GL_RED_SCALE, GL_GREEN_SCALE, GL_BLUE_SCALE, GL_ALPHA_SCALE, GL_DEPTH_SCALE})
            gl.glPixelTransferf(scale, 1.0f);
        for (GLenum bias : {GL_RED_BIAS, GL_GREEN_BIAS, GL_BLUE_BIAS, GL_ALPHA_BIAS, GL_DEPTH_BIAS})
            gl.glPixelTransferf(bias, 0.0f);
        gl.glPixelTransferi(GL_MAP_COLOR, GL_FALSE);
        return Okay("Could not prepare OpenGL state");
    }

    ~State() {
        if (!pushed_) return;
        const auto& gl = Gl();
        if (gpu.bindFramebuffer) {
            if (gpu.separateFbo) {
                gpu.bindFramebuffer(ReadFramebuffer, readFbo_);
                gpu.bindFramebuffer(DrawFramebuffer, drawFbo_);
            } else gpu.bindFramebuffer(Framebuffer, drawFbo_);
        }
        gl.glPopAttrib();
        for (int i = 0; i < 3; ++i) {
            gpu.activeTexture(Texture0 + i);
            gl.glBindTexture(GL_TEXTURE_2D, textures_[i]);
            if (gpu.bindSampler) gpu.bindSampler(i, samplers_[i]);
        }
        gpu.activeTexture(active_);
        if (gpu.pbo) gpu.bindBuffer(PixelUnpackBuffer, unpack_);
        gpu.useProgram(static_cast<GLuint>(program_));
        Okay("Could not restore OpenGL state");
    }
};

void Texture(GLuint name, GLint width, GLint height, bool depth) noexcept {
    const auto& gl = Gl();
    gl.glBindTexture(GL_TEXTURE_2D, name);
    gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, depth ? GL_NEAREST : GL_LINEAR);
    gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, depth ? GL_NEAREST : GL_LINEAR);
    gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, ClampToEdge);
    gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, ClampToEdge);
    if (depth) gl.glTexParameteri(GL_TEXTURE_2D, CompareMode, GL_NONE);
    gl.glTexImage2D(GL_TEXTURE_2D, 0, depth ? Depth24 : GL_RGBA8, width, height, 0,
                    depth ? GL_DEPTH_COMPONENT : GL_RGBA, depth ? GL_UNSIGNED_INT : GL_UNSIGNED_BYTE, nullptr);
}

bool Target(Gpu::Texture texture, GLint width, GLint height) noexcept {
    gpu.framebufferTexture(Framebuffer, ColorAttachment, GL_TEXTURE_2D, gpu.textures[texture], 0);
    Gl().glDrawBuffer(ColorAttachment);
    Gl().glReadBuffer(ColorAttachment);
    Gl().glViewport(0, 0, width, height);
    if (gpu.checkFramebuffer(Framebuffer) == FramebufferComplete && Okay("Could not select effect target")) return true;
    Disable("OpenGL effects framebuffer is incomplete.");
    return false;
}

void Triangle() noexcept {
    const auto& gl = Gl();
    gl.glBegin(GL_TRIANGLES);
    gl.glVertex2f(-1.0f, -1.0f);
    gl.glVertex2f(3.0f, -1.0f);
    gl.glVertex2f(-1.0f, 3.0f);
    gl.glEnd();
}

void RenderEffects(HWND window) {
    if (Disabled() || !frame.perspective || frame.applied) return;
    const Config& config = PollConfig(window);
    if (Bypassed() || !config.active()) {
        frame.applied = true;
        return;
    }
    const auto& gl = Gl();
    GLint list = 0;
    gl.glGetIntegerv(GL_LIST_INDEX, &list);
    if (list || !Okay("OpenGL entered the effects pass with an error")) return;
    if (!gpu.attempted && !InitializeGpu()) return;

    State saved;
    if (!saved.Save()) return;
    const GLint* v = frame.viewport;
    const GLint w = v[2], h = v[3];
    RECT client{};
    if (!GetClientRect(window, &client) || v[0] < 0 || v[1] < 0 || v[0] + w > client.right || v[1] + h > client.bottom) return;
    frame.applied = true;
    const bool depth = config.amount(AoOn, Ao) || config.amount(FogOn, Fog) || config.amount(RaysOn, Rays);
    const bool rays = config.amount(RaysOn, Rays) != 0;
    const bool stage = gpu.framebuffer != 0;
    if (w != gpu.width || h != gpu.height) {
        Texture(gpu.textures[Gpu::Color], w, h, false);
        Texture(gpu.textures[Gpu::Depth], w, h, true);
        if (stage) {
            Texture(gpu.textures[Gpu::Sky], 1, 1, false);
            Texture(gpu.textures[Gpu::Result], w, h, false);
        }
        gpu.width = w;
        gpu.height = h;
    }
    gl.glReadBuffer(saved.drawBuffer);
    gl.glBindTexture(GL_TEXTURE_2D, gpu.textures[Gpu::Color]);
    gl.glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, v[0], v[1], w, h);
    gpu.activeTexture(Texture0 + 1);
    gl.glBindTexture(GL_TEXTURE_2D, gpu.textures[Gpu::Depth]);
    if (depth) gl.glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, v[0], v[1], w, h);
    gpu.activeTexture(Texture0 + 2);
    gl.glBindTexture(GL_TEXTURE_2D, 0);
    if (!Okay("Could not copy the OpenGL scene")) return;

    const GLint* u = gpu.uniforms;
    gpu.useProgram(gpu.program);
    gpu.uniform1i(u[Gpu::Image], 0);
    gpu.uniform1i(u[Gpu::DepthMap], 1);
    gpu.uniform1i(u[Gpu::SkyPoint], 2);
    gpu.uniform4f(u[Gpu::Screen], 1.0f / w, 1.0f / h, static_cast<float>(frame.ordinal % 4096), stage ? 1.0f : 0.0f);
    gpu.uniform4f(u[Gpu::DepthRange], frame.nearPlane, frame.farPlane, frame.depthMin, frame.depthMax);
    gpu.uniform4f(u[Gpu::A], config.amount(FxaaOn, Fxaa), config.amount(AoOn, Ao), config.amount(BloomOn, Bloom),
                  config.amount(ToneOn, Tone));
    gpu.uniform4f(u[Gpu::B], config.amount(SharpenOn, Sharpen), config.amount(FogOn, Fog),
                  config.amount(VignetteOn, Vignette), config.amount(GrainOn, Grain));
    gpu.uniform4f(u[Gpu::C], config.amount(RaysOn, Rays), config.amount(DayOn, Day), config.amount(GradeOn, Grade), config[Exposure]);
    gpu.uniform4f(u[Gpu::GradeValues], config[Saturation], config[Contrast], config[Temperature], config[Tint]);
    gpu.uniform4f(u[Gpu::Finish], config[Lift], config[Hour], 0.0f, 0.0f);
    if (!Okay("Could not set effects shader uniforms")) return;

    if (stage) {
        gpu.bindFramebuffer(Framebuffer, gpu.framebuffer);
        if (rays) {
            if (!Target(Gpu::Sky, 1, 1)) return;
            gpu.uniform1i(u[Gpu::Mode], 1);
            Triangle();
        }
        if (!Target(Gpu::Result, w, h)) return;
        if (rays) gl.glBindTexture(GL_TEXTURE_2D, gpu.textures[Gpu::Sky]);
        gpu.uniform1i(u[Gpu::Mode], 0);
        Triangle();
        if (!Okay("Could not render the staged effects")) return;
        gpu.bindFramebuffer(Framebuffer, 0);
        gpu.activeTexture(Texture0);
        gl.glBindTexture(GL_TEXTURE_2D, gpu.textures[Gpu::Result]);
    }
    gl.glDrawBuffer(saved.drawBuffer);
    gl.glViewport(v[0], v[1], w, h);
    gpu.uniform1i(u[Gpu::Mode], stage ? 2 : 0);
    if (!Okay("Could not prepare effects writeback")) return;
    Triangle();
    Okay("Could not write effects to the game back buffer");
}

void Apply(HWND window) noexcept {
    try {
        RenderEffects(window);
    } catch (...) {
        Disable("An exception interrupted the OpenGL effects pass. Effects disabled.");
    }
}

bool Projection(double* m, double& nearPlane, double& farPlane) noexcept {
    if (std::abs(m[11] + 1.0) > 1e-5 || std::abs(m[15]) > 1e-5) return false;
    nearPlane = m[14] / (m[10] - 1.0);
    farPlane = std::abs(m[10] + 1.0) <= 1e-7 ? nearPlane * 100000.0 : m[14] / (m[10] + 1.0);
    return std::isfinite(nearPlane) && std::isfinite(farPlane) && nearPlane > 0 && farPlane > nearPlane && farPlane < 1e15;
}

bool Main(HGLRC context) noexcept {
    return context && mainContext.load(std::memory_order_acquire) == context;
}

}  // namespace

void AllowHiddenFixture() noexcept { allowHidden = true; }

void ObserveDraw() noexcept {
    if (Disabled()) return;
    const auto& gl = Gl();
    const HGLRC context = gl.wglGetCurrentContext();
    const HGLRC owned = mainContext.load(std::memory_order_acquire);
    if (!context || (owned && (owned != context || frame.perspective))) return;
    GLint list = 0;
    gl.glGetIntegerv(GL_LIST_INDEX, &list);
    if (list) return;
    GLdouble matrix[16], range[2];
    double nearPlane, farPlane;
    gl.glGetDoublev(GL_PROJECTION_MATRIX, matrix);
    if (!Projection(matrix, nearPlane, farPlane)) return;
    const HDC dc = gl.wglGetCurrentDC();
    const HWND window = WindowFromDC(dc);
    DWORD process = 0;
    if (!window || GetAncestor(window, GA_ROOT) != window || !GetWindowThreadProcessId(window, &process) ||
        process != GetCurrentProcessId() || (!owned && !allowHidden && !IsWindowVisible(window))) return;
    GLint viewport[4]{};
    gl.glGetIntegerv(GL_VIEWPORT, viewport);
    if (viewport[2] < 256 || viewport[3] < 144) return;
    if (gpu.bindFramebuffer) {
        GLint fbo = 0;
        gl.glGetIntegerv(FramebufferBinding, &fbo);
        if (fbo) return;
    }
    gl.glGetDoublev(GL_DEPTH_RANGE, range);
    if (std::abs(range[1] - range[0]) < 1e-7) return;
    if (!owned) {
        HGLRC expected = nullptr;
        if (!mainContext.compare_exchange_strong(expected, context, std::memory_order_acq_rel)) return;
    }
    std::memcpy(frame.viewport, viewport, sizeof(viewport));
    frame.nearPlane = static_cast<GLfloat>(nearPlane);
    frame.farPlane = static_cast<GLfloat>(farPlane);
    frame.depthMin = static_cast<GLfloat>(range[0]);
    frame.depthMax = static_cast<GLfloat>(range[1]);
    frame.perspective = true;
}

void BeforeProjection() noexcept {
    if (Disabled() || !Main(Gl().wglGetCurrentContext()) || !frame.perspective || frame.applied) return;
    GLint mode = 0;
    Gl().glGetIntegerv(GL_MATRIX_MODE, &mode);
    if (mode == GL_PROJECTION) Apply(WindowFromDC(Gl().wglGetCurrentDC()));
}

void BeforeProjectionMatrix(const double* matrix) noexcept {
    if (!matrix || Disabled() || !Main(Gl().wglGetCurrentContext()) || !frame.perspective || frame.applied) return;
    if (std::abs(matrix[11]) < 1e-7 && std::abs(matrix[15] - 1.0) < 1e-7) BeforeProjection();
}

void BeforeSwap(HDC dc) noexcept {
    if (Disabled() || !Main(Gl().wglGetCurrentContext()) || dc != Gl().wglGetCurrentDC()) return;
    const HWND window = WindowFromDC(dc);
    if (frame.perspective && !frame.applied) Apply(window);
    else if (!frame.perspective) PollConfig(window);
    frame.perspective = false;
    frame.applied = false;
    ++frame.ordinal;
}

void OnDeleteContext(HGLRC context) noexcept {
    if (!Main(context)) return;
    gpu = {};
    frame = {};
    mainContext.store(nullptr, std::memory_order_release);
}

}  // namespace graphics
