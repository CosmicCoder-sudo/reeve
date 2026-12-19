// Reeve desktop — main process.
// Hardened window (contextIsolation + sandbox, no nodeIntegration);
// all network goes through this process: settings are stored locally,
// JSON-RPC calls are proxied to `reeve serve` over HTTP.

const { app, BrowserWindow, ipcMain, shell, dialog } = require("electron");
const fs = require("fs");
const path = require("path");

// NVIDIA/VAAPI machines fail to decode the brand-mark video in hardware
// ("Unsupported pixel format" in the log) — decode it in software instead.
// The UI is light, so this costs nothing noticeable.
app.disableHardwareAcceleration();
// Renderer files are cached aggressively over file:// — a normal
// reload would serve a stale app.js after edits. Dev sanity beats
// micro-performance here.
app.commandLine.appendSwitch("disable-http-cache");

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
    return { ok: true, result };
  } catch (error) {
    console.log(`[rpc] ${method}: ${Date.now() - started}ms ОШИБКА ${error.message}`);
    return { ok: false, error: String(error.message || error) };
  }
});

ipcMain.handle("shell:openPath", (_event, path) => shell.openPath(String(path)));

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
    title: "Reeve",
    icon: path.join(__dirname, "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });
  win.loadFile(path.join(__dirname, "renderer", "index.html"));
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
  createWindow();
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
