param(
    [switch]$Release,
    [switch]$Run,
    [string]$ShadersDir = ""
)

$ErrorActionPreference = "Stop"

if (Test-Path "C:\msys64\ucrt64\bin") {
    $env:PATH = "C:\msys64\ucrt64\bin;" + $env:PATH
}

if ($ShadersDir -ne "") {
    $env:GPUI_SHADERS_DIR = $ShadersDir
} elseif (-not $env:GPUI_SHADERS_DIR) {
    $localShaders = Join-Path $PSScriptRoot "target\gpui-shaders"
    $clipliteShaders = "C:\Users\29337\.gemini\antigravity\scratch\cliplite-rs\target\gpui-shaders"
    $keystoneShaders = "C:\Users\29337\.gemini\antigravity\scratch\keystone\target\gpui-shaders"
    if (Test-Path $localShaders) {
        $env:GPUI_SHADERS_DIR = $localShaders
    } elseif (Test-Path $clipliteShaders) {
        $env:GPUI_SHADERS_DIR = $clipliteShaders
    } elseif (Test-Path $keystoneShaders) {
        $env:GPUI_SHADERS_DIR = $keystoneShaders
    }
}

Push-Location $PSScriptRoot
try {
    if ($Release) {
        cargo build --release
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $bin = Join-Path $PSScriptRoot "target\release\yuki-desktop.exe"
    } else {
        cargo build
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $bin = Join-Path $PSScriptRoot "target\debug\yuki-desktop.exe"
    }
    Write-Host "Build succeeded: $bin" -ForegroundColor Green
    if ($Run) {
        Start-Process -FilePath $bin
    }
} finally {
    Pop-Location
}
