# Install the Reeve engine into an isolated venv (Windows).
#
#   setup-reeve.ps1 [-Source reeve] [-Dest "$env:LOCALAPPDATA\reeve"]
#
# Default source: PyPI (`pip install reeve`); -Source installs from a
# checkout (or from a wheel built by the release CI). macOS and Linux
# have their own script: setup-reeve.sh. Pattern: setup-hermes.ps1.
#
# After this: run `reeve doctor`, put the key into .env, `reeve chat`.
[CmdletBinding()]
param(
    [string]$Source = 'reeve',
    [string]$Dest = "$env:LOCALAPPDATA\reeve",
    [string]$Python = 'python'
)

$ErrorActionPreference = 'Stop'

$py = Get-Command $Python -ErrorAction SilentlyContinue
if (-not $py) { Write-Error "needs python on PATH" }
$version_ok = & $Python.Source -c 'import sys; sys.exit(sys.version_info < (3, 12))'
if ($LASTEXITCODE -ne 0) { Write-Error "needs Python 3.12+ (found $(& $Python.Source --version))" }

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
if (-not (Test-Path "$Dest\venv")) {
    & $Python.Source -m venv "$Dest\venv"
}
$venvPython = "$Dest\venv\Scripts\python.exe"
& $venvPython -m pip install --upgrade pip | Out-Null
& $venvPython -m pip install $Source
if ($LASTEXITCODE -ne 0) { Write-Error "pip install failed" }

Write-Host "Движок установлен: $Dest\venv\Scripts\reeve.exe"
Write-Host "Запуск: reeve doctor (добавьте $Dest\venv\Scripts в PATH или вызывайте по полному пути)."
Write-Host "Ключи: в .env рабочей папки (reeve doctor подскажет); источники — [[secrets.entries]]."
