// Reeve desktop — main process.
// Hardened window (contextIsolation + sandbox, no nodeIntegration);
// all network goes through this process: settings are stored locally,
// JSON-RPC calls are proxied to `reeve serve` over HTTP.

const electron = require("electron");
const { app, BrowserWindow, ipcMain, shell, dialog } = electron;
const fs = require("fs");
const os = require("os");
const path = require("path");
const { Readable } = require("stream");

// Real shell in the terminal panel. node-pty is a native module rebuilt
// against the Electron ABI (see postinstall in package.json).
let pty = null;
try {
  pty = require("node-pty");
} catch {
  pty = null; // the terminal tab degrades to an honest message in the UI
}

// NVIDIA/VAAPI machines fail to decode the brand-mark video in hardware
// ("Unsupported pixel format" in the log) — decode it in software instead.
// The UI is light, so this costs nothing noticeable.
app.disableHardwareAcceleration();
// Renderer files are cached aggressively over file:// — a normal
// reload would serve a stale app.js after edits. Dev sanity beats
// micro-performance here.
app.commandLine.appendSwitch("disable-http-cache");

// Dev mode: REEVE_DEV=1 opens DevTools detached and marks the title.
const DEV = process.env.REEVE_DEV === "1";

// One instance at a time: a second launch just focuses the existing window.
// Besides UX, this keeps Local Storage single-writer (two instances would
// read different panel/settings state). A crashed previous run may leave
// a lock owned by a zombie — clear it first (see the helper below).
recoverStaleSingletonLock();
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    const win = BrowserWindow.getAllWindows()[0];
    if (!win) return;
    if (win.isMinimized()) win.restore();
    win.focus();
  });
}

const DEFAULT_SETTINGS = {
  serverUrl: "http://127.0.0.1:8765/rpc",
  token: "",
};

function settingsPath() {
  return path.join(app.getPath("userData"), "settings.json");
}

function loadSettings() {
  try {
    const raw = JSON.parse(fs.readFileSync(settingsPath(), "utf-8"));
    return { ...DEFAULT_SETTINGS, ...raw };
  } catch {
    return { ...DEFAULT_SETTINGS };
  }
}

function saveSettings(settings) {
  fs.mkdirSync(path.dirname(settingsPath()), { recursive: true });
  fs.writeFileSync(settingsPath(), JSON.stringify(settings, null, 2) + "\n", "utf-8");
}

let rpcId = 0;

async function rpcCall(method, params) {
  const { serverUrl, token } = loadSettings();
  if (!serverUrl) {
    throw new Error("Не задан адрес сервера — откройте Настройки");
  }
  rpcId += 1;
  const headers = { "Content-Type": "application/json" };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  let response;
  try {
    response = await fetch(serverUrl, {
      method: "POST",
      headers,
      body: JSON.stringify({ jsonrpc: "2.0", id: rpcId, method, params: params || {} }),
    });
  } catch {
    throw new Error("Сервер недоступен — запустите `reeve serve` и проверьте адрес");
  }
  if (response.status === 401) {
    throw new Error("Требуется токен — укажите его в Настройках");
  }
  if (response.status === 404) {
    throw new Error("Сервер отвечает, но путь не /rpc — проверьте адрес");
  }
  const payload = await response.json();
  if (payload.error) {
    throw new Error(payload.error.message || "Ошибка сервера");
  }
  return payload.result;
}

ipcMain.handle("settings:get", () => loadSettings());

ipcMain.handle("settings:save", (_event, patch) => {
  saveSettings({ ...loadSettings(), ...patch });
  return loadSettings();
});

ipcMain.handle("window:control", (_event, action) => {
  const win = BrowserWindow.getAllWindows()[0];
  if (!win) return;
  if (action === "minimize") win.minimize();
  else if (action === "maximize") {
    if (win.isMaximized()) win.unmaximize();
    else win.maximize();
  } else if (action === "close") win.close();
});

