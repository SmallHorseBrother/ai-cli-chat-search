# install.ps1 — Create desktop + Start Menu shortcuts to chat_search_gui.pyw on Windows.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
#
# Re-run any time to refresh the shortcut.

$ErrorActionPreference = "Stop"

# Repo root = parent of this script's directory.
$repoRoot = Split-Path -Parent $PSScriptRoot
$gui      = Join-Path $repoRoot "chat_search_gui.pyw"

if (-not (Test-Path $gui)) {
    Write-Error "Cannot find $gui — run this script from inside the cloned repo."
    exit 1
}

# Find pythonw.exe. Try PATH first, then common Anaconda / official installer locations.
$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe",
        "$env:USERPROFILE\anaconda3\pythonw.exe",
        "$env:USERPROFILE\miniconda3\pythonw.exe",
        "C:\Python3*\pythonw.exe",
        "D:\software\anaconda\pythonw.exe"
    )
    foreach ($pat in $candidates) {
        $found = Get-ChildItem $pat -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $pythonw = $found.FullName; break }
    }
}

if (-not $pythonw) {
    Write-Error "pythonw.exe not found. Install Python (>= 3.10) and ensure pythonw is on PATH, or edit this script's `$candidates list."
    exit 1
}

Write-Host "Using pythonw at: $pythonw"
Write-Host "GUI target:       $gui"

function New-Shortcut($lnkPath) {
    $shell = New-Object -ComObject WScript.Shell
    $lnk   = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath       = $pythonw
    $lnk.Arguments        = '"' + $gui + '"'
    $lnk.WorkingDirectory = $repoRoot
    $lnk.IconLocation     = "$pythonw,0"
    $lnk.Description      = "AI CLI Chat Search"
    $lnk.Save()
    Write-Host "Created: $lnkPath"
}

# Desktop shortcut
$desktop = [Environment]::GetFolderPath("Desktop")
New-Shortcut (Join-Path $desktop "AI 对话搜索.lnk")

# Start Menu shortcut
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
New-Shortcut (Join-Path $startMenu "AI 对话搜索.lnk")

Write-Host ""
Write-Host "Done. Double-click 'AI 对话搜索' on your desktop to launch."
