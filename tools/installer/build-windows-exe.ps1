param(
    [string]$Version = "1.0.0",
    [string]$CloudOrigin = "https://neighbour-yuenhk-live.onrender.com"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$WorkRoot = Join-Path $RepoRoot ".runtime\windows-installer"
$StageDir = Join-Path $WorkRoot "stage"
$DistDir = Join-Path $WorkRoot "dist"
$CacheDir = Join-Path $WorkRoot "cache"
$RuntimeDir = Join-Path $StageDir "runtime"

Write-Host "[build-installer] Repo root: $RepoRoot"
if (Test-Path $StageDir) { Remove-Item -Recurse -Force $StageDir }
if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
New-Item -ItemType Directory -Force -Path $StageDir, $DistDir, $CacheDir, $RuntimeDir | Out-Null

$PythonZipUrl = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
$PythonZipPath = Join-Path $CacheDir "python-3.12.10-embed-amd64.zip"
if (-not (Test-Path $PythonZipPath)) {
    Write-Host "[build-installer] Downloading Python 3.12.10 embeddable package..."
    Invoke-WebRequest -Uri $PythonZipUrl -OutFile $PythonZipPath
}
Expand-Archive -Path $PythonZipPath -DestinationPath $RuntimeDir -Force

$PthFile = Join-Path $RuntimeDir "python312._pth"
@(
    "python312.zip",
    ".",
    "..",
    "Lib\site-packages",
    "import site"
) | Set-Content -Path $PthFile -Encoding Ascii

$GetPipUrl = "https://bootstrap.pypa.io/get-pip.py"
$GetPipPath = Join-Path $CacheDir "get-pip.py"
if (-not (Test-Path $GetPipPath)) {
    Write-Host "[build-installer] Downloading get-pip.py..."
    Invoke-WebRequest -Uri $GetPipUrl -OutFile $GetPipPath
}

$RuntimePython = Join-Path $RuntimeDir "python.exe"
Write-Host "[build-installer] Installing pip into embedded runtime..."
& $RuntimePython $GetPipPath --no-warn-script-location --no-cache-dir
if ($LASTEXITCODE -ne 0) { throw "Failed to bootstrap pip in embedded Python runtime." }

$Packages = @(
    "fastapi==0.141.1",
    "uvicorn==0.52.4",
    "pydantic==2.13.4",
    "httpx==0.28.1",
    "bm25s==0.3.16",
    "numpy==2.5.4",
    "pillow==11.3.0",
    "PyJWT==2.15.1",
    "cryptography==50.0.2",
    "pywebpush==2.5.0"
)
Write-Host "[build-installer] Installing pinned offline/hybrid platform packages..."
& $RuntimePython -m pip install --no-warn-script-location --no-cache-dir @Packages
if ($LASTEXITCODE -ne 0) { throw "Failed to install Python packages into embedded runtime." }

Write-Host "[build-installer] Copying platform application files..."
$CopyDirs = @("deploy", "edge_hub", "ep_runtime", "local_audio_gateway", "contracts", "cloud_frontend", "airi_overlay")
foreach ($Dir in $CopyDirs) {
    $Src = Join-Path $RepoRoot $Dir
    if (Test-Path $Src) {
        Copy-Item -Path $Src -Destination (Join-Path $StageDir $Dir) -Recurse -Force
    }
}
New-Item -ItemType Directory -Force -Path (Join-Path $StageDir "tools") | Out-Null
Copy-Item -Path (Join-Path $RepoRoot "tools\prepare_ep_offline.py") -Destination (Join-Path $StageDir "tools\prepare_ep_offline.py") -Force
foreach ($RootFile in @("ACKNOWLEDGEMENTS.md", "START-ROBOT-CONSOLE.cmd", "START-ROBOT-REMOTE.cmd", "START-ROBOT-OFFLINE.cmd")) {
    $SrcFile = Join-Path $RepoRoot $RootFile
    if (Test-Path $SrcFile) {
        Copy-Item -Path $SrcFile -Destination (Join-Path $StageDir $RootFile) -Force
    }
}
Set-Content -Path (Join-Path $StageDir "VERSION.txt") -Value $Version -Encoding Ascii -NoNewline

Write-Host "[build-installer] Preparing offline EP SDK assets (best-effort)..."
try {
    & $RuntimePython (Join-Path $StageDir "tools\prepare_ep_offline.py")
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "prepare_ep_offline.py exited with code $LASTEXITCODE (continuing installer build)."
    }
} catch {
    Write-Warning "prepare_ep_offline.py skipped: $_"
}

