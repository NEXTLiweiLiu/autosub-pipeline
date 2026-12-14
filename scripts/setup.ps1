# autosub setup: Python 3.12 venv, dependencies, ffmpeg, Deno (for yt-dlp), config files.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
[CmdletBinding()]
param(
    [switch]$Recreate  # delete and rebuild .venv
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "    $msg" -ForegroundColor Green }
function Write-Warn2($msg){ Write-Host "    $msg" -ForegroundColor Yellow }

function Update-SessionPath {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

function Test-Winget {
    return [bool](Get-Command winget -ErrorAction SilentlyContinue)
}

function Install-WithWinget($id) {
    if (-not (Test-Winget)) { throw "winget is not available; install $id manually." }
    & winget install -e --id $id --accept-source-agreements --accept-package-agreements --silent
    # winget returns non-zero when the package is already installed; callers re-check instead.
    Update-SessionPath
}

function Find-Python312 {
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $exe = & py -3.12 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { $candidates += $exe.Trim() }
        } catch { }
    }
    $candidates += @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:ProgramFiles\Python312\python.exe"
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) {
            $ver = & $c -c "import sys; print('%d.%d' % sys.version_info[:2])"
            if ($ver -eq '3.12') { return $c }
        }
    }
    return $null
}

# 1. Python 3.12 -------------------------------------------------------------
Write-Step "Looking for Python 3.12"
$python = Find-Python312
if (-not $python) {
    Write-Warn2 "Python 3.12 not found, installing with winget"
    Install-WithWinget 'Python.Python.3.12'
    $python = Find-Python312
}
if (-not $python) { throw "Python 3.12 is still not available. Install it and run this script again." }
Write-Ok "Using $python"

# 2. Virtual environment -----------------------------------------------------
$venvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if ((Test-Path $venvPython) -and -not $Recreate) {
    $venvVer = & $venvPython -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ($venvVer -ne '3.12') {
        Write-Warn2 ".venv uses Python $venvVer, rebuilding with 3.12"
        $Recreate = $true
    }
}
if ($Recreate -and (Test-Path '.venv')) {
    Write-Step "Removing old .venv"
    Remove-Item -Recurse -Force '.venv'
}
if (-not (Test-Path $venvPython)) {
    Write-Step "Creating .venv"
    & $python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Failed to create .venv" }
}

Write-Step "Installing Python packages (first time downloads about 1.5 GB of CUDA libraries)"
& $venvPython -m pip install --upgrade pip --disable-pip-version-check -q
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }
& $venvPython -m pip install -U -r requirements.txt --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt failed" }
Write-Ok "Packages installed"

# 2b. Playwright Chromium (webpage fallback) --------------------------------
Write-Step "Checking Playwright Chromium (webpage fallback)"
& $venvPython -m playwright install chromium
if ($LASTEXITCODE -ne 0) {
    Write-Warn2 "Playwright Chromium could not be installed; webpage fallback will be unavailable"
}

# 3. ffmpeg -------------------------------------------------------------------
Write-Step "Checking ffmpeg"
if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Write-Ok "ffmpeg found: $((Get-Command ffmpeg).Source)"
} else {
    Write-Warn2 "ffmpeg not found, installing with winget"
    Install-WithWinget 'Gyan.FFmpeg'
    if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
        Write-Ok "ffmpeg installed: $((Get-Command ffmpeg).Source)"
    } else {
        Write-Warn2 "ffmpeg installed but not on PATH in this window yet. Open a new terminal."
    }
}

# 4. Deno (JavaScript runtime yt-dlp needs for YouTube) -----------------------
Write-Step "Checking Deno (used by yt-dlp for YouTube)"
if (Get-Command deno -ErrorAction SilentlyContinue) {
    Write-Ok "deno found: $((Get-Command deno).Source)"
} else {
    Write-Warn2 "deno not found, installing with winget"
    Install-WithWinget 'DenoLand.Deno'
    if (Get-Command deno -ErrorAction SilentlyContinue) {
        Write-Ok "deno installed: $((Get-Command deno).Source)"
    } else {
        Write-Warn2 "deno installed but not on PATH in this window yet. Open a new terminal."
    }
}

# 5. Config files -------------------------------------------------------------
Write-Step "Config files"
if (-not (Test-Path 'config.yaml')) {
    Copy-Item 'config.example.yaml' 'config.yaml'
    Write-Ok "Created config.yaml (check share_dir)"
} else {
    Write-Ok "config.yaml exists, not touched"
}
if (-not (Test-Path '.env')) {
    $bytes = New-Object byte[] 24
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = ([Convert]::ToBase64String($bytes)).Replace('+', 'A').Replace('/', 'B').Replace('=', '')
    $content = (Get-Content '.env.example' -Raw).Replace('change-me-to-a-long-random-string', $token)
    [IO.File]::WriteAllText((Join-Path $ProjectRoot '.env'), $content, (New-Object Text.UTF8Encoding($false)))
    Write-Ok "Created .env with a random AUTOSUB_TOKEN. Put your DEEPSEEK_API_KEY in it."
} else {
    Write-Ok ".env exists, not touched"
}

Write-Host ""
Write-Host "Setup finished. Next:" -ForegroundColor Green
Write-Host "  1. Edit .env (DEEPSEEK_API_KEY) and config.yaml (share_dir)"
Write-Host "  2. As administrator: powershell -ExecutionPolicy Bypass -File scripts\create_share.ps1 -Path D:\Subs"
Write-Host "  3. scripts\run.bat --selftest"
