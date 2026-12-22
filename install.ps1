# Optional: prepare a Python environment with kicad-python so HWF Studio can use live KiCad IPC.
# Without it the Studio uses KiCad's bundled Python and file-based board parsing.
param([switch]$SkipPip)

$ErrorActionPreference = "Stop"
$venv = Join-Path $env:LOCALAPPDATA "HWF\venv"

$kicadPython = $null
foreach ($root in @("C:\Program Files\KiCad", "D:\Program Files\KiCad", "E:\Program Files\KiCad")) {
    if (Test-Path $root) {
        foreach ($v in (Get-ChildItem $root -Directory | Sort-Object Name -Descending)) {
            $candidate = Join-Path $v.FullName "bin\python.exe"
            if (Test-Path $candidate) { $kicadPython = $candidate; break }
        }
    }
    if ($kicadPython) { break }
}
if (-not $kicadPython) { throw "KiCad 10 not found. Install KiCad 10 first." }

if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $venv) | Out-Null
    & $kicadPython -m venv $venv
}
if (-not $SkipPip) {
    Write-Host "Installing kicad-python==0.9.3 into $venv ..."
    & (Join-Path $venv "Scripts\python.exe") -m pip install --disable-pip-version-check --quiet "kicad-python==0.9.3"
    if ($LASTEXITCODE -ne 0) { Write-Host "kicad-python install failed (live IPC will stay unavailable)." -ForegroundColor Yellow }
}
Write-Host "Done. Restart DSH so the plugin can pick up $venv."
