param(
    [switch]$SkipTests,
    [switch]$InstallClis
)

$ErrorActionPreference = "Stop"

function Find-Python310Plus {
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $pyOut = & py -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $pyOut) {
                $candidates += ($pyOut | Select-Object -First 1).Trim()
            }
        } catch {}
    }
    $wherePy = & where.exe python 2>$null
    if ($wherePy) {
        foreach ($line in $wherePy) {
            if ($line -and ($line -notmatch "WindowsApps\\python\.exe$")) {
                $candidates += $line.Trim()
            }
        }
    }
    foreach ($pyPath in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path $pyPath)) { continue }
        & $pyPath -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            return $pyPath
        }
    }
    return $null
}

function Add-UserPathEntry {
    param([string]$Entry)
    $current = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($current) {
        $parts = @($current -split ";" | Where-Object { $_ -and $_.Trim() -ne "" })
    }
    $normalized = $Entry.TrimEnd("\")
    $exists = $parts | Where-Object { $_.TrimEnd("\").Equals($normalized, [System.StringComparison]::OrdinalIgnoreCase) }
    if (-not $exists) {
        $parts += $Entry
        [Environment]::SetEnvironmentVariable("Path", ($parts -join ";"), "User")
        return $true
    }
    return $false
}

function Find-CodexCli {
    $hit = & where.exe codex 2>$null
    if ($LASTEXITCODE -eq 0 -and $hit) {
        return ($hit | Select-Object -First 1).Trim()
    }
    $npmCmd = Join-Path $env:APPDATA "npm\codex.cmd"
    if (Test-Path $npmCmd) { return $npmCmd }
    return $null
}

function Find-AgyCli {
    $hit = & where.exe agy 2>$null
    if ($LASTEXITCODE -eq 0 -and $hit) {
        return ($hit | Select-Object -First 1).Trim()
    }
    $official = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
    if (Test-Path $official) { return $official }
    return $null
}

function Install-AgyCli {
    $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    $platform = if ($arch -eq "ARM64") { "windows_arm64" } elseif ($arch -eq "AMD64") { "windows_amd64" } else { throw "Unsupported CPU architecture: $arch" }
    $manifestUrl = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/$platform.json"
    $manifest = Invoke-RestMethod -Uri $manifestUrl

    $stagingDir = Join-Path $env:LOCALAPPDATA "antigravity\staging"
    New-Item -ItemType Directory -Force -Path $stagingDir | Out-Null
    $stagingBin = Join-Path $stagingDir "agy.exe"

    & curl.exe -fSL --retry 3 --speed-limit 1024 --speed-time 15 -o $stagingBin $manifest.url
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to download agy binary from $($manifest.url)"
    }
    $actualHash = (Get-FileHash $stagingBin -Algorithm SHA512).Hash.ToLower()
    if ($actualHash -ne $manifest.sha512.ToLower()) {
        Remove-Item $stagingBin -Force -ErrorAction SilentlyContinue
        throw "SHA-512 checksum mismatch for downloaded agy.exe"
    }

    $targetDir = Join-Path $env:LOCALAPPDATA "agy\bin"
    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    $targetBin = Join-Path $targetDir "agy.exe"
    Copy-Item -Path $stagingBin -Destination $targetBin -Force
    Unblock-File -Path $targetBin -ErrorAction SilentlyContinue
    Remove-Item $stagingBin -Force -ErrorAction SilentlyContinue

    try {
        & $targetBin install | Out-Null
    } catch {
        # Ignore non-fatal setup warnings
    }
    Add-UserPathEntry -Entry $targetDir | Out-Null
    return $targetBin
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = Join-Path $env:USERPROFILE ".agentrelay\venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvScripts = Join-Path $VenvDir "Scripts"
$SkillSrc = Join-Path $RepoRoot "skills\agentrelay-setup\SKILL.md"
$SkillDir = Join-Path $env:USERPROFILE ".gemini\config\skills\agentrelay-setup"
$SkillDst = Join-Path $SkillDir "SKILL.md"

$PythonExe = Find-Python310Plus
if (-not $PythonExe) {
    Write-Error "Python 3.10 or newer (non-Store python.exe) is required."
    exit 1
}
$pyVer = & $PythonExe --version 2>&1
Write-Host "[1/5] Using Python: $PythonExe ($pyVer)"

Write-Host "[2/5] Preparing virtualenv at $VenvDir..."
if (-not (Test-Path $VenvPython)) {
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
& $VenvPython -m pip install -e "$RepoRoot[mcp]"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/5] Configuring User PATH..."
$pathChanged = Add-UserPathEntry -Entry $VenvScripts
if ($pathChanged) {
    Write-Host "  Added $VenvScripts to User PATH."
}
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")

Write-Host "[4/5] Installing agentrelay-setup skill..."
New-Item -ItemType Directory -Force -Path $SkillDir | Out-Null
Copy-Item -Path $SkillSrc -Destination $SkillDst -Force

Write-Host "[5/5] Checking official CLIs (codex / agy)..."
$codexPath = Find-CodexCli
if (-not $codexPath -and $InstallClis) {
    if (Get-Command npm -ErrorAction SilentlyContinue) {
        Write-Host "  Installing @openai/codex via npm..."
        & npm install -g @openai/codex
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Add-UserPathEntry -Entry (Join-Path $env:APPDATA "npm") | Out-Null
        $codexPath = Find-CodexCli
    } else {
        Write-Warning "npm not found; cannot auto-install @openai/codex."
    }
}

$agyPath = Find-AgyCli
if (-not $agyPath -and $InstallClis) {
    Write-Host "  Installing Antigravity CLI (agy)..."
    $agyPath = Install-AgyCli
}

if ($codexPath) {
    Write-Host "  - codex: $codexPath"
} else {
    Write-Host "  - codex: NOT FOUND (install via: npm install -g @openai/codex, or re-run with -InstallClis)"
}

if ($agyPath) {
    Write-Host "  - agy:   $agyPath"
} else {
    Write-Host "  - agy:   NOT FOUND (install via: irm https://antigravity.google/cli/install.ps1 | iex, or re-run with -InstallClis)"
}

if (-not $SkipTests) {
    Write-Host "Running full unit test suite..."
    & $VenvPython -m unittest discover -s (Join-Path $RepoRoot "tests") -v
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host "Done! Open a new terminal window if PATH was updated."
