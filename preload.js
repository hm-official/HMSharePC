const { contextBridge, ipcRenderer } = require('electron');

// Only our own local connect screen gets these helpers - never a page loaded from the network.
if (location.protocol === 'file:') {
  contextBridge.exposeInMainWorld('hm', {
    get: () => ipcRenderer.invoke('hm:get'),
    connect: (host, pin, remember) => ipcRenderer.invoke('hm:connect', host, pin, remember),
    auto: () => ipcRenderer.invoke('hm:auto'),
    prefs: (p) => ipcRenderer.invoke('hm:prefs', p),
    scan: () => ipcRenderer.invoke('hm:scan'),
    onFound: (cb) => ipcRenderer.on('hm:found', (_e, h) => cb(h)),
    setLang: (l) => ipcRenderer.invoke('hm:lang', l),
    chooseFolder: () => ipcRenderer.invoke('hm:folder')
  });
}
