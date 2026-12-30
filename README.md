# WebDAV Sync

把 Winc 的设置（`config.json`）和已安装插件（`plugins/`）同步到任意 WebDAV 服务器，支持多设备三路合并、冲突处理、历史快照与恢复、可选端到端加密。

- 插件 ID：`seal.webdav-sync`
- 运行环境：Winc ≥ 0.4.0，Python 3.10+（仅标准库，无需安装依赖）。所有平台统一使用 PATH 中的 `python3`（仅声明 `python3` 进程权限）；Windows 需要 PATH 中有可用的 `python3`（如 mise 等工具提供的别名，否则 Winc 启动插件时会报找不到程序或退出码 9009）

## 配置

打开 **设置 → 插件 → WebDAV Sync**，填写：

| 设置 | 说明 |
| --- | --- |
| WebDAV 地址 `url` | WebDAV 服务的根地址，默认坚果云 `https://dav.jianguoyun.com/dav`。只允许 `https://`（`localhost` 可用 `http://`） |
| 同步文件夹 `folder` | WebDAV 地址下的同步目录名，默认 `winc`；实际位置为 `地址/文件夹/`，留空则直接使用地址本身 |
| 用户名 / 密码 | WebDAV 账号。坚果云请在“账户信息 → 安全选项”生成**应用密码**并填在密码里 |
| 加密口令 `passphrase` | 可选。填写后快照在本地用 scrypt + ChaCha20-Poly1305 加密再上传，所有设备须填相同口令 |
| 设备名 `deviceName` | 记录在快照里的设备标识，留空使用计算机名 |
| Winc 数据目录 `dataDirectory` | 包含 `config.json` 和 `plugins/` 的目录，留空自动检测（Windows 为 `%APPDATA%\winc`） |
| 同步设置 / 同步插件 | 可分别关闭；关闭的部分保持原样，既不推送也不覆盖本机 |
| 冲突处理 `conflictPolicy` | `ask`（在页面中选择）、`local`（自动保留本地）、`remote`（自动保留远端） |
| 保留快照数 `keepSnapshots` | 远端最多保留多少个历史快照（1–100，默认 20） |
| 打开页面时自动检查 `autoCheck` | 打开页面或修改设置时自动比对远端 |
| 启用自动同步 `autoSync` | 开关，默认开启；关闭后不进行后台定时同步 |
| 自动同步间隔 `autoInterval` | 每分钟数，在 `autoSync` 开启时后台每隔 N 分钟同步一次（默认 360 分钟，最小 1 分钟；Winc 退出后停止） |
| 排除的配置键 `excludeKeys` | 每行一个路径模式，默认排除密钥和本机相关项（见下） |
| 排除的插件 `excludePlugins` | 每行一个插件 ID 模式（支持 `*`） |
| 本地状态目录 `stateDirectory` | 存放基线、备份、日志，留空为 `%LOCALAPPDATA%\seal.webdav-sync`（目录名即插件 ID） |

### 排除的配置键

默认排除（可在设置中修改）：

```
ai/apiKey
network/proxy
remote/hosts
remote/env
remote/gitIdentity
terminal/shell
terminal/shells
lsp/commands
format/commands
format/fixCommands
plugins/dev
plugins/settings/seal.webdav-sync
```

规则：用 `/` 分隔各级键（推荐）；不含 `/` 时也可用 `.` 分隔。`*` 匹配单个片段的通配，末尾 `**` 匹配任意深度。模式命中某个键时，该键及其整个子树都不参与同步——不会上传，也不会被远端覆盖（始终保留本机值）。以 `#` 开头的行是注释。**清空此设置会同步全部配置，包括 API Key 等机密。**

## 使用