ipcMain.handle("rpc:call", async (_event, method, params) => {
  const started = Date.now();
  try {
    const result = await rpcCall(method, params);
    console.log(`[rpc] ${method}: ${Date.now() - started}ms ok`);
    if (method === "chat.poll") {
      console.log(`[poll] статус=${result.status} мыслей=${(result.reasoning_parts || []).length} текст=${(result.text || "").length} событий=${(result.events || []).length}`);
    }
    return { ok: true, result };
  } catch (error) {
    console.log(`[rpc] ${method}: ${Date.now() - started}ms ОШИБКА ${error.message}`);
    return { ok: false, error: String(error.message || error) };
  }
});

ipcMain.handle("shell:openPath", (_event, path) => shell.openPath(String(path)));

// ------------------------------------------------ desktop liveness (batch 7)

// Window state: size+position+maximized survive restarts, with guards
// against unreachable off-screen restores (monitor unplug) and garbage.
function windowStatePath() {
  return path.join(app.getPath("userData"), "window-state.json");
}

function matchingWorkArea(bounds) {
  const { screen } = electron;
  for (const display of screen.getAllDisplays()) {
    const area = display.workArea;
    const overlapX = Math.min(bounds.x + bounds.width, area.x + area.width) - Math.max(bounds.x, area.x);
    const overlapY = Math.min(bounds.y + bounds.height, area.y + area.height) - Math.max(bounds.y, area.y);
    // 48 px visible on both axes: the window is reachable by the owner.
    if (overlapX >= 48 && overlapY >= 48) return area;
  }
  return null;
}

function restoreWindowBounds(win) {
  try {
    const saved = JSON.parse(fs.readFileSync(windowStatePath(), "utf-8"));
    if (!saved || typeof saved.x !== "number" || typeof saved.width !== "number") return;
    const area = matchingWorkArea(saved);
    if (!area) return; // monitor went away — keep the sane default
    const x = Math.min(Math.max(saved.x, area.x), area.x + area.width - saved.width);
    const y = Math.min(Math.max(saved.y, area.y), area.y + area.height - saved.height);
    win.setBounds({ x, y, width: saved.width, height: saved.height });
    if (saved.maximized) win.maximize();
  } catch {
    /* first run or a broken file — defaults are fine */
  }
  let flushTimer = null;
  const save = () => {
    clearTimeout(flushTimer);
    flushTimer = setTimeout(() => {
      if (win.isDestroyed() || win.isMinimized()) return;
      const bounds = win.getBounds(); // fullscreen bounds are never saved
      try {
        fs.writeFileSync(windowStatePath(), JSON.stringify({
          ...bounds,
          maximized: win.isMaximized(),
        }));
        console.log(`[winstate] saved → ${windowStatePath()}`);
      } catch (error) {
        console.log(`[winstate] save failed: ${error.message}`);
      }
    }, 400);
  };
  // move/resize (not the win/mac-only moved/resized — Linux never fires those)
  win.on("move", save);
  win.on("resize", save);
  win.on("close", () => clearTimeout(flushTimer) || save());
}

// Native notifications with click-to-focus: «ход завершён» and «ждёт
// подтверждение» reach the owner away from the desk.
function notify(title, body, { sessionId } = {}) {
  if (!electron.Notification || !electron.Notification.isSupported()) return;
  try {
    const toast = new electron.Notification({ title, body, icon: path.join(__dirname, "icon.png") });
    toast.on("click", () => {
      const win = BrowserWindow.getAllWindows()[0];
      if (win) {
        if (win.isMinimized()) win.restore();
        win.show();
        win.focus();
      }
      if (sessionId) win?.webContents.send("focus-session", sessionId);
    });
    toast.show();
  } catch { /* notification failures must never break a turn */ }
}

ipcMain.handle("notify", (_event, { title, body, sessionId }) => {
  notify(String(title || "Reeve"), String(body || ""), { sessionId });
  return true;
});

