# Build script for OpenFace2Server (Phase 2 v1: file-input mode)
# Avoids hardcoding Chinese-character path literals because PowerShell 5.1
# loads .ps1 files using the system OEM codepage (CP950 on this machine),
# which corrupts UTF-8 literals in the source file. Paths are derived from
# $PSScriptRoot (a filesystem-API string) instead.

param(
    [switch]$RunSmokeTest,    # if set, runs the built exe on a sample image
    [string]$SampleImage = "" # path to a JPEG to feed for smoke test
)

$ErrorActionPreference = 'Stop'

$Root   = $PSScriptRoot
$AFER   = Split-Path $Root -Parent
$OFBin  = Join-Path $AFER  "OpenFace\bin\OpenFace_2.2.0_win_x64"
$OFSrc  = Join-Path $Root  "third_party\OpenFace\lib\local"
$Dlib   = Join-Path $Root  "third_party\dlib"
$OCV    = Join-Path $Root  "third_party\opencv\build"
$Json   = Join-Path $Root  "third_party\json"
$CppZmq = Join-Path $Root  "third_party\cppzmq"
$Build  = Join-Path $Root  "build"
$Source = Join-Path $Root  "OpenFace2Server.cpp"

if (-not (Test-Path $Build)) { New-Item -ItemType Directory -Path $Build | Out-Null }
foreach ($p in @($OFBin, $OFSrc, $Dlib, $OCV, $Json, $CppZmq, $Source)) {
    if (-not (Test-Path $p)) { throw "Missing dep path: $p" }
}

# --------------------------------------------------------------------
# 1. Pull MSVC environment
# --------------------------------------------------------------------
$Vcvars = "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path $Vcvars)) { throw "vcvars64.bat not found at $Vcvars" }

Write-Host "[INFO] Importing MSVC environment..." -ForegroundColor Cyan
# Redirect vcvars64's stderr to NUL inside cmd.exe before PowerShell sees it,
# otherwise PS 5.1 wraps it in NativeCommandError and aborts under
# $ErrorActionPreference='Stop'.
$envText = & cmd.exe /c "`"$Vcvars`" >nul 2>nul && set"
foreach ($line in $envText) {
    if ($line -match '^([^=]+)=(.*)$') {
        Set-Item -Path "env:$($matches[1])" -Value $matches[2]
    }
}
Write-Host "[INFO] cl.exe -> $((Get-Command cl.exe).Source)" -ForegroundColor Cyan

# --------------------------------------------------------------------
# 1.5. Generate import libs (openblas.lib, libzmq.lib) from their DLLs.
#      OpenFace 2.2 release ships these DLLs but not their import libs.
# --------------------------------------------------------------------
function New-ImportLibFromDll {
    param(
        [Parameter(Mandatory)] [string] $DllPath,
        [Parameter(Mandatory)] [string] $LibPath,
        [Parameter(Mandatory)] [string] $LibraryName    # e.g. "openblas" (no .lib)
    )
    if (Test-Path $LibPath) { return }
    if (-not (Test-Path $DllPath)) { throw "DLL not found: $DllPath" }
    Write-Host "[INFO] Generating $(Split-Path $LibPath -Leaf) from $(Split-Path $DllPath -Leaf) ..." -ForegroundColor Cyan
    $exports = & dumpbin /nologo /exports $DllPath
    $names = New-Object System.Collections.Generic.List[string]
    foreach ($line in $exports) {
        # dumpbin format: "  ordinal  hint  rva  name [= forward]"
        if ($line -match '^\s+\d+\s+[0-9A-Fa-f]+\s+[0-9A-Fa-f]+\s+(\S+)') {
            $names.Add($matches[1])
        }
    }
    if ($names.Count -eq 0) { throw "Failed to parse any exports from $DllPath" }
    Write-Host "[INFO]   parsed $($names.Count) exported symbols" -ForegroundColor DarkGray
    $defPath = [IO.Path]::ChangeExtension($LibPath, ".def")
    $defLines = @("LIBRARY $LibraryName", "EXPORTS") + $names
    Set-Content -Path $defPath -Value $defLines -Encoding ASCII
    & lib /nologo /def:"$defPath" /machine:x64 /out:"$LibPath" | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $LibPath)) {
        throw "lib.exe failed to produce $LibPath"
    }
    Write-Host "[OK]    $(Split-Path $LibPath -Leaf) produced" -ForegroundColor Green
}

New-ImportLibFromDll `
    -DllPath (Join-Path $OFBin "openblas.dll") `
    -LibPath (Join-Path $Build "openblas.lib") `
    -LibraryName "openblas"

