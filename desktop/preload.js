// Bridge between the sandboxed renderer and the main process.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("reeve", {
  getSettings: () => ipcRenderer.invoke("settings:get"),
  saveSettings: (patch) => ipcRenderer.invoke("settings:save", patch),
  rpc: (method, params) => ipcRenderer.invoke("rpc:call", method, params),
  windowControl: (action) => ipcRenderer.invoke("window:control", action),
  openPath: (path) => ipcRenderer.invoke("shell:openPath", path),
  openExternal: (url) => ipcRenderer.invoke("shell:openExternal", url),
  // reeve-cloud login page: the main process verifies the URL against
  // the engine's cloud.status before touching the default browser.
  openCloudPair: (url) => ipcRenderer.invoke("cloud:openPairPage", url),
  // Browser pane: open the current page in the default browser and
  // save exports (PNG snapshot, PDF print-out) via a native dialog.
  openUrl: (url) => ipcRenderer.invoke("shell:openUrl", url),
  saveBlob: (payload) => ipcRenderer.invoke("file:saveBlob", payload),
  pickFolder: () => ipcRenderer.invoke("dialog:pickFolder"),
  fileUrl: (workdir, path) => ipcRenderer.invoke("file:url", workdir, path),
  // /img в композере: путь от владельца → data-URL (читает главный процесс).
  readImage: (path) => ipcRenderer.invoke("img:read", path),
  // Terminal panel: a pty lives in the main process, data streams back
  // as events (subscribe with ptyData(handler) — returns an unsubscribe fn).
  ptyCreate: (opts) => ipcRenderer.invoke("pty:create", opts),
  ptyWrite: (id, data) => ipcRenderer.invoke("pty:write", { id, data }),
  ptyResize: (id, cols, rows) => ipcRenderer.invoke("pty:resize", { id, cols, rows }),
  ptyKill: (id) => ipcRenderer.invoke("pty:kill", { id }),
  ptyData: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on("pty:data", listener);
    return () => ipcRenderer.removeListener("pty:data", listener);
  },
  ptyExit: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on("pty:exit", listener);
    return () => ipcRenderer.removeListener("pty:exit", listener);
  },
  // Liveness: native toasts with click-to-focus, and the throttle dial
  // (background throttling off while a turn streams).
  notify: (payload) => ipcRenderer.invoke("notify", payload),
  turnActive: (active) => ipcRenderer.invoke("turn:active", active),
  onFocusSession: (handler) => {
    const listener = (_event, sessionId) => handler(sessionId);
    ipcRenderer.on("focus-session", listener);
    return () => ipcRenderer.removeListener("focus-session", listener);
  },
  // Updates: the check runs in the main process (renderer CSP forbids
  // fetch) — state for the menu line, a manual check, the installer
  // download, and the push events for the notice + download progress.
  updatesState: () => ipcRenderer.invoke("update:getState"),
  updatesCheck: () => ipcRenderer.invoke("update:checkNow"),
  updatesDownload: () => ipcRenderer.invoke("update:download"),
  onUpdateAvailable: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on("update:available", listener);
    return () => ipcRenderer.removeListener("update:available", listener);
  },
  onUpdateProgress: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on("update:download-progress", listener);
    return () => ipcRenderer.removeListener("update:download-progress", listener);
  },
});
