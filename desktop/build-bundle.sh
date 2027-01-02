#!/usr/bin/env bash
# Build the desktop bundle for the commit checked out here, on this machine.
#
#   desktop/build-bundle.sh [--dir] [-- <electron-builder args>]
#
# macOS gets a DMG and ZIP, Linux an AppImage and a .deb, Windows has its
# own script (build-bundle.ps1). Artifacts land in desktop/release/.
# The build is not signed — release CI on GitHub does the packaging for
# published releases; this script is for local verification.
#
# Pattern: the reference desktop's build-bundle.sh.
set -euo pipefail

target=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) target="--dir"; shift ;;
    --) shift; break ;;
    -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "build-bundle: unknown argument $1 (see --help)" >&2; exit 2 ;;
  esac
done

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

# A local build never signs with credentials from the caller's shell.
unset APPLE_API_KEY APPLE_API_ISSUER APPLE_NOTARY_PROFILE APPLE_SIGNING_IDENTITY \
      CSC_LINK CSC_KEY_PASSWORD CSC_NAME CSC_KEYCHAIN 2>/dev/null || true
export CSC_IDENTITY_AUTO_DISCOVERY=false

# The build refuses a dirty tree: release artifacts must be reproducible
# from a commit, not from a desk drawer.
if [ -n "$(git status --porcelain --untracked-files=all -- desktop/ 2>/dev/null | grep -v 'desktop/release/')" ]; then
  echo "build-bundle: desktop/ has uncommitted changes. Commit them (the build packages the commit) or stash." >&2
  git status --short --untracked-files=all -- desktop/ >&2
  exit 1
fi

command -v npm >/dev/null 2>&1 || { echo "build-bundle: needs npm on PATH" >&2; exit 1; }

cd desktop
npm ci
npm run "dist${target:+:dir}"

echo
echo "Готово — артефакты в desktop/release/:"
ls -lh release/ | awk 'NR>1 {print "  " $NF " (" $5 ")"}'
