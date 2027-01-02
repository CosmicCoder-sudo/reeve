# Building the Desktop Bundles

Per-OS desktop artifacts mirror the reference desktop's approach:
electron-builder with one `.cjs` config, per-OS local builders, and a
release CI that packages published tags on all three platforms.

| Platform | Artifacts | Builder |
|---|---|---|
| macOS | `Reeve-<ver>-mac-<arch>.dmg` + `.zip` | `desktop/build-bundle.sh` on macOS |
| Windows | `Reeve-Setup-<ver>.exe` (NSIS) | `desktop/build-bundle.ps1` on Windows |
| Linux | `Reeve-<ver>-<arch>.AppImage` + `.deb` | `desktop/build-bundle.sh` on Linux |

## What is bundled

The desktop only: `main.js`, `preload.js`, `renderer/`, the icon and
`node_modules` with `node-pty` rebuilt for the packaged Electron ABI
(`npmRebuild: true`). The **engine is not bundled** — the desktop talks
to `reeve serve` over JSON-RPC; the engine installs with pip
(`pip install reeve`, or `setup-reeve.sh` / `setup-reeve.ps1` from the
release artifacts). No signing, no notarization, no self-update feed:
published releases are packaged unsigned by CI, honestly named. The app
does carry an in-app update checker (`main.js`): it polls the GitHub
Releases API hourly, shows an in-app notice when a newer version exists
(re-noticed every 12 hours until updated), and downloads the matching
installer for the current OS/arch into `~/Downloads` — installation then
goes through the OS installer, which is what unsigned builds allow.
`REEVE_UPDATE_API` overrides the releases URL for local testing against
a fake release server.

## Local build

From a clean checkout (a dirty `desktop/` refuses the build):

```sh
desktop/build-bundle.sh            # the host OS's targets
desktop/build-bundle.sh --dir      # an unpacked smoke build, no installers
desktop/build-bundle.ps1 -Dir      # Windows
```

Artifacts land in `desktop/release/`. To test quickly without
installers: `cd desktop && npm run dist:dir`, then run the unpacked app
from `release/linux-unpacked` (or the platform's `-unpacked` folder)
against a running `reeve serve`.

## Release CI

`.github/workflows/release.yml` runs on `v*` tags (and can be
dispatched with a tag input): the engine wheel builds once (pure
Python — one artifact for all three OSes), the desktop matrix builds
macOS/Windows/Linux bundles, and everything uploads to the GitHub
release with `gh release upload --clobber`.