- 点击标签栏右侧的同步图标打开 **WebDAV 同步** 页面；状态栏的 `WebDAV ✓` 文字也可点击打开。
- **立即同步**：拉取远端 → 三路合并 → 写入本机（先备份）→ 如本机有变化则上传新快照。
- **检查更改**：只读比对，显示更改预览（哪些键/插件来自哪一侧）与冲突列表，不写入本机、不创建远端目录。点击更改预览中的任意一项可查看完整内容：设置显示本地当前值、远端快照值、上次同步基线与合并结果；插件显示版本、变更文件列表和逐文件差异（二进制、过大或无法读取的文件会注明）。
- **冲突**：每个冲突项以卡片显示本地值和远端值，点击“保留本地”或“保留远端”。全部分出结果后自动继续同步；未解决前不会修改本机和远端。
- **拉取最新**：下载远端当前最新快照并覆盖本机的设置和已安装插件（快照中没有的插件会被移除，被排除的键和插件保持不动；需二次确认，原状态先备份），并把本地基线更新为远端最新，之后同步会显示已是最新。
- **强制上传**：用本机当前状态覆盖远端最新版本（需二次确认）。
- **历史快照**：列出远端快照（时间、设备、大小、是否加密、最新）。选中后可恢复；恢复只改变本机（先备份），再执行“立即同步”即可把该版本推送到其他设备。
- **测试连接**：验证地址、账号，并显示远端最新快照信息。
- 命令面板中提供与页面按钮对应的 6 个命令：**WebDAV Sync: 立即同步**、**检查更改**、**拉取最新**、**强制上传**、**历史快照**、**测试连接**，可在 Winc 的命令面板中执行，也可为用户命令分配快捷键。命令在后台进程中执行，结果以通知显示；`sync` 遇到冲突时不会自动选择，退出码为 2。

## 同步机制

远端目录结构：

```
<url>/<folder>/
  latest.json                  当前最新快照的指针（名称、sha256、大小、设备、时间、是否加密）
  snapshots/<UTC>-<device>-<rand>.zip[.enc]   完整快照
  devices.json                 各设备最近一次同步（尽力而为）
```

- 快照是确定性的 ZIP：`manifest.json`（配置哈希与每个插件的版本、文件哈希）、`config.json`（过滤后的配置）、`plugins/<id>/<相对路径>`。读取时校验全部哈希。
- 三路合并以“上次同步时的远端快照”为基线：只有一侧改动的项自动采用改动侧；两侧都改且不同则为冲突。配置按键合并，插件按整个插件目录合并。
- `latest.json` 通过 `If-Match` / `If-None-Match` 做条件写入；若期间被其他设备更新（412），自动重新拉取、合并并重试，最多 4 次，并清理未生效的快照。
- 写回 `config.json` 时会保留被排除的键、尽量保留原有键顺序，但**注释会被去掉**（写入前原文件会备份到状态目录 `backups/`）。
- 插件更新采用“临时目录写入并校验 → 旧目录移入备份 → 新目录就位”。个别插件文件被占用时，请关闭 Winc 后重试。
- 本地备份位于 `<状态目录>/backups/<时间>-<sync|restore|pull>/`，自动保留最近 10 份。
- 同一台机器上 GUI 页面、后台自动同步与命令行命令通过 `<状态目录>/.lock` 互斥。

## 安全说明

- 密码与加密口令保存在 Winc 的系统凭据存储中，不写入 `config.json`，也不会被同步。
- 未设置口令时，快照为普通 ZIP，仅依赖 WebDAV 服务器的传输与访问控制；对云端不信任时请设置口令（口令不会上传，请妥善保管，忘记后无法恢复）。
- 默认不传输 `ai/apiKey`、代理、远端主机/环境变量、终端 shell、自定义命令以及本插件自身设置。

## 命令行

同一入口也提供 CLI（供命令面板与脚本使用），设置来自 `WDS_*` 环境变量（`WDS_URL`、`WDS_FOLDER`、`WDS_USERNAME`、`WDS_PASSWORD`、`WDS_PASSPHRASE`、`WDS_DEVICE_NAME`、`WDS_DATA_DIR`、`WDS_INCLUDE_SETTINGS`、`WDS_INCLUDE_PLUGINS`、`WDS_CONFLICT_POLICY`、`WDS_KEEP_SNAPSHOTS`、`WDS_EXCLUDE_KEYS`、`WDS_EXCLUDE_PLUGINS`、`WDS_STATE_DIR`、`WDS_AUTO_SYNC`、`WDS_AUTO_INTERVAL`）：