Write-Host "[build-installer] Generating live cloud avatar head .ico..."
$IconFile = Join-Path $StageDir "neighbour-avatar.ico"
$CreditFile = Join-Path $StageDir "AVATAR-ICON-CREDIT.txt"
& $RuntimePython (Join-Path $RepoRoot "tools\generate_avatar_icon.py") `
    --output $IconFile `
    --credit-out $CreditFile `
    --cloud-origin $CloudOrigin `
    --fallback-image (Join-Path $RepoRoot "cloud_frontend\assets\preview-BifEn9T1.png")
if ($LASTEXITCODE -ne 0) { throw "Failed to generate neighbour-avatar.ico." }

Write-Host "[build-installer] Verifying embedded Python imports and create_offline_platform..."
& $RuntimePython -c "import os, shutil, tempfile; from pathlib import Path; os.chdir(r'$StageDir'); import deploy.cloud.auto_updater, deploy.cloud.visitor_analytics; from deploy.cloud.offline_app import create_offline_platform; tmp = tempfile.mkdtemp(); app = create_offline_platform(Path(r'$StageDir'), storage_root=Path(tmp), cloud_origin=''); shutil.rmtree(tmp, ignore_errors=True); print('embedded_runtime_ok')"
if ($LASTEXITCODE -ne 0) { throw "Embedded Python failed import verification." }

# Remove caches and bytecode to shrink installer size cleanly.
Get-ChildItem -Path $StageDir -Include "__pycache__" -Recurse -Directory | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $StageDir -Include "*.pyc" -Recurse -File | Remove-Item -Force -ErrorAction SilentlyContinue

Write-Host "[build-installer] Compiling native windowless launcher NeighbourLauncher.exe..."
$CscCandidates = @(
    "$env:SystemRoot\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$env:SystemRoot\Microsoft.NET\Framework\v4.0.30319\csc.exe"
)
$CscExe = $CscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $CscExe) { throw "Microsoft .NET Framework csc.exe was not found." }

$LauncherCs = Join-Path $PSScriptRoot "NeighbourLauncher.cs"
$LauncherExe = Join-Path $StageDir "NeighbourLauncher.exe"
& $CscExe /nologo /target:winexe /optimize+ /codepage:65001 "/win32icon:$IconFile" "/out:$LauncherExe" `
    /r:System.dll /r:System.Windows.Forms.dll $LauncherCs
if ($LASTEXITCODE -ne 0) { throw "csc.exe failed to compile NeighbourLauncher.exe." }

$IsccCandidates = @(
    (Get-Command "ISCC.exe" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }
$IsccExe = $IsccCandidates | Select-Object -First 1

if (-not $IsccExe) {
    Write-Host "[build-installer] Installing Inno Setup 6 via Chocolatey..."
    if (Get-Command choco -ErrorAction SilentlyContinue) {
        choco install innosetup -y --no-progress | Out-Host
        $IsccExe = @(
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    }
}
if (-not $IsccExe) { throw "Inno Setup 6 (ISCC.exe) is required and could not be located." }

$IsccDir = Split-Path -Parent $IsccExe
$ZhTwIsl = Join-Path $IsccDir "Languages\ChineseTraditional.isl"
$IssPath = Join-Path $PSScriptRoot "NeighbourPlatform.iss"

# Ensure UTF-8 with BOM on .iss for Inno Setup Unicode handling.
$IssText = Get-Content -Path $IssPath -Raw -Encoding UTF8
[System.IO.File]::WriteAllText($IssPath, $IssText, (New-Object System.Text.UTF8Encoding($true)))

$IsccArgs = @(
    "/DAppVersion=$Version",
    "/DStageDir=$StageDir",
    "/DDistDir=$DistDir",
    "/DIconFile=$IconFile"
)
if (Test-Path $ZhTwIsl) {
    $IsccArgs += "/DUseTraditionalChineseIsl=1"
}
$IsccArgs += $IssPath

Write-Host "[build-installer] Compiling Neighbour-Platform-Setup.exe with $IsccExe..."
& $IsccExe @IsccArgs
if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed to compile installer." }

$SetupExe = Join-Path $DistDir "Neighbour-Platform-Setup.exe"
if (-not (Test-Path $SetupExe)) { throw "Expected installer missing: $SetupExe" }
$Hash = (Get-FileHash -Path $SetupExe -Algorithm SHA256).Hash.ToLowerInvariant()
"$Hash  Neighbour-Platform-Setup.exe" | Set-Content -Path "$SetupExe.sha256" -Encoding Ascii
Write-Host "[build-installer] Success: $SetupExe ($((Get-Item $SetupExe).Length) bytes, sha256=$Hash)"
