param(
    [Parameter(Mandatory = $true)]
    [string]$Version,
    [string]$Notes = "Yuki 新版本发布",
    [string]$Repo = "ALiingg/Yuki",
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$DistDir = Join-Path $Root "dist\v$Version"
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null

# Compute Android versionCode from SemVer (major*10000 + minor*100 + patch)
$parts = $Version.Split(".") | ForEach-Object { [int]$_ }
$vCode = $parts[0] * 10000 + $parts[1] * 100 + $parts[2]

if (-not $SkipBuild) {
    # 1. Sync versions in build.gradle.kts and Cargo.toml
    $gradleFile = Join-Path $Root "android\app\build.gradle.kts"
    $gradleTxt = Get-Content $gradleFile -Raw
    $gradleTxt = $gradleTxt -replace 'versionCode\s*=\s*\d+', "versionCode = $vCode"
    $gradleTxt = $gradleTxt -replace 'versionName\s*=\s*"[^"]+"', "versionName = `"$Version`""
    Set-Content -Path $gradleFile -Value $gradleTxt -Encoding UTF8

    $cargoFile = Join-Path $Root "desktop\Cargo.toml"
    $cargoTxt = Get-Content $cargoFile -Raw
    $cargoTxt = $cargoTxt -replace '(?m)^version\s*=\s*"[^"]+"', "version = `"$Version`""
    Set-Content -Path $cargoFile -Value $cargoTxt -Encoding UTF8

    # 2. Build signed Android Release APK
    Push-Location (Join-Path $Root "android")
    try {
        .\gradlew.bat assembleRelease --no-daemon
        if ($LASTEXITCODE -ne 0) { throw "Android assembleRelease failed" }
    } finally { Pop-Location }

    # 3. Build Windows Desktop Release Binary
    & (Join-Path $Root "desktop\build.ps1") -Release
    if ($LASTEXITCODE -ne 0) { throw "Desktop release build failed" }
}

# 4. Package artifacts into dist\v<Version>
$apkSrc = Join-Path $Root "android\app\build\outputs\apk\release\app-release.apk"
$apkDst = Join-Path $DistDir "Yuki-Android-v$Version.apk"
Copy-Item $apkSrc $apkDst -Force

$exeSrc = Join-Path $Root "desktop\target\release\yuki-desktop.exe"
$setupDst = Join-Path $DistDir "Yuki-Desktop-Setup-v$Version.exe"
$makensis = "C:\Program Files (x86)\NSIS\makensis.exe"
& $makensis "/DAPP_VERSION=$Version" "/DSOURCE_EXE=$exeSrc" "/DOUT_FILE=$setupDst" (Join-Path $Root "desktop\installer\yuki-setup.nsi")
if ($LASTEXITCODE -ne 0) { throw "NSIS build failed" }

$zipDst = Join-Path $DistDir "Yuki-Desktop-Portable-v$Version-win64.zip"
if (Test-Path $zipDst) { Remove-Item $zipDst -Force }
Compress-Archive -Path $exeSrc, (Join-Path $Root "desktop\installer\yuki.ico") -DestinationPath $zipDst

# 5. Generate SHA-256 checksums
$checksumFile = Join-Path $DistDir "checksums-sha256.txt"
$lines = foreach ($f in @($apkDst, $setupDst, $zipDst)) {
    $h = (Get-FileHash $f -Algorithm SHA256).Hash.ToLowerInvariant()
    "$h  $(Split-Path -Leaf $f)"
}
Set-Content -Path $checksumFile -Value ($lines -join "`n") -Encoding ASCII

Write-Host "Artifacts packaged in $DistDir" -ForegroundColor Green

# 6. Publish GitHub Release
$tag = "v$Version"
& gh release create $tag $apkDst $setupDst $zipDst $checksumFile --repo $Repo --title "Yuki $tag" --notes $Notes --latest
if ($LASTEXITCODE -ne 0) { throw "gh release create failed" }
Write-Host "Published https://github.com/$Repo/releases/tag/$tag" -ForegroundColor Cyan
