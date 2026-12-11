[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

function Assert-Idle {
    $tasks = & "$env:SystemRoot\System32\tasklist.exe" /fo csv /nh
    if ($LASTEXITCODE -ne 0) { throw 'Could not read tasklist. Build skipped.' }
    $busy = $tasks | Select-String '^"(?:swkotor2?|openjk[^"]*|cl)\.exe",'
    if ($busy) { throw "Build skipped while a game or MSVC is running: $busy" }
}

function Read-Exports([string] $image) {
    $lines = & dumpbin.exe /nologo /exports $image
    if ($LASTEXITCODE -ne 0) { throw "dumpbin failed for $image" }
    $rows = foreach ($line in $lines) {
        if ($line -match '^\s*(\d+)\s+[0-9a-f]+\s+[0-9a-f]{8}\s+(\w+)\s*$') {
            [PSCustomObject]@{ Ordinal = [int]$Matches[1]; Name = $Matches[2] }
        }
    }
    if ($rows.Count -lt 350 -or ($rows.Ordinal | Sort-Object -Unique).Count -ne $rows.Count) {
        throw "Incomplete or ambiguous OpenGL export table in $image"
    }
    $rows | Sort-Object Ordinal
}

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if ($LASTEXITCODE -ne 0 -or -not $vs) { throw 'Install the Visual Studio MSVC x86/x64 build tools.' }
Import-Module (Join-Path $vs 'Common7\Tools\Microsoft.VisualStudio.DevShell.dll')
Enter-VsDevShell -VsInstallPath $vs -SkipAutomaticLocation -DevCmdArguments '-arch=x86 -host_arch=x64 -no_logo'
if ($env:VSCMD_ARG_TGT_ARCH -ne 'x86') { throw 'The compiler environment is not x86.' }

$systemExports = Read-Exports (Join-Path $env:SystemRoot 'SysWOW64\opengl32.dll')
$definitions = @('LIBRARY opengl32', 'EXPORTS') + @($systemExports | ForEach-Object {
    '    {0}=proxy_{0} @{1}' -f $_.Name, $_.Ordinal
})
Assert-Idle
$output = Join-Path $PSScriptRoot 'build'
$null = New-Item -ItemType Directory -Path $output -Force
$output = (Resolve-Path -LiteralPath $output).Path
$definitions | Set-Content -LiteralPath "$output\proxy.def" -Encoding ascii
$systemExports | ForEach-Object { 'ENTRY({0}, {1})' -f $_.Name, $_.Ordinal } |
    Set-Content -LiteralPath "$output\proxy_exports.inc" -Encoding ascii

Push-Location -LiteralPath $output
try {
    Assert-Idle
    & cl.exe /nologo /std:c++17 /O2 /MT /EHa /W4 /LD "/I$output" `
        "$PSScriptRoot\proxy.cpp" "$PSScriptRoot\effects.cpp" "$PSScriptRoot\config.cpp" `
        /link /MACHINE:X86 /DEF:proxy.def /OUT:opengl32.dll /IMPLIB:opengl32.lib user32.lib
    if ($LASTEXITCODE -ne 0) { throw 'OpenGL proxy compilation failed.' }
    $actual = Read-Exports "$output\opengl32.dll"
    if (Compare-Object $systemExports $actual -Property Ordinal, Name -CaseSensitive) {
        throw 'Proxy export names or ordinals differ from the system DLL.'
    }
    $sdkGl = Join-Path $env:WindowsSdkDir "Lib\$env:WindowsSDKLibVersion\um\x86\opengl32.lib"
    Assert-Idle
    & cl.exe /nologo /std:c++17 /O2 /MT /EHsc /W4 "$PSScriptRoot\test_scene.cpp" `
        /link /MACHINE:X86 /OUT:ghost_graphics_test.exe $sdkGl gdi32.lib user32.lib
    if ($LASTEXITCODE -ne 0) { throw 'Hidden OpenGL test compilation failed.' }
    Write-Output "Verified $($actual.Count) x86 OpenGL exports. Output is in $output"
} finally {
    Pop-Location
}
