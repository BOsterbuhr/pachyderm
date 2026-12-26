-- Run as the application login on every new connection, before serving work.
\set ON_ERROR_STOP on
SELECT pam.startup(2);
