# Changelog

## 0.2.0

- Renamed the plugin id to `seal.webdav-sync` (page command id, the default excluded settings entry, docs and tests follow it).
- The default local state directory is now named after the plugin id: `%LOCALAPPDATA%\seal.webdav-sync` on Windows (on macOS/Linux `seal.webdav-sync` under the user state directory). State kept in the old `winc-webdav-sync` folder is not migrated automatically.
- Development tooling: uv project (`pyproject.toml`, `uv.lock`), `ruff` + `ty` checks and a lefthook pre-commit hook.

## 0.1.0

- First release.
- Three-way sync of filtered Winc settings and installed plugins through WebDAV.
- Conflict detection with per-item choice in the Sync page, or automatic local/remote policy.
- Remote snapshot history with one-click restore, optional E2E encryption (scrypt + ChaCha20-Poly1305).
- Configurable excluded config keys and plugins; status bar item; periodic background sync; command palette entry.