// Stream-aware throttling dial: Chromium's background throttling eats the
// poll timers of a hidden window exactly while a turn is streaming. Turn
// throttling off for the visible window while a turn is in flight,
// restore it 5 s after the last one ends.
let throttleTimer = null;
ipcMain.handle("turn:active", (_event, active) => {
  const win = BrowserWindow.getAllWindows()[0];
  if (!win) return false;
  clearTimeout(throttleTimer);
  if (active) {
    if (!win.isMinimized()) win.webContents.setBackgroundThrottling(false);
    return true;
  }
  throttleTimer = setTimeout(() => {
    if (!win.isDestroyed()) win.webContents.setBackgroundThrottling(true);
  }, 5000);
  return true;
});

// Stale single-instance recovery: a crashed run leaves a SingletonLock
// whose owner may be a zombie. Parse host-pid, check /proc/<pid>/stat
// (never kill(pid,0): zombies report alive), remove only provably dead
// owners on this machine.
function recoverStaleSingletonLock() {
  try {
    const lockPath = path.join(app.getPath("userData"), "SingletonLock");
    const target = fs.readlinkSync(lockPath); // "<hostname>-<pid>"
    const match = target.match(/^(.*)-(\d+)$/);
    if (!match) return;
    const [, host, pidRaw] = match;
    const pid = Number.parseInt(pidRaw, 10);
    if (!Number.isFinite(pid)) return;
    const hostname = os.hostname();
    if (host !== hostname) return; // another machine's lock — hands off
    let alive = true;
    try {
      const stat = fs.readFileSync(`/proc/${pid}/stat`);
      const after = stat.toString().split(")").pop().split(" ");
      alive = after[0] !== "Z"; // state field: Z = zombie = dead
    } catch {
      alive = false; // no such process
    }
    if (!alive) {
      fs.unlinkSync(lockPath);
      console.log("[lock] stale SingletonLock removed (dead owner)");
    }
  } catch {
    /* no lock file — nothing to recover */
  }
}

// URL of a file on the local server for the preview webview (pdf).
// A webview cannot set headers, so the token rides in the query string —
// the endpoint is localhost-only and the path stays workdir-confined.
ipcMain.handle("file:url", (_event, workdir, path) => {
  const { serverUrl, token } = loadSettings();
  let origin;
  try {
    origin = new URL(serverUrl).origin;
  } catch {
    throw new Error("Не задан адрес сервера — откройте Настройки");
  }
  const params = new URLSearchParams({ workdir: String(workdir || ""), path: String(path || "") });
  if (token) params.set("token", token);
  return `${origin}/file?${params.toString()}`;
});

