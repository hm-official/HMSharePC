const { app, BrowserWindow, Menu, Tray, nativeImage, ipcMain, dialog, session, shell, Notification, safeStorage } = require('electron');
const path = require('path');
const fs = require('fs');
const os = require('os');
const http = require('http');

if (!app.requestSingleInstanceLock()) { app.quit(); }

const DEFAULT_PORT = 8080;
const SCAN_PORTS = [8080, 8081, 8082, 8083, 8084];
const startHidden = process.argv.includes('--hidden');   // started by Windows at login

let win = null, tray = null, quitting = false;
let cfg = {};
let connectedHost = '', watch = null, misses = 0;
const badPins = new Set();                               // host|pin pairs the phone already refused

const cfgFile = () => path.join(app.getPath('userData'), 'settings.json');
const loadCfg = () => { try { cfg = JSON.parse(fs.readFileSync(cfgFile(), 'utf8')); } catch { cfg = {}; } };
const saveCfg = () => { try { fs.writeFileSync(cfgFile(), JSON.stringify(cfg)); } catch {} };
const saveDir = () => cfg.saveDir || path.join(app.getPath('downloads'), 'HMShare');
const isLocal = (e) => !!(e.senderFrame && String(e.senderFrame.url).startsWith('file:'));
const langOf = () => (cfg.lang === 'bn' ? 'bn' : 'en');
const say = (en, bn) => (langOf() === 'bn' ? bn : en);

// the remembered PIN is stored encrypted with the Windows account (DPAPI) when possible
function encPin(p) {
  try { if (safeStorage.isEncryptionAvailable()) return 'e:' + safeStorage.encryptString(p).toString('base64'); } catch {}
  return 'p:' + p;
}
function decPin(v) {
  try {
    if (!v) return '';
    if (v.startsWith('e:')) return safeStorage.decryptString(Buffer.from(v.slice(2), 'base64'));
    if (v.startsWith('p:')) return v.slice(2);
  } catch {}
  return '';
}

// ---------- talking to the phone ----------

