// Bridge between the sandboxed renderer and the main process.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("reeve", {
  getSettings: () => ipcRenderer.invoke("settings:get"),
  saveSettings: (patch) => ipcRenderer.invoke("settings:save", patch),
  rpc: (method, params) => ipcRenderer.invoke("rpc:call", method, params),
  windowControl: (action) => ipcRenderer.invoke("window:control", action),
  openPath: (path) => ipcRenderer.invoke("shell:openPath", path),
  openExternal: (url) => ipcRenderer.invoke("shell:openExternal", url),
  pickFolder: () => ipcRenderer.invoke("dialog:pickFolder"),
});