// /img в композере: владелец сам назвал путь — читаем его и отдаём data-URL.
// Те же пределы, что у кнопки «Картинка»: формат по магии байт, 5 МБ сверху.
const IMAGE_MAGIC = [
  { prefix: Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), type: "image/png" },
  { prefix: Buffer.from([0xff, 0xd8, 0xff]), type: "image/jpeg" },
  { prefix: Buffer.from("GIF87a"), type: "image/gif" },
  { prefix: Buffer.from("GIF89a"), type: "image/gif" },
  { prefix: Buffer.from("RIFF"), type: "" }, // WEBP: RIFF-бокс, тип проверяем отдельно
];
ipcMain.handle("img:read", (_event, rawPath) => {
  const filePath = String(rawPath || "").trim().replace(/^["']|["']$/g, "");
  if (!filePath) {
    return { ok: false, error: "Укажите путь к картинке после /img" };
  }
  let raw;
  try {
    raw = fs.readFileSync(
      path.resolve(filePath.replace(/^~(?=$|\/|\\)/, os.homedir() + "/")),
    );
  } catch (error) {
    return { ok: false, error: `Файл не прочитан: ${error.message}` };
  }
  if (raw.length > 5 * 1024 * 1024) {
    return { ok: false, error: `Картинка ${Math.round(raw.length / 1024)} КБ превышает лимит 5 МБ` };
  }
  const hit = IMAGE_MAGIC.find((m) => raw.subarray(0, m.prefix.length).equals(m.prefix));
  if (!hit) {
    return { ok: false, error: "Не похоже на изображение (png/jpeg/webp/gif ждутся)" };
  }
  let mediaType = hit.type;
  if (!mediaType) {
    // RIFF-бокс: WEBP живёт в байтах 8–12.
    if (raw.subarray(8, 12).toString() !== "WEBP") {
      return { ok: false, error: "Не похоже на изображение (RIFF, но не WEBP)" };
    }
    mediaType = "image/webp";
  }
  return { ok: true, dataUrl: `data:${mediaType};base64,${raw.toString("base64")}` };
});

// ───────────────────────────────────────────── terminal panel (node-pty)
// One pty per terminal tab; data flows to the renderer via webContents.send.
const ptys = new Map();
let ptySeq = 0;

ipcMain.handle("pty:create", (_event, { cwd, cols, rows }) => {
  if (!pty) {
    return { ok: false, error: "node-pty не собран — терминал недоступен" };
  }
  ptySeq += 1;
  const id = `pty-${ptySeq}`;
  const term = pty.spawn("bash", ["--login"], {
    name: "xterm-256color",
    cols: Number(cols) || 80,
    rows: Number(rows) || 24,
    cwd: String(cwd || process.env.HOME),
    env: { ...process.env, TERM: "xterm-256color" },
  });
  const win = BrowserWindow.getAllWindows()[0];
  term.onData((data) => {
    if (win && !win.isDestroyed()) win.webContents.send("pty:data", { id, data });
  });
  term.onExit(({ exitCode }) => {
    ptys.delete(id);
    if (win && !win.isDestroyed()) win.webContents.send("pty:exit", { id, exitCode });
  });
  ptys.set(id, term);
  return { ok: true, id };
});

ipcMain.handle("pty:write", (_event, { id, data }) => {
  ptys.get(String(id))?.write(String(data));
});

ipcMain.handle("pty:resize", (_event, { id, cols, rows }) => {
  ptys.get(String(id))?.resize(Number(cols) || 80, Number(rows) || 24);
});

ipcMain.handle("pty:kill", (_event, { id }) => {
  const term = ptys.get(String(id));
  if (term) {
    term.kill();
    ptys.delete(String(id));
  }
});

ipcMain.handle("dialog:pickFolder", async () => {
  const win = BrowserWindow.getAllWindows()[0];
  const result = await dialog.showOpenDialog(win, {
    properties: ["openDirectory"],
    buttonLabel: "Выбрать папку",
  });
  return result.canceled || !result.filePaths.length ? null : result.filePaths[0];
});

ipcMain.handle("shell:openExternal", (_event, url) => {
  // Only the project's own tracker — the renderer must not open arbitrary URLs.
  if (!/^https:\/\/github\.com\/CosmicCoder-sudo\/reeve/.test(String(url))) {
    throw new Error("Открывать снаружи можно только ссылки на репозиторий");
  }
  return shell.openExternal(String(url));
});

ipcMain.handle("cloud:openPairPage", async (_event, rawUrl) => {
  // The reeve-cloud login page: the URL must match the platform the
  // engine itself reports (cloud.status) — the renderer cannot point the
  // default browser anywhere else.
  const url = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!/^https?:\/\//i.test(url)) {
    throw new Error("Некорректный адрес платформы");
  }
  const status = await rpcCall("cloud.status");
  const known = String(status.cloudUrl || "").trim().replace(/\/+$/, "");
  if (!known || url.toLowerCase() !== known.toLowerCase()) {
    throw new Error("Открывать можно только страницу входа платформы Рив Облако");
  }
  return shell.openExternal(`${url}/pair`);
});

ipcMain.handle("shell:openUrl", (_event, url) => {
  // Browser pane «open in default browser»: http(s) pages the owner has
  // already navigated to in the panel; other schemes stay locked out.
  if (!/^https?:\/\//i.test(String(url))) {
    throw new Error("Открывать снаружи можно только http(s)-ссылку");
  }
  return shell.openExternal(String(url));
});

ipcMain.handle("file:saveBlob", async (_event, { data, defaultName, filters }) => {
  // Save-as dialog for browser exports (PNG snapshot, PDF print-out).
  const win = BrowserWindow.getAllWindows()[0];
  const result = await dialog.showSaveDialog(win, {
    buttonLabel: "Сохранить",
    defaultPath: String(defaultName || "export"),
    filters: Array.isArray(filters) ? filters : [],
  });
  if (result.canceled || !result.filePath) return null;
  await fs.promises.writeFile(result.filePath, Buffer.from(data));
  return result.filePath;
});

// ─────────────────────────────────── updates: notice, reminders, installer
// The builds ship unsigned, so a self-update feed (electron-updater) is out
// of reach — a downloaded-but-unsigned macOS update refuses to relaunch.
// Instead: poll the GitHub Releases API, pop an in-app notice when a newer
// version exists, re-notice every 12 hours until the user actually updates,
// and download the installer for this OS/arch into ~/Downloads (opening it
// is the user's one click — the OS installer does the rest).

const UPDATE_API = process.env.REEVE_UPDATE_API
  || "https://api.github.com/repos/CosmicCoder-sudo/reeve/releases/latest";
// The override exists to point the check at a local fake release server in
// dev; with it set, download-host validation relaxes to that origin too.
const UPDATE_DEV = Boolean(process.env.REEVE_UPDATE_API);
const FIRST_CHECK_DELAY = 10 * 1000;
const CHECK_INTERVAL = 60 * 60 * 1000; // hourly poll — well under the API rate limit
const REMIND_INTERVAL = 12 * 60 * 60 * 1000; // the reminder cadence: every 12 hours

let updateReady = false; // pushes before did-finish-load die silently — wait for it
let updateChecking = false;
let updateDownloading = false;

function updateStatePath() {
  return path.join(app.getPath("userData"), "update-state.json");
}

function loadUpdateState() {
  try {
    return JSON.parse(fs.readFileSync(updateStatePath(), "utf-8"));
  } catch {
    return {};
  }
}

function saveUpdateState(state) {
  fs.mkdirSync(path.dirname(updateStatePath()), { recursive: true });
  fs.writeFileSync(updateStatePath(), JSON.stringify(state, null, 2) + "\n", "utf-8");
}

// Numeric dotted comparison ("v0.6.2" vs "0.10.0") — no semver dep for this.
function compareVersions(a, b) {
  const parse = (v) => String(v).replace(/^v/i, "").split(".").map((n) => Number.parseInt(n, 10) || 0);
  const [pa, pb] = [parse(a), parse(b)];
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const diff = (pa[i] || 0) - (pb[i] || 0);
    if (diff) return diff > 0 ? 1 : -1;
  }
  return 0;
}