/** "192.168.0.5", "192.168.0.5:8080" or a pasted link (with ?pin=) -> { host, pin } */
function parseTarget(raw, pinIn) {
  const text = String(raw || '').trim();
  if (!text) return null;
  try {
    const u = new URL(/^https?:\/\//i.test(text) ? text : 'http://' + text);
    return { host: u.hostname + ':' + (u.port || String(DEFAULT_PORT)), pin: (pinIn || u.searchParams.get('pin') || '').trim() };
  } catch {
    return null;
  }
}

function get(host, pathName, pin, timeout) {
  return new Promise((resolve) => {
    const [h, p] = host.split(':');
    const req = http.get({ host: h, port: Number(p), path: pathName, timeout, headers: pin === undefined ? {} : { 'X-Pin': pin } }, (res) => {
      let body = '';
      res.on('data', (c) => { if (body.length < 400) body += c; });
      res.on('end', () => resolve({ status: res.statusCode, body }));
    });
    req.on('timeout', () => { req.destroy(); resolve({ status: 0, body: '' }); });
    req.on('error', () => resolve({ status: 0, body: '' }));
  });
}
/** PIN check: 200 ok, 401 wrong PIN, 429 locked, 0 nothing there. */
const probe = (host, pin) => get(host, '/api/files', pin || '', 2500);
/** Is an HM Share phone listening here? (no PIN needed, never counts as a wrong attempt) */
const hello = async (host, timeout = 700) => {
  const r = await get(host, '/api/hello', undefined, timeout);
  return r.status === 200 && r.body.includes('hmshare');
};

async function scanLan(onFound) {
  const bases = new Set();
  for (const list of Object.values(os.networkInterfaces())) {
    for (const a of list || []) {
      if (a.family === 'IPv4' && !a.internal) bases.add(a.address.split('.').slice(0, 3).join('.'));
    }
  }
  const jobs = [];
  for (const b of bases) for (let i = 1; i < 255; i++) for (const p of SCAN_PORTS) jobs.push(`${b}.${i}:${p}`);
  const found = [];
  let next = 0;
  async function worker() {
    while (next < jobs.length) {
      const host = jobs[next++];
      if (await hello(host, 600)) { found.push(host); if (onFound) onFound(host); }
    }
  }
  await Promise.all(Array.from({ length: 220 }, worker));
  return found;
}

// ---------- connecting ----------

function notify(body) {
  if (!Notification.isSupported()) return;
  const n = new Notification({ title: 'HM Share', body });
  n.on('click', showWin);
  n.show();
}

function stopWatch() { if (watch) clearInterval(watch); watch = null; connectedHost = ''; misses = 0; }
function startWatch() {
  if (watch) clearInterval(watch);
  misses = 0;
  // if the phone stops sharing, go back to "waiting for your phone" instead of a dead page
  watch = setInterval(async () => {
    if (!connectedHost) return;
    if (await hello(connectedHost, 1500)) { misses = 0; return; }
    if (++misses >= 3) { showConnect('lost'); }
  }, 6000);
}

function openPhone(host, pin) {
  connectedHost = host;
  win.loadURL(`http://${host}/?pin=${encodeURIComponent(pin)}&lang=${langOf()}`);
  startWatch();
  if (!win.isVisible()) notify(say('Phone connected. Click to open.', 'ফোন যুক্ত হয়েছে। খুলতে ক্লিক করুন।'));
}

async function tryConnect(host, pin, remember) {
  const r = await probe(host, pin);
  if (r.status === 200) {
    cfg.last = { host };
    if (remember) cfg.saved = { host, pin: encPin(pin) };
    saveCfg();
    badPins.clear();
    openPhone(host, pin);
    return { ok: true };
  }
  if (r.status === 401) { badPins.add(host + '|' + pin); return { ok: false, error: 'pin', host }; }
  if (r.status === 429) return { ok: false, error: 'locked', host };
  return { ok: false, error: 'unreachable', host };
}

/** Reconnect to the remembered phone: same address first, otherwise look for it on the network. */
async function autoConnect() {
  const s = cfg.saved;
  const pin = s ? decPin(s.pin) : '';
  if (!s || !s.host || !pin) return { ok: false, error: 'nosaved' };
  const hosts = (await hello(s.host)) ? [s.host] : await scanLan();
  if (!hosts.length) return { ok: false, error: 'unreachable' };
  for (const h of hosts) {
    if (badPins.has(h + '|' + pin)) return { ok: false, error: 'pin', host: h };   // do not keep hammering a stale PIN
    const r = await tryConnect(h, pin, true);
    if (r.ok || r.error === 'pin' || r.error === 'locked') return r;
  }
  return { ok: false, error: 'unreachable' };
}

// ---------- window, tray, menu ----------

function showConnect(err) {
  stopWatch();
  if (!win) return;
  win.loadFile(path.join(__dirname, 'connect.html'), { query: err ? { err } : {} });
}

function showWin() {
  if (!win) createWindow();
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function createWindow() {
  win = new BrowserWindow({
    width: 1120, height: 780, minWidth: 780, minHeight: 560,
    show: !startHidden,
    title: 'HM Share',
    icon: path.join(__dirname, 'build', 'icon.png'),
    backgroundColor: '#f4f7fb',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true,
      backgroundThrottling: false
    }
  });
  win.webContents.on('will-navigate', (e, url) => {
    if (url.startsWith('hmchange:')) { e.preventDefault(); showConnect(); }
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('did-fail-load', (_e, code, _d, url, isMain) => {
    if (isMain && code !== -3 && /^https?:/i.test(url)) showConnect('lost');
  });
  win.webContents.on('did-finish-load', () => {
    if (!/^https?:/i.test(win.webContents.getURL())) return;
    win.webContents.insertCSS(
      '#hm-change{position:fixed;right:14px;bottom:14px;z-index:60;width:42px;height:42px;border-radius:50%;display:grid;place-items:center;' +
      'background:#3b82f6;color:#fff;text-decoration:none;font-size:20px;box-shadow:0 6px 16px #1d4ed880;opacity:.88}' +
      '#hm-change:hover{opacity:1}@media(max-width:860px){#hm-change{bottom:96px}}'
    );
    win.webContents.executeJavaScript(
      "if(!document.getElementById('hm-change')){var a=document.createElement('a');a.id='hm-change';a.href='hmchange:';" +
      "a.title='Change phone';a.textContent='\\u21C4';document.body.appendChild(a);}"
    );
  });
  // closing the window keeps the app running in the tray, so it can reconnect by itself
  win.on('close', (e) => {
    if (quitting || cfg.tray === false) return;
    e.preventDefault();
    win.hide();
    if (!cfg.trayTold) {
      cfg.trayTold = true;
      saveCfg();
      notify(say('HM Share keeps running in the tray. Right-click the icon to quit.', 'HM Share ট্রে-তে চলছে। বন্ধ করতে আইকনে রাইট-ক্লিক করুন।'));
    }
  });
  win.on('closed', () => { win = null; });
  showConnect();
}

function applyLoginItem() {
  if (!app.isPackaged) return;
  try {
    app.setLoginItemSettings({ openAtLogin: !!cfg.autostart, path: process.env.PORTABLE_EXECUTABLE_FILE || process.execPath, args: ['--hidden'] });
  } catch {}
}

function createTray() {
  try {
    const img = nativeImage.createFromPath(path.join(__dirname, 'build', 'icon.png')).resize({ width: 20, height: 20 });
    tray = new Tray(img);
    tray.setToolTip('HM Share');
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: 'Open HM Share', click: showWin },
      { label: 'Change phone', click: () => { showWin(); showConnect(); } },
      { type: 'separator' },
      { label: 'Quit', click: () => { quitting = true; app.quit(); } }
    ]));
    tray.on('click', showWin);
  } catch {}
}

