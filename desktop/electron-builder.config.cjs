// THE electron-builder configuration — the whole thing, one file. There is
// no "build" field in package.json: the dist scripts always pass --config
// for this file, so a stray package.json field would be silently ignored
// anyway, and splitting the config across JSON + this overlay is how the
// two halves drift. Pattern: the reference desktop's single .cjs config.
//
// @ts-check
'use strict'

const version = require('./package.json').version

/** @type {import('electron-builder').Configuration} */
const config = {
  appId: 'pro.reeve.desktop',
  productName: 'Reeve',
  // The engine is NOT bundled: the desktop talks to `reeve serve` over
  // JSON-RPC; the engine installs with pip (setup-reeve.sh / .ps1 / PyPI).
  // Everything the renderer needs rides the files below; node_modules with
  // the rebuilt node-pty comes in through asar unpacking automatically.
  directories: { output: 'release' },
  files: ['main.js', 'preload.js', 'renderer/**', 'icon.png', 'package.json'],
  asarUnpack: ['node_modules/node-pty/**'],
  // Local builds never sign or notarize: the release CI on GitHub signs
  // nothing either — unsigned artifacts, honestly named.
  mac: {
    target: ['dmg', 'zip'],
    category: 'public.app-category.productivity',
    icon: 'icon.png',
    artifactName: 'Reeve-${version}-mac-${arch}.${ext}',
  },
  win: {
    target: ['nsis'],
    icon: 'icon.png',
    artifactName: 'Reeve-Setup-${version}.${ext}',
  },
  linux: {
    target: ['AppImage', 'deb'],
    category: 'Utility',
    icon: 'icon.png',
    artifactName: 'Reeve-${version}-${arch}.${ext}',
    maintainer: 'Reeve Authors',
    desktop: { Name: 'Reeve', Comment: 'Локальный ИИ-агент' },
  },
  npmRebuild: true, // node-pty must match the packaged Electron ABI
}

module.exports = config