async function checkForUpdate() {
  try {
    const response = await fetch(UPDATE_API, {
      headers: {
        Accept: "application/vnd.github+json",
        "User-Agent": `reeve-desktop/${app.getVersion()}`,
      },
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const release = await response.json();
    const version = String(release.tag_name || "").replace(/^v/i, "");
    if (!version) throw new Error("release without a tag");
    return {
      version,
      url: String(release.html_url || "https://github.com/CosmicCoder-sudo/reeve/releases/latest"),
      assets: Array.isArray(release.assets) ? release.assets : [],
    };
  } catch (error) {
    // Offline / rate-limited is a normal state — the UI stays silent.
    console.log(`[update] check failed: ${error.message}`);
    return null;
  }
}

// The release assets follow the artifactName templates in
// electron-builder.config.cjs; match the one for this platform+arch.
// Nothing matching → null, the UI falls back to the release page.
function pickInstallerAsset(assets, version) {
  let wanted;
  if (process.platform === "win32") {
    wanted = `Reeve-Setup-${version}.exe`;
  } else if (process.platform === "darwin") {
    wanted = `Reeve-${version}-mac-${process.arch === "arm64" ? "arm64" : "x64"}.dmg`;
  } else {
    wanted = `Reeve-${version}-${process.arch === "arm64" ? "arm64" : "x86_64"}.AppImage`;
  }
  const hit = assets.find(
    (a) => a && a.name === wanted && typeof a.browser_download_url === "string",
  );
  return hit ? { name: hit.name, url: hit.browser_download_url } : null;
}

// Release downloads come from the GitHub releases CDN; only URLs under the
// project's own releases/download path are ever opened or saved.
function assetUrlAllowed(url) {
  try {
    const parsed = new URL(String(url));
    if (UPDATE_DEV) return parsed.protocol === "http:" || parsed.protocol === "https:";
    return parsed.protocol === "https:"
      && parsed.host === "github.com"
      && parsed.pathname.startsWith("/CosmicCoder-sudo/reeve/releases/download/");
  } catch {
    return false;
  }
}

// Is a reminder owed for this release? First sighting → always; afterwards
// only when 12 hours have passed since the last one (state survives
// restarts, so a relaunch inside the window does not nag again).
function updateDue(info, state) {
  if (compareVersions(info.version, app.getVersion()) <= 0) return false;
  if (state.remindedVersion !== info.version) return true;
  return Date.now() - Number(state.lastRemindedAt || 0) >= REMIND_INTERVAL;
}

function pushReminder(info) {
  const win = BrowserWindow.getAllWindows()[0];
  if (!win || win.isDestroyed() || !updateReady) return;
  const state = loadUpdateState();
  if (!updateDue(info, state)) return;
  state.remindedVersion = info.version;
  state.lastRemindedAt = Date.now();
  saveUpdateState(state);
  win.webContents.send("update:available", {
    version: info.version,
    currentVersion: app.getVersion(),
    url: info.url,
  });
}

async function checkAndRemind() {
  if (updateChecking) return;
  updateChecking = true;
  try {
    const info = await checkForUpdate();
    if (!info) return;
    const state = loadUpdateState();
    state.lastCheckAt = Date.now();
    state.latestVersion = info.version;
    state.releaseUrl = info.url;
    saveUpdateState(state);
    pushReminder(info);
  } finally {
    updateChecking = false;
  }
}

// Stream the asset into ~/Downloads (a `.part` file renamed on success),
// reporting progress to the renderer; then hand the installer to the OS.
async function downloadInstaller(asset) {
  if (updateDownloading) return { status: "busy" };
  const target = path.join(app.getPath("downloads"), asset.name);
  const partial = `${target}.part`;
  updateDownloading = true;
  const win = BrowserWindow.getAllWindows()[0];
  let lastSent = 0;
  try {
    const response = await fetch(asset.url);
    if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
    const total = Number(response.headers.get("content-length")) || 0;
    let received = 0;
    await new Promise((resolve, reject) => {
      const out = fs.createWriteStream(partial);
      const body = Readable.fromWeb(response.body);
      body.on("data", (chunk) => {
        received += chunk.length;
        const now = Date.now();
        if (now - lastSent < 250) return; // progress IPC throttle
        lastSent = now;
        if (win && !win.isDestroyed()) {
          win.webContents.send("update:download-progress", {
            percent: total ? Math.round((received / total) * 100) : null,
            received,
            total,
          });
        }
      });
      body.pipe(out);
      out.on("finish", resolve);
      out.on("error", reject);
      body.on("error", reject);
    });
    fs.renameSync(partial, target);
    if (process.platform === "linux") shell.showItemInFolder(target);
    else shell.openPath(target);
    console.log(`[update] installer saved → ${target}`);
    return { status: "done", path: target };
  } catch (error) {
    console.log(`[update] download failed: ${error.message}`);
    try { fs.unlinkSync(partial); } catch { /* nothing to clean */ }
    return { status: "error", message: error.message };
  } finally {
    updateDownloading = false;
  }
}

ipcMain.handle("update:getState", () => {
  const state = loadUpdateState();
  return {
    appVersion: app.getVersion(),
    latest: state.latestVersion
      ? { version: state.latestVersion, url: state.releaseUrl }
      : null,
    checkAt: state.lastCheckAt || null,
  };
});

// Manual check from the menu: the result is shown to whoever asked, so the
// reminder stamps here too — the scheduler must not re-pop right after.
ipcMain.handle("update:checkNow", async () => {
  const info = await checkForUpdate();
  if (!info) return { status: "error" };
  if (compareVersions(info.version, app.getVersion()) <= 0) return { status: "latest" };
  const state = loadUpdateState();
  state.lastCheckAt = Date.now();
  state.latestVersion = info.version;
  state.releaseUrl = info.url;
  state.remindedVersion = info.version;
  state.lastRemindedAt = Date.now();
  saveUpdateState(state);
  return { status: "available", version: info.version, url: info.url, currentVersion: app.getVersion() };
});

ipcMain.handle("update:download", async () => {
  const info = await checkForUpdate();
  if (!info) return { status: "error", message: "release check failed" };
  const asset = pickInstallerAsset(info.assets, info.version);
  if (!asset) return { status: "noasset", url: info.url };
  if (!assetUrlAllowed(asset.url)) return { status: "error", message: "asset url rejected" };
  return downloadInstaller(asset);
});

function createWindow() {
  // Frameless: the renderer topbar acts as the title bar (drag region
  // + window buttons wired through `window:control`), per the design.
  const win = new BrowserWindow({
    width: 1080,
    height: 740,
    minWidth: 760,
    minHeight: 520,
    frame: false,
    backgroundColor: "#161616",
    title: DEV ? "Reeve (dev)" : "Reeve",
    icon: path.join(__dirname, "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      // <webview> hosts the browser tab and file previews (pdf).
      webviewTag: true,
    },
  });
  restoreWindowBounds(win);
  // Renderer files are loaded over file://, and BOTH caches in userData can
  // serve a STALE app.js after the files change (observed live: patched
  // renderer code ignored across relaunches — the HTTP disk cache AND the
  // V8 code cache each hold their own stale copy). Clear both before every
  // load — startup cost is milliseconds.
  const session = win.webContents.session;
  Promise.all([session.clearCache(), session.clearCodeCaches({})]).then(() => {
    win.loadFile(path.join(__dirname, "renderer", "index.html"));
    if (DEV) win.webContents.openDevTools({ mode: "detach" });
  });
  // Renderer console (errors included) lands in the app log — otherwise a
  // failed renderer script fails silently outside devtools.
  win.webContents.on("console-message", (_event, level, message, line, source) => {
    if (level >= 2) console.log(`[renderer] ${source}:${line} ${message}`);
  });
  // After a (re)load the update notice is owed again — a check that ran
  // before this point could not deliver its push. The 12-hour stamp keeps
  // the rule: a reload inside the window stays quiet.
  win.webContents.on("did-finish-load", () => {
    updateReady = true;
    const state = loadUpdateState();
    if (state.latestVersion) {
      pushReminder({ version: state.latestVersion, url: state.releaseUrl });
    }
  });
  // All shells die with the window — no orphan ptys after a quit.
  win.on("closed", () => {
    for (const term of ptys.values()) term.kill();
    ptys.clear();
  });
  // Dev convenience (the app ships no menu): Ctrl+R reloads the renderer
  // so renderer edits apply without restarting the whole app. The server
  // (`reeve serve`) still needs its own restart.
  win.webContents.on("before-input-event", (event, input) => {
    if (input.type === "keyDown" && input.control && input.key.toLowerCase() === "r") {
      win.webContents.reload();
    }
  });
}

app.whenReady().then(() => {
  if (!gotLock) return; // the first instance is taking over
  createWindow();
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
  // Update cadence: first check shortly after the start (never blocking
  // it), then hourly — the 12-hour reminder rule lives in pushReminder.
  setTimeout(checkAndRemind, FIRST_CHECK_DELAY);
  setInterval(checkAndRemind, CHECK_INTERVAL);
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
