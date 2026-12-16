const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktop', {
  apiBase: () => ipcRenderer.invoke('api-base'),
  pickFolder: () => ipcRenderer.invoke('pick-folder'),
  pickFiles: () => ipcRenderer.invoke('pick-files'),
  applyWindowSettings: () => ipcRenderer.invoke('apply-window-settings'),
  setCompact: (on) => ipcRenderer.invoke('set-compact', on),
  openPath: (p) => ipcRenderer.invoke('open-path', p),
  onCompact: (cb) => ipcRenderer.on('compact', (_e, on) => cb(on)),
  onTaskbarKept: (cb) => ipcRenderer.on('taskbar-kept', () => cb()),
  onHotkeyError: (cb) => ipcRenderer.on('hotkey-error', (_e, keys) => cb(keys)),
});
