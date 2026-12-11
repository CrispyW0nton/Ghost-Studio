# KOTOR graphics effects

This optional 32-bit OpenGL proxy runs a screen-space effects pass in the Windows releases of KOTOR I and II. GhostStudio controls its INI through the Graphics workspace. The DLL starts with every effect off. The game keeps drawing through the 32-bit Windows OpenGL library if the effects pass fails. The DLL writes one failure line to `ghost_graphics.log` beside it.

## Build and verify

Run from the worktree root with Visual Studio 2022's MSVC x86/x64 tools and Windows SDK installed.

```powershell
& .\native\KotorGraphics\build_x86.ps1
```

The script checks `tasklist` before compilation, generates x86 forwarding stubs and a definition file from the local SysWOW64 `opengl32.dll`, then compares every export name and ordinal after linking. The checked-in `proxy.def` records the baseline Windows export table. Both the DLL and the hidden test executable use the static CRT. Outputs go to `native/KotorGraphics/build/`, where the Graphics page looks for `opengl32.dll`.

`build\ghost_graphics_test.exe` renders 60 hidden frames with lit cubes and a HUD, saves BMPs, and fails unless the 3D pixels change with effects on while the HUD and Off pixels match exactly. It writes only its INI, log and BMPs beside itself.

## Integration and use

- Register `graphics_page:GraphicsPage` as the `graphics` workspace in `src.gui.modkit.workspace_shell`. Package its module and `src.core.modkit.game_graphics` with the corresponding Display and Tools payloads. Pass the existing `StudioContext`.
- Build it with `build_x86.ps1` and the page offers `native/KotorGraphics/build/opengl32.dll` automatically. Otherwise the page prompts for the built DLL. Select the game, close it, and confirm installation. An existing OpenGL DLL requires explicit replacement approval. Remove effects to restore its verified original bytes from `ghost_graphics_backup`. The INI settings are retained for later use.
- Choose a preset or edit its effects, then click **Apply changes**. Each Apply atomically replaces `ghost_graphics.ini` after saving the prior version. The game checks the INI timestamp at most once per second. Press **F11** in the game for a session-only before/after comparison, or choose another function key in the workspace.

## Rendering behavior

The proxy observes the legacy projection and geometry calls for one eligible window context. It captures the default back buffer before the first HUD projection change after perspective drawing. It uses presentation as fallback when there is no orthographic or identity boundary. Both retail executables import GDI `SwapBuffers`, so the proxy routes that one import through the same fallback when the entry still points to the Windows implementation. Menus with no perspective draws and small viewports skip the pass. Screens that render HUD geometry under the perspective projection can reach the presentation fallback with the HUD already drawn.

The pass samples display-encoded colour and, for depth-dependent effects, window depth. It reconstructs eye distance using the perspective projection and the captured depth range. The shaders target GLSL 1.20 with a GLSL 1.10 path on OpenGL 2.0 drivers. The optional ARB or EXT framebuffer path stages the output before copying it back. With every effect off the proxy performs no texture copies or writeback. The pass uses an immediate-mode triangle and leaves the game's matrices, array buffers and VAO untouched. OpenGL provides no setter for the error flag, so checking a fault consumes that error.