function buildMenu() {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    {
      label: 'File',
      submenu: [
        { label: 'Change phone', accelerator: 'CmdOrCtrl+L', click: () => showConnect() },
        {
          label: 'Forget saved phone',
          click: () => { delete cfg.saved; badPins.clear(); saveCfg(); showConnect(); }
        },
        { type: 'separator' },
        {
          label: 'Start with Windows', type: 'checkbox', checked: !!cfg.autostart,
          click: (m) => { cfg.autostart = m.checked; saveCfg(); applyLoginItem(); }
        },
        {
          label: 'Keep running in tray when closed', type: 'checkbox', checked: cfg.tray !== false,
          click: (m) => { cfg.tray = m.checked; saveCfg(); }
        },
        { type: 'separator' },
        {
          label: 'Save folder...',
          click: async () => {
            const r = await dialog.showOpenDialog(win, { properties: ['openDirectory', 'createDirectory'], defaultPath: saveDir() });
            if (!r.canceled && r.filePaths[0]) { cfg.saveDir = r.filePaths[0]; saveCfg(); }
          }
        },
        { label: 'Open save folder', click: () => { fs.mkdirSync(saveDir(), { recursive: true }); shell.openPath(saveDir()); } },
        { type: 'separator' },
        { label: 'Quit', click: () => { quitting = true; app.quit(); } }
      ]
    },
    { label: 'View', submenu: [{ role: 'reload' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { role: 'resetZoom' }, { role: 'togglefullscreen' }] },
    { label: 'Help', submenu: [{ label: 'About HM Share', click: () => dialog.showMessageBox(win, { title: 'HM Share', message: 'HM Share for Windows', detail: 'Version ' + app.getVersion() }) }] }
  ]));
}

// ---------- downloads go straight to the save folder ----------

function uniquePath(dir, name) {
  const ext = path.extname(name), base = path.basename(name, ext);
  let p = path.join(dir, name), n = 1;
  while (fs.existsSync(p)) p = path.join(dir, `${base} (${n++})${ext}`);
  return p;
}

function setupDownloads() {
  session.defaultSession.on('will-download', (_e, item) => {
    try {
      const dir = saveDir();
      fs.mkdirSync(dir, { recursive: true });
      const target = uniquePath(dir, item.getFilename() || 'file');
      item.setSavePath(target);
      item.once('done', (_ev, state) => {
        if (state === 'completed' && Notification.isSupported()) {
          const n = new Notification({ title: 'HM Share', body: path.basename(target) });
          n.on('click', () => shell.showItemInFolder(target));
          n.show();
        }
      });
    } catch {}
  });
}

// ---------- IPC (only for our own local connect screen) ----------

ipcMain.handle('hm:get', (e) => {
  if (!isLocal(e)) return null;
  return {
    last: cfg.last || null, lang: cfg.lang || null, saveDir: saveDir(),
    hasSaved: !!(cfg.saved && decPin(cfg.saved.pin)), remember: cfg.remember !== false, autostart: !!cfg.autostart
  };
});
ipcMain.handle('hm:lang', (e, l) => { if (isLocal(e)) { cfg.lang = l === 'bn' ? 'bn' : 'en'; saveCfg(); } });
ipcMain.handle('hm:prefs', (e, p) => {
  if (!isLocal(e) || !p) return;
  if (typeof p.autostart === 'boolean') { cfg.autostart = p.autostart; applyLoginItem(); }
  if (typeof p.remember === 'boolean') { cfg.remember = p.remember; if (!p.remember) delete cfg.saved; }
  saveCfg();
});
ipcMain.handle('hm:folder', async (e) => {
  if (!isLocal(e)) return null;
  const r = await dialog.showOpenDialog(win, { properties: ['openDirectory', 'createDirectory'], defaultPath: saveDir() });
  if (r.canceled || !r.filePaths[0]) return null;
  cfg.saveDir = r.filePaths[0];
  saveCfg();
  return cfg.saveDir;
});
ipcMain.handle('hm:scan', async (e) => (isLocal(e) ? scanLan((h) => { if (!e.sender.isDestroyed()) e.sender.send('hm:found', h); }) : []));
ipcMain.handle('hm:auto', async (e) => (isLocal(e) ? autoConnect() : { ok: false, error: 'blocked' }));
ipcMain.handle('hm:connect', async (e, rawHost, rawPin, remember) => {
  if (!isLocal(e)) return { ok: false, error: 'blocked' };
  const t = parseTarget(rawHost, rawPin);
  if (!t) return { ok: false, error: 'host' };
  return tryConnect(t.host, t.pin, !!remember);
});

app.on('second-instance', showWin);
app.on('before-quit', () => { quitting = true; });
app.whenReady().then(() => {
  loadCfg();
  setupDownloads();
  buildMenu();
  createTray();
  applyLoginItem();
  createWindow();
});
app.on('window-all-closed', () => app.quit());
