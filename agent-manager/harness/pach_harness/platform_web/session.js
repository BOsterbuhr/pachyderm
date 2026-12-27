'use strict';
window.managerToken = () => localStorage.getItem('auth-token') || '';

// Only clear a rejected Console session after an explicit sign-in click.
// Credentials stay in Console. The return address is a tab-local fragment.
window.managerSignIn = rejected => {
  if (window.managerToken() !== rejected) return false;
  sessionStorage.setItem('pam-manager-return', JSON.stringify({hash:location.hash, at:Date.now()}));
  localStorage.removeItem('auth-token');
  localStorage.removeItem('id-token');
  for (const name of ['dashAuthToken', 'dashAddress']) {
    document.cookie = name + '=; Path=/; Max-Age=0; SameSite=Strict';
  }
  const {project, reviewer} = window.PAM_CONFIG;
  location.assign(`/project/${encodeURIComponent(project)}?login_hint=${encodeURIComponent(reviewer.slice(5))}`);
  return true;
};
