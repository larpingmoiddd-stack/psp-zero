# psp-zero installer (Windows)
#
# Option 1 - no git, one command (downloads everything to %LOCALAPPDATA%\psp-zero):
#   irm https://raw.githubusercontent.com/larpingmoiddd-stack/psp-zero/main/install.ps1 | iex
#
# Option 2 - from a clone / downloaded ZIP of this repo:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1

$ErrorActionPreference = "Stop"
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}

Write-Host ""
Write-Host "psp-zero installer" -ForegroundColor Cyan
Write-Host "------------------" -ForegroundColor Cyan

# --- pick install dir: local repo copy if present, else %LOCALAPPDATA%\psp-zero ---
$local = ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot "pspzero.py")))
if ($local) {
    $dir = $PSScriptRoot
    Write-Host "install mode: using this folder ($dir)"
} else {
    $dir = Join-Path $env:LOCALAPPDATA "psp-zero"
    Write-Host "install mode: no git needed, downloading to $dir"
}

New-Item -ItemType Directory -Force -Path $dir | Out-Null

# --- bootstrap: download the files if there's no local copy ---
if (-not $local) {
    $base = "https://raw.githubusercontent.com/larpingmoiddd-stack/psp-zero/main/"
    foreach ($f in @("pspzero.py", "pspzero_gui.py", "pspzero.bat", "pspzero-cli.bat", "README.md", "LICENSE")) {
        Write-Host "  downloading $f" -ForegroundColor DarkGray
        Invoke-WebRequest -Uri ($base + $f) -OutFile (Join-Path $dir $f) -UseBasicParsing
    }
    Write-Host "[ok] files downloaded" -ForegroundColor Green
}

# --- Python check -------------------------------------------------------------
$py = Get-Command py -ErrorAction SilentlyContinue
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $py -and -not $python) {
    Write-Host ""
    Write-Host "[!] Python not found. Install it first (free, ~30 MB):" -ForegroundColor Yellow
    Write-Host "    winget install -e --id Python.Python.3.12" -ForegroundColor Yellow
    Write-Host "    ...or from https://www.python.org/downloads/" -ForegroundColor Yellow
    Write-Host "    (tick 'Add python.exe to PATH' and keep 'tcl/tk and IDLE' ticked - the GUI needs tkinter)" -ForegroundColor Yellow
    Write-Host "    then re-run this installer" -ForegroundColor Yellow
    return
}
Write-Host "[ok] Python found" -ForegroundColor Green

# --- tkinter check (the window needs it; it ships with the normal installer) ---
$tkCheck = @'
import tkinter
'@
try {
    if ($py) { $null = py -3 -c $tkCheck } else { $null = python -c $tkCheck }
    Write-Host "[ok] tkinter found (GUI window ready)" -ForegroundColor Green
} catch {
    Write-Host "[!] tkinter is missing - the window will not open." -ForegroundColor Yellow
    Write-Host "    reinstall Python from python.org with 'tcl/tk and IDLE' ticked," -ForegroundColor Yellow
    Write-Host "    or use the terminal tools only: pspzero-cli inspect GAME.iso" -ForegroundColor Yellow
}

# --- PATH (safe method: no truncation, no duplicates) -------------------------
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($null -eq $userPath) { $userPath = "" }
if ($userPath -notlike "*$dir*") {
    $newPath = $userPath.TrimEnd(";")
    if ($newPath) { $newPath = $newPath + ";" }
    [Environment]::SetEnvironmentVariable("Path", ($newPath + $dir), "User")
    Write-Host "[ok] added to user PATH (open a NEW terminal to pick it up)" -ForegroundColor Green
} else {
    Write-Host "[ok] already on PATH" -ForegroundColor Green
}

# --- next steps ---------------------------------------------------------------
Write-Host ""
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "  1. Open a NEW terminal" -ForegroundColor White
Write-Host "  2. Run the emulator window:" -ForegroundColor White
Write-Host "     pspzero" -ForegroundColor Cyan
Write-Host "  3. Inspect one of your game images:" -ForegroundColor White
Write-Host "     pspzero-cli inspect GAME.iso" -ForegroundColor Cyan
Write-Host ""
