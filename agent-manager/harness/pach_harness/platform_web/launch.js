'use strict';
const managerLink = document.createElement('a');
managerLink.href = '/manager/';
managerLink.textContent = 'Agent Manager ↗';
managerLink.style.cssText = 'position:fixed;bottom:16px;right:20px;background:#16334b;color:white;' +
  'padding:9px 15px;border-radius:6px;box-shadow:0 2px 8px #1224;font:600 13px system-ui;z-index:10';
document.body.append(managerLink);
function showManager() {
  managerLink.hidden = !localStorage.getItem('auth-token') || !location.pathname.startsWith('/project/');
}
showManager();
setInterval(showManager, 1000);
