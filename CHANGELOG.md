# Changelog

## 0.2.2

- Windows 上改用 `python` 启动插件进程与命令面板命令（macOS/Linux 仍为 `python3`），修复 Windows 上未安装 `python3` 别名时插件以退出码 9009 结束的问题。

## 0.2.1

- Default local state directory is named exactly after the plugin id: `%LOCALAPPDATA%\seal.webdav-sync` on Windows (`seal.webdav-sync` under the user state directory on macOS/Linux), without a `winc-` prefix. State kept in the old `winc-webdav-sync` folder is not migrated automatically.

## 0.2.0

- Renamed the plugin id to `seal.webdav-sync` (page command id, the default excluded settings entry, docs and tests follow it).
- Default local state directory follows the plugin id.
- Development tooling: uv project (`pyproject.toml`, `uv.lock`), `ruff` + `ty` checks and a lefthook pre-commit hook.

## 0.1.0

- First release.
- Three-way sync of filtered Winc settings and installed plugins through WebDAV.
- Conflict detection with per-item choice in the Sync page, or automatic local/remote policy.
- Remote snapshot history with one-click restore, optional E2E encryption (scrypt + ChaCha20-Poly1305).
- Configurable excluded config keys and plugins; status bar item; periodic background sync; command palette entry.
