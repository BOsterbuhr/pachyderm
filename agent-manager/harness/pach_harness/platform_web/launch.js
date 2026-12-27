'use strict';
const managerLink = document.createElement('a');
managerLink.href = '/manager/';
managerLink.textContent = 'Agent Manager ↗';
managerLink.style.cssText = 'position:fixed;bottom:16px;right:20px;background:#16334b;color:white;' +
  'padding:9px 15px;border-radius:6px;box-shadow:0 2px 8px #1224;font:600 13px system-ui;z-index:10';
document.body.append(managerLink);
function showManager() {
  try {
    const signedIn = localStorage.getItem('auth-token') && localStorage.getItem('id-token');
    managerLink.hidden = !signedIn || !/^\/(project|lineage)\//.test(location.pathname);
    const saved = sessionStorage.getItem('pam-manager-return');
    if (!saved || !signedIn) return;
    sessionStorage.removeItem('pam-manager-return');
    const {hash, at} = JSON.parse(saved);
    if (typeof hash === 'string' && (!hash || hash.startsWith('#')) &&
        Number.isFinite(at) && at <= Date.now() && Date.now() - at < 15 * 60 * 1000) {
      location.replace('/manager/' + hash);
    }
  } catch {
    // Browser storage may be unavailable. Keep native Console usable.
    managerLink.hidden = true;
  }
}
showManager();
setInterval(showManager, 1000);
