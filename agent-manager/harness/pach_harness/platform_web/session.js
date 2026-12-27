'use strict';
window.managerToken = () => localStorage.getItem('auth-token') || '';
if (!window.managerToken()) location.replace('/project/pam-chat');
