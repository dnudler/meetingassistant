// Proceso principal de Electron: arranca el backend Python, crea la ventana y registra atajos globales.
const { app, BrowserWindow, globalShortcut, ipcMain, dialog, shell } = require('electron');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');

const PORT = Number(process.env.MA_PORT || 8765);
const API = `http://127.0.0.1:${PORT}`;
const BACKEND_DIR = path.resolve(__dirname, '..', 'backend');

let win = null;
let backend = null;
let compact = false;
let normalBounds = null;

function log(...args) {
  console.log('[main]', ...args);
}

// ------------------------------------------------------------------ backend
function pythonPath() {
  const venv = path.join(BACKEND_DIR, '.venv', 'Scripts', 'python.exe');
  return fs.existsSync(venv) ? venv : 'python';
}

async function backendAlive() {
  try {
    const r = await fetch(`${API}/api/health`);
    return r.ok;
  } catch {
    return false;
  }
}

async function startBackend() {
  if (await backendAlive()) {
    log('Backend ya está corriendo');
    return;
  }
  const logFile = path.join(app.getPath('userData'), 'backend.log');
  const out = fs.openSync(logFile, 'a');
  backend = spawn(pythonPath(), ['run.py', '--port', String(PORT)], {
    cwd: BACKEND_DIR,
    stdio: ['ignore', out, out],
    windowsHide: true,
    env: { ...process.env, PYTHONUTF8: '1', PYTHONUNBUFFERED: '1' },
  });
  backend.on('exit', (code) => log('Backend terminó con código', code));
  for (let i = 0; i < 120; i++) {
    if (await backendAlive()) return;
    await new Promise((r) => setTimeout(r, 500));
  }
  dialog.showErrorBox('Meeting Assistant', `No se pudo iniciar el backend. Revisá ${logFile}`);
}

async function api(method, route, body) {
  const r = await fetch(`${API}${route}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  return r.json();
}

// ------------------------------------------------------------------- window
async function applyWindowSettings() {
  if (!win) return;
  const s = await api('GET', '/api/settings');
  // Oculta la ventana de Zoom/Teams/Meet al compartir pantalla (WDA_EXCLUDEFROMCAPTURE)
  win.setContentProtection(!!s.hide_from_screen_share);
  win.setAlwaysOnTop(!!s.always_on_top, 'screen-saver');
  win.setOpacity(Math.min(1, Math.max(0.3, Number(s.window_opacity) || 1)));
  const registered = registerHotkeys(s.hotkeys || {});
  // Sin ícono en la barra de tareas solo si el atajo para mostrar la ventana funciona;
  // si no, la ventana minimizada quedaría inaccesible.
  const canRecover = registered.has('toggle_window');
  win.setSkipTaskbar(!!s.hide_from_taskbar && canRecover);
  if (s.hide_from_taskbar && !canRecover) win.webContents.send('taskbar-kept');
}

function toggleWindow() {
  if (!win) return;
  if (!win.isVisible() || win.isMinimized()) {
    if (win.isMinimized()) win.restore();
    win.showInactive(); // no le quita el foco a Meet/Zoom
  } else {
    win.hide();
  }
}

function registerHotkeys(hotkeys) {
  globalShortcut.unregisterAll();
  const actions = {
    answer: () => api('POST', '/api/answer', {}).catch(() => {}),
    next_question: () => api('POST', '/api/next-question', {}).catch(() => {}),
    toggle_mode: () => api('POST', '/api/mode/toggle').catch(() => {}),
    toggle_window: toggleWindow,
  };
  const registered = new Set();
  const failed = [];
  for (const [name, accel] of Object.entries(hotkeys)) {
    if (!accel || !actions[name]) continue;
    try {
      if (globalShortcut.register(accel, actions[name])) registered.add(name);
      else failed.push(accel);
    } catch {
      failed.push(accel);
    }
  }
  if (failed.length && win) win.webContents.send('hotkey-error', failed);
  return registered;
}

function setCompact(on) {
  if (!win) return;
  compact = on;
  if (on) {
    normalBounds = win.getBounds();
    win.setMinimumSize(340, 300);
    win.setBounds({ ...normalBounds, width: 440, height: 640 });
  } else if (normalBounds) {
    win.setMinimumSize(900, 600);
    win.setBounds(normalBounds);
  }
  win.webContents.send('compact', on);
}

function createWindow() {
  win = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 900,
    minHeight: 600,
    title: 'Meeting Assistant',
    backgroundColor: '#11131a',
    autoHideMenuBar: true,
    show: false, // se muestra al frente cuando está lista (sin ícono en la barra sería difícil encontrarla)
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  win.once('ready-to-show', () => {
    win.show();
    win.focus();
  });
  win.webContents.on('did-finish-load', () => applyWindowSettings().catch((e) => log(e)));
  // Depuración: MA_SCREENSHOT=ruta.png guarda una captura interna (la ventana está protegida contra capturas)
  if (process.env.MA_SCREENSHOT) {
    win.webContents.on('did-finish-load', () =>
      setTimeout(async () => {
        if (process.env.MA_SCREENSHOT_JS) await win.webContents.executeJavaScript(process.env.MA_SCREENSHOT_JS);
        setTimeout(async () => {
          const img = await win.webContents.capturePage();
          fs.writeFileSync(process.env.MA_SCREENSHOT, img.toPNG());
          app.quit();
        }, 1500);
      }, 2500),
    );
  }
  win.on('closed', () => (win = null));
}

// ---------------------------------------------------------------------- ipc
ipcMain.handle('pick-folder', async () => {
  const r = await dialog.showOpenDialog(win, { properties: ['openDirectory'] });
  return r.canceled ? null : r.filePaths[0];
});
ipcMain.handle('pick-files', async () => {
  const r = await dialog.showOpenDialog(win, {
    properties: ['openFile', 'multiSelections'],
    filters: [
      { name: 'Documentos', extensions: ['pdf', 'docx', 'pptx', 'xlsx', 'xlsm', 'csv', 'txt', 'md', 'markdown'] },
      { name: 'Todos los archivos', extensions: ['*'] },
    ],
  });
  return r.canceled ? [] : r.filePaths;
});
ipcMain.handle('apply-window-settings', () => applyWindowSettings());
ipcMain.handle('set-compact', (_e, on) => setCompact(!!on));
ipcMain.handle('open-path', (_e, p) => shell.openPath(p));
ipcMain.handle('api-base', () => API);

// ---------------------------------------------------------------- lifecycle
if (process.env.MA_SCREENSHOT) app.commandLine.appendSwitch('disable-features', 'CalculateNativeWinOcclusion');
app.whenReady().then(async () => {
  await startBackend();
  createWindow();
});

app.on('will-quit', () => {
  globalShortcut.unregisterAll();
  if (backend && !backend.killed) {
    // cierre ordenado (guarda la reunión en curso) y luego forzado
    fetch(`${API}/api/meeting/stop`, { method: 'POST' }).catch(() => {});
    setTimeout(() => backend.kill(), 1500);
  }
});

app.on('window-all-closed', () => app.quit());
