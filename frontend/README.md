# vmbackup web frontend

Plain PHP 8.0+ frontend for Bootfact Backup. No Composer, no framework,
no JavaScript build step and no external assets. It is an HTTP client of the
REST API described in [`../docs/API.md`](../docs/API.md); it never talks to a
hypervisor or SQLite and it never sends the API token to the browser.

```
public/          Apache document root (the only web-exposed directory)
  index.php      single front controller, all routing via ?r=<route>
  assets/        app.css, app.js
src/             classes, controllers and view templates (outside the docroot)
config/          config.example.php (the real file lives in /etc/vmbackup)
```

Quick start:

The supported path is the repository installer, which does all of the below and
generates a random admin password for you:

```
sudo deploy/install-web.sh
```

By hand, on Rocky Linux / RHEL:

1. Point the Apache document root at `frontend/public`.
2. Copy `config/config.example.php` to `/etc/vmbackup/web-config.php` and replace
   all three `__UPPER__` placeholders (`__API_BASE__`, `__API_TOKEN_FILE__`,
   `__PASSWORD_HASH__`). The loader rejects the file while any placeholder
   remains, so a half-edited copy cannot start.
3. `chown root:apache /etc/vmbackup/web-config.php && chmod 0640` it.
4. Make sure `/etc/vmbackup/api.token` is readable by the PHP-FPM user:
   `chown root:apache /etc/vmbackup/api.token && chmod 0640`.

