# Ghost Studio 6.1.1 for Windows

[Editor and installer source](https://github.com/CrispyW0nton/Ghost-Studio/tree/v6.1.1) · [Library sources](SOURCE.txt) · [Package inventory](Dependencies.csv) · [License notices](Licenses)

Use a clean, short checkout path on Windows x64, Visual Studio with the C++ desktop workload and Windows SDK, MSBuild, full CPython 3.13.0 x64 with pip, and Inno Setup 7.1.1 on PATH. Build from the root of the v6.1.1 checkout. The build invokes MSBuild for the x64 Release configuration and uses pip to install pinned packages for the bundled runtime. Setup itself works offline.

## Revised packaging for maintainers

Version 6.1.1 uses the revised offline packaging introduced after 6.1.0. The first installer included optional Qt modules such as Charts and Graphs and lacked the consolidated notices. [SOURCE.txt](SOURCE.txt) covers both versions and explains how to replace libraries. [sources.json](sources.json) maps the 103 Python distributions to versions and source downloads. Checksums there refer to source archives where available. [runtime-hashes.json](runtime-hashes.json) separately identifies reviewed Windows runtime binaries. Keep the original license texts, project [NOTICE](../../../NOTICE), installed wheel metadata and upstream notices together. Third-party terms apply separately.

Use the checkout containing this guide in a clean build directory. The release script stages its input under a name ending in `-staging`. Never distribute that intermediate directory.

~~~powershell
py -3.13 -B scripts/release/windows/test_prepare.py
py -3.13 scripts/release/build_release.py --version 6.1.1
$stage = (Resolve-Path .\build\release\GhostStudio-v6.1.1-win64).Path
ISCC.exe "/DStage=$stage" "/O$PWD\build\release" scripts\release\windows\GhostStudio.iss
~~~

For a previously built clean stage, use `py -3.13 -B scripts/release/windows/prepare.py INPUT NEW_OUTPUT`. Inspect the generated Dependencies.csv and SHA256SUMS.txt. Stop on a version, native binary, license or source mismatch. Review changes against upstream, update the source pin, hashes and notices, and retest before releasing a new build. Hashes are build checks only. The application permits replacement of its shared libraries.

For an installation test, use a clean Windows account and a separate application folder. Check launch, game path selection, asset search and preview, MCP import, the Start menu source link, and uninstall. Keep game data, saves and working projects outside that folder.

## Historical 6.1.0 release

[Editor source at fb593ee2](https://github.com/CrispyW0nton/Ghost-Studio/tree/fb593ee20068c29d0a30a7ed3c7abdf8c1ef9685) · [Download editor source](https://github.com/CrispyW0nton/Ghost-Studio/archive/fb593ee20068c29d0a30a7ed3c7abdf8c1ef9685.zip) · [Original installer files](initial) · [Dependency sources](SOURCE.txt) · [Package inventory](Dependencies.csv) · [Notices](Licenses)

The original Windows archive was submitted to Nexus Mods as KOTOR mod 1943, file 3542. The following information is for source inspection and build review. Please respect host quarantine decisions and keep security protections enabled. A checksum identifies a file. It cannot establish safety.

| Original file | SHA-256 |
| --- | --- |
| GhostStudio-6.1.0-Windows-x64.zip | 45959beb9b4d8cdc555b06e6fac042e60aff551138e68c1a2a4e2fd61ef629b4 |
| GhostStudio-6.1.0-Setup-x64.exe | 8ca8f17503672fa4ab38c0d80864c34bf1f867bad88bbab3818c0d39c8ee0868 |

### Reviewing the first installer

Use a short, clean path on Windows x64 with Git, the Visual Studio C++ desktop workload, MSBuild, Windows SDK, full CPython 3.13.0 x64 with pip, and Inno Setup 7.1.1. Put ISCC.exe on PATH. Run the commands from the repository root of the checkout containing this guide. Use a separate, empty sibling path for the historical source. Review build scripts before running them. Build dependencies require network access.

~~~powershell
$kit = (Resolve-Path .\scripts\release\windows).Path
git clone https://github.com/CrispyW0nton/Ghost-Studio.git ..\gs-review
Set-Location ..\gs-review
git checkout --detach fb593ee20068c29d0a30a7ed3c7abdf8c1ef9685
py -3.13 scripts/release/build_release.py --version 6.1.0
$stage = (Resolve-Path .\build\release\GhostStudio-v6.1.0-win64).Path
$setup = (New-Item -ItemType Directory .\build\review-setup).FullName
Copy-Item "$kit\initial\*" $setup
Copy-Item "$kit\studio.ico","$kit\studio.png","$kit\small.png" $setup
ISCC.exe "/DStage=$stage" "/O$setup" "$setup\GhostStudio.iss"
~~~

The historical build script invokes MSBuild on GhostRigger.sln in Release x64, embeds the editor payload, stages the host, adds a private Python runtime and MCP sources, and checks imports. The original build used a local staging folder with an older version label. The directory name is not used as the installer version. The installer takes the staged directory, **not** the portable zip. The posted archive included the setup executable, SHA256.txt, Start Here.txt, LICENSE, NOTICE and a source patch. The editor snapshot was pushed to main after the upload. The package inventory records the staged Python versions. Toolchain revisions, pip resolution, timestamps, file ordering and local paths can affect bytes. No byte-for-byte rebuild is claimed.