New-ImportLibFromDll `
    -DllPath (Join-Path $OFBin "amd64\libzmq.dll") `
    -LibPath (Join-Path $Build "libzmq.lib") `
    -LibraryName "libzmq"

# --------------------------------------------------------------------
# 2. Compose cl.exe invocation
# --------------------------------------------------------------------
$includes = @(
    "/I`"$OFSrc\FaceAnalyser\include`"",
    "/I`"$OFSrc\LandmarkDetector\include`"",
    "/I`"$OFSrc\Utilities\include`"",
    "/I`"$Dlib`"",
    "/I`"$OCV\include`"",
    "/I`"$Json`"",
    "/I`"$CppZmq`""
)

$libpaths = @(
    "/LIBPATH:`"$OFBin`"",
    "/LIBPATH:`"$OCV\x64\vc15\lib`"",
    "/LIBPATH:`"$Build`""    # for the synthesized openblas.lib
)

$libs = @(
    "FaceAnalyser.lib",
    "LandmarkDetector.lib",
    "Utilities.lib",
    "opencv_world410.lib",
    "openblas.lib",
    "libzmq.lib"
)

$exeOut = Join-Path $Build "OpenFace2Server.exe"

# OpenFace's prebuilt .lib references these dlib classes but does not provide
# their definitions. Compile only what's actually referenced — avoids both the
# 30+ second cost of full dlib/all/source.cpp and possible duplicate-symbol
# clashes with whatever dlib code IS already baked into FaceAnalyser.lib.
$dlibSources = @(
    (Join-Path $Dlib "dlib\test_for_odr_violations.cpp"),
    (Join-Path $Dlib "dlib\base64\base64_kernel_1.cpp"),
    (Join-Path $Dlib "dlib\entropy_decoder\entropy_decoder_kernel_2.cpp")
)

$compileFlags = @(
    "/nologo", "/std:c++17", "/EHsc", "/MD", "/O2", "/W3",
    "/D_CRT_SECURE_NO_WARNINGS",
    "/DNOMINMAX",
    # OpenFace 2.2 was compiled against dlib 19.13 with the version-mismatch
    # sentinel enabled. Our source + test_for_odr_violations.cpp must define
    # the same macro so the literal sentinel symbol is emitted on both sides.
    "/DDLIB_CHECK_FOR_VERSION_MISMATCH=DLIB_VERSION_MISMATCH_CHECK__EXPECTED_VERSION_19_13_0",
    "/Fo`"$Build\\`""
) + $includes + @("`"$Source`"") + ($dlibSources | ForEach-Object { "`"$_`"" })

$linkFlags = @("/link") + $libpaths + $libs + @("/OUT:`"$exeOut`"")

$argv = $compileFlags + $linkFlags
$cmdLine = "cl.exe " + ($argv -join " ")

Write-Host "[INFO] Compiling OpenFace2Server.cpp ..." -ForegroundColor Cyan
Push-Location $Build
try {
    Invoke-Expression $cmdLine
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[FAIL] Build failed (exit $LASTEXITCODE)" -ForegroundColor Red
        exit 1
    }
} finally {
    Pop-Location
}

Write-Host "[OK] Build succeeded -> $exeOut" -ForegroundColor Green

# --------------------------------------------------------------------
# 3. Copy runtime DLLs next to the .exe
# --------------------------------------------------------------------
Write-Host "[INFO] Copying runtime DLLs..." -ForegroundColor Cyan
foreach ($dll in @("opencv_world410.dll", "openblas.dll", "flang.dll", "flangrti.dll", "libomp.dll")) {
    $src = Join-Path $OFBin $dll
    if (Test-Path $src) { Copy-Item $src -Destination $Build -Force }
}
# libzmq + its dependency libsodium live in OF's amd64/ subfolder
foreach ($dll in @("libzmq.dll", "libsodium.dll")) {
    $src = Join-Path $OFBin "amd64\$dll"
    if (Test-Path $src) { Copy-Item $src -Destination $Build -Force }
}

# --------------------------------------------------------------------
# 4. Optional smoke test
# --------------------------------------------------------------------
if ($RunSmokeTest) {
    if (-not $SampleImage) {
        # Default to one of OpenFace's bundled samples
        $SampleImage = Join-Path $OFBin "samples\image_sequence\015.jpg"
    }
    if (-not (Test-Path $SampleImage)) {
        Write-Host "[WARN] sample image not found: $SampleImage" -ForegroundColor Yellow
        exit 0
    }
    Write-Host ""
    Write-Host "[INFO] Smoke test: $exeOut <of_bin> --image $SampleImage" -ForegroundColor Cyan
    Write-Host ("-" * 60)
    & $exeOut $OFBin "--image" $SampleImage
    $rc = $LASTEXITCODE
    Write-Host ("-" * 60)
    Write-Host "[INFO] OpenFace2Server.exe exited with code $rc"
    exit $rc
}
