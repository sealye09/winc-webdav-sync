# Changelog

## 0.2.4

- 命令面板补齐页面按钮对应的命令（检查更改、强制上传、历史快照、测试连接，另有立即同步），可在 Winc 中为这些命令分配快捷键；后台运行并以通知显示结果。
- 更改预览支持点击查看完整内容：设置显示本地当前值、远端快照值、基线与合并结果；插件显示版本、变更文件列表和逐文件差异。

## 0.2.3

- Windows 改为通过 `scripts/run.cmd` 查找 Python 3.10+（PATH、mise、uv、python.org、py 启动器）后再启动插件，修复 Winc 进程环境中没有可用 `python`/`python3`（或只命中 Microsoft Store 占位程序）时以退出码 9009 结束的问题。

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
