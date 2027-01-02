# Build the Windows desktop bundle for the commit checked out here.
#
#   desktop/build-bundle.ps1 [-Dir]
#
# Windows gets an NSIS installer; macOS and Linux have their own script
# (build-bundle.sh). Artifacts land in desktop/release/. The build is not
# signed — release CI on GitHub does the packaging for published releases.
#
# Pattern: the reference desktop's build-bundle.ps1.
[CmdletBinding()]
param(
    [switch]$Dir
)

$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

# A local build never signs with credentials from the caller's shell.
$env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'

# The build refuses a dirty tree: release artifacts must be reproducible
# from a commit, not from a desk drawer.
$dirty = git status --porcelain --untracked-files=all -- desktop/ 2>$null |
    Where-Object { $_ -notmatch 'desktop/release/' }
if ($dirty) {
    Write-Error "desktop/ has uncommitted changes. Commit them (the build packages the commit) or stash."
    git status --short --untracked-files=all -- desktop/
    exit 1
}

$npm = Get-Command npm -ErrorAction SilentlyContinue
if (-not $npm) { Write-Error "needs npm on PATH" }

Set-Location desktop
npm ci
if ($Dir) { npm run 'dist:dir' } else { npm run 'dist' }

Write-Host ""
Write-Host "Готово — артефакты в desktop/release/:"
Get-ChildItem release | ForEach-Object { Write-Host ("  " + $_.Name + " (" + $_.Length + " B)") }