```
python3 -B main.py --cli sync      # 同步（冲突时退出码 2）
python3 -B main.py --cli check     # 预览
python3 -B main.py --cli upload    # 强制上传
python3 -B main.py --cli pull      # 拉取远端最新快照覆盖本地
python3 -B main.py --cli history   # 历史快照
python3 -B main.py --cli restore <快照文件名>
python3 -B main.py --cli test      # 测试连接
```

## 开发与测试

插件本身只依赖 Python 3.10+ 标准库；开发工具由 [uv](https://docs.astral.sh/uv/) 管理（配置见 `pyproject.toml`，版本锁定在 `uv.lock`）。首次使用先同步环境（会创建 `.venv` 并安装 `ruff` 与 `ty`）：

```
uv sync               # 创建 .venv，安装 ruff、ty
uv run ruff check .   # 静态检查（配置见 [tool.ruff]）
uv run ruff format .  # 代码格式化
uv run ty check       # 类型检查（配置见 [tool.ty]）
uv run python -B -m unittest discover -s tests
```

### Git 钩子（lefthook）

仓库使用 [lefthook](https://lefthook.dev/) 在提交前自动执行检查，配置见 `lefthook.yml`：暂存的 `*.py` 会依次运行 `ruff check --fix` 与 `ruff format`（自动修正并重新暂存），暂存 Python/TOML 文件时再运行一次全量 `ty check`。

```
lefthook install                                  # 安装 pre-commit 钩子
lefthook run pre-commit --all-files               # 手动对全部文件运行
lefthook run pre-commit --file main.py            # 手动对指定文件运行
```

### 升级版本

版本号记录在 `webdav_sync/__init__.py`（`VERSION`，当前版本的来源）、`plugin.json`、`pyproject.toml`、`uv.lock` 和 `CHANGELOG.md`。不要手动逐个修改，请使用脚本统一升级（会同步刷新 `uv.lock`）：

```
uv run python scripts/bump_version.py patch                 # 0.2.1 → 0.2.2
uv run python scripts/bump_version.py minor                 # 0.2.1 → 0.3.0
uv run python scripts/bump_version.py 0.3.0 --note "新增…"  # 指定版本；--note 作为 CHANGELOG 条目（可重复）
uv run python scripts/bump_version.py --check               # 只校验各处版本号是否一致
```

`CHANGELOG.md` 里已存在对应 `## X.Y.Z` 小节时脚本不会改动它；不存在时会自动插入新小节（未提供 `--note` 时写入一行 `TODO` 占位）。

**每次修改版本号都必须同时创建对应的 Git tag**（格式 `vX.Y.Z`，如 `v0.2.5`）。`bump_version.py` 只改文件、不提交也不打 tag，升级后需手动提交并打 tag、推送：

```
git add -A && git commit -m "Release 0.2.5"
git tag -a v0.2.5 -m "seal.webdav-sync 0.2.5"
git push origin main v0.2.5
```

测试使用内置的内存 WebDAV 服务器（`tests/davserver.py`），覆盖 JSONC/排除规则/合并算法/加密测试向量（RFC 8439）以及多设备同步、冲突、412 重试、历史恢复、加密、界面状态机、进程级 JSON-RPC 协议与 CLI 模式等端到端场景。

## 已知限制

- 写入 `config.json` 后原有注释不保留；Winc 在窗口重新获得焦点时采用外部修改的配置。
- 正在运行的插件若文件被占用，更新可能失败并提示稍后重试。
- 远端快照是整包上传（不做增量块传输），插件非常大时请用 `excludePlugins` 排除。

## 许可

MIT
