"""Interactive page and status item of the plugin, driven by winc/* notifications.

All state is owned by one worker thread: host notifications are queued from the reader
thread, and long operations (check, sync, history, restore) run in the same worker thread
so UI state never needs locks.
"""

import contextlib
import difflib
import json
import os
import threading
import time

from . import SyncError
from .engine import Engine, Settings
from .i18n import msg, set_locale
from .rpc import RpcError
from .state import SyncLog, load_state
from .util import human_size, iso, local_time_text, now_utc, safe_rel, sha256_bytes, shorten
from .webdav import WebDAVError

PAGE_ID = "sync"
STATUS_ID = "sync"
AUTO_TICK = 1.0
MAX_CONFIG_VALUE_CHARS = 6000
MAX_PLUGIN_DIFF_CHARS = 8000
MAX_DIFF_FILES = 20
MAX_FILES_LISTED = 40
MAX_DIFF_FILE_BYTES = 512 * 1024


class PageState:
    def __init__(self, page, tab):
        self.page = page
        self.tab = tab
        self.busy = False
        self.busy_text = ""
        self.message = None  # {"text": str, "tone": str}
        self.plan = None
        self.confirm_upload = False
        self.confirm_pull = False
        self.show_history = False
        self.history = None
        self.history_loading = False
        self.selected_snapshot = None
        self.confirm_restore = False
        self.selected_change = None


class Ui:
    def __init__(self, transport, worker):
        self.transport = transport
        self.worker = worker
        self.settings_raw = {}
        self.password = ""
        self.passphrase = ""
        self.initialized = False
        self.exit_event = threading.Event()
        self.pages = {}
        self.decisions = {}
        self.last_result = None
        self.status_registered = False
        self._actions = {}
        self._auto_stop = threading.Event()
        self._next_auto = None
        self._auto_thread = None

    # -- lifecycle -------------------------------------------------------

    def start(self):
        self._auto_thread = threading.Thread(target=self._auto_loop, name="webdav-sync-auto", daemon=True)
        self._auto_thread.start()

    def handle(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method == "winc/initialize":
            self.on_initialize(params)
        elif method == "winc/settingsChanged":
            self.on_settings_changed(params)
        elif method == "winc/pageOpened":
            self.on_page_opened(params)
        elif method == "winc/pageClosed":
            self.on_page_closed(params)
        elif method == "winc/click":
            self.on_click(params)
        elif method == "winc/change":
            self.on_change(params)
        elif method == "winc/action":
            self.on_action(params)
        elif method == "winc/statusClicked":
            self.on_status_clicked(params)
        elif method == "winc/exit":
            self.exit_event.set()
        elif method in ("winc/submit", "winc/input", "winc/activate", "winc/key"):
            pass

    # -- settings & secrets ---------------------------------------------

    def _settings(self):
        return Settings.from_plugin(self.settings_raw, self.password, self.passphrase)

    def _fetch_secret(self, key):
        try:
            result = self.transport.request("winc/getSecret", {"key": key}, timeout=15)
        except Exception:
            return ""
        if isinstance(result, dict) and isinstance(result.get("value"), str):
            return result["value"]
        return ""

    def _load_secrets(self):
        self.password = self._fetch_secret("password")
        self.passphrase = self._fetch_secret("passphrase")

    def _engine(self, settings):
        log = SyncLog(settings.resolved_state_dir())
        return Engine(settings, log)

    # -- initialize / settings ------------------------------------------

    def on_initialize(self, params):
        locale = params.get("locale")
        if isinstance(locale, str) and locale:
            set_locale(locale)
        self.settings_raw = params.get("settings") if isinstance(params.get("settings"), dict) else {}
        self._load_secrets()
        self.initialized = True
        state_dir = self._settings().resolved_state_dir()
        last = load_state(state_dir).get("last")
        if isinstance(last, dict):
            self.last_result = {
                "status": last.get("status") or "ok",
                "time": last.get("time"),
                "message": last.get("message") or "",
            }
        self._refresh_status()

    def on_settings_changed(self, params):
        # Winc sends {"settings": {...}} for settingsChanged (initialize carries the map directly).
        if isinstance(params, dict) and isinstance(params.get("settings"), dict):
            self.settings_raw = params["settings"]
        else:
            self.settings_raw = {}
        self._load_secrets()
        self._next_auto = None
        self._refresh_status()
        for pkey in list(self.pages):
            state = self.pages[pkey]
            if not state.busy:
                state.plan = None
            self._render(pkey)
        if self._settings().auto_check:
            for pkey in list(self.pages):
                if not self.pages[pkey].busy:
                    self._run_check_task(pkey)

    # -- page lifecycle --------------------------------------------------

    def _find_page(self, params):
        page = params.get("page")
        tab = params.get("tab")
        pkey = (page, tab)
        if pkey in self.pages:
            return pkey
        if tab is None:
            for key in self.pages:
                if key[0] == page:
                    return key
        return None

    def on_page_opened(self, params):
        page = params.get("page") or PAGE_ID
        tab = params.get("tab")
        pkey = (page, tab)
        self.pages[pkey] = PageState(page, tab)
        title = msg("WebDAV 同步", "WebDAV Sync")
        self.transport.notify("winc/setTitle", {"page": page, "tab": tab, "title": title})
        self._render(pkey)
        settings = self._settings()
        if settings.configured() and settings.auto_check:
            self._run_check_task(pkey)

    def on_page_closed(self, params):
        pkey = self._find_page(params)
        if pkey is not None:
            self.pages.pop(pkey, None)
            for key in [k for k in self._actions if k[0] == pkey]:
                self._actions.pop(key, None)

    # -- clicks ----------------------------------------------------------

    def on_change(self, params):
        return

    def on_click(self, params):
        pkey = self._find_page(params)
        if pkey is None:
            return
        state = self.pages[pkey]
        click_id = params.get("id")
        item = params.get("item")
        if click_id == "changes":
            if item:
                state.selected_change = None if state.selected_change == item else item
            self._render(pkey)
            return
        if click_id == "history-list":
            if item:
                state.selected_snapshot = None if state.selected_snapshot == item else item
                state.confirm_restore = False
                self._render(pkey)
            return
        if click_id == "history":
            if not state.busy:
                self._run_history_task(pkey)
            return
        if state.busy:
            return
        bound = self._actions.get((pkey, click_id))
        if bound is not None:
            kind, conflict_key, choice = bound
            if kind == "decide":
                if choice:
                    self.decisions[conflict_key] = choice
                else:
                    self.decisions.pop(conflict_key, None)
                self._run_check_task(pkey, auto_sync=True)
            return
        if click_id == "sync":
            state.confirm_upload = False
            state.confirm_pull = False
            self._run_sync_task(pkey)
        elif click_id == "check":
            self._run_check_task(pkey)
        elif click_id == "test":
            self._run_test_task(pkey)
        elif click_id == "upload":
            state.confirm_pull = False
            state.confirm_upload = True
            self._render(pkey)
        elif click_id == "upload-cancel":
            state.confirm_upload = False
            self._render(pkey)
        elif click_id == "upload-confirm":
            state.confirm_upload = False
            self._run_upload_task(pkey)
        elif click_id == "pull":
            state.confirm_upload = False
            state.confirm_pull = True
            self._render(pkey)
        elif click_id == "pull-cancel":
            state.confirm_pull = False
            self._render(pkey)
        elif click_id == "pull-confirm":
            state.confirm_pull = False
            self._run_pull_task(pkey)
        elif click_id == "restore":
            if state.selected_snapshot:
                state.confirm_restore = True
                self._render(pkey)
        elif click_id == "restore-cancel":
            state.confirm_restore = False
            self._render(pkey)
        elif click_id == "restore-confirm":
            name = state.selected_snapshot
            state.confirm_restore = False
            if name:
                self._run_restore_task(pkey, name)

    def on_status_clicked(self, params):
        if params.get("id") != STATUS_ID:
            return
        with contextlib.suppress(Exception):
            self.transport.request("winc/showPage", {"page": PAGE_ID, "focus": True}, timeout=10)

    def on_action(self, params):
        if params.get("action") != "sync-now":
            return
        settings = self._settings()
        if not settings.configured():
            self._notify(msg("尚未配置 WebDAV 服务器", "WebDAV server is not configured"), error=True)
            return
        had_page = False
        for pkey in list(self.pages):
            if not self.pages[pkey].busy:
                had_page = True
                self._run_sync_task(pkey)
        if not had_page:
            self._auto_sync()

    # -- worker tasks ----------------------------------------------------

    def _progress(self, pkey, text):
        state = self.pages.get(pkey)
        if state is None or not state.busy:
            return
        state.busy_text = shorten(text, 70)
        self._render(pkey)

    def _fail_text(self, exc):
        if isinstance(exc, (SyncError, RpcError, WebDAVError)):
            return str(exc)
        return msg("发生意外错误：%s" % exc, "Unexpected error: %s" % exc)

    def _prune_decisions(self, plan):
        keys = {c["key"] for c in plan.changes if c["origin"] == "conflict"}
        for key in list(self.decisions):
            if key not in keys:
                self.decisions.pop(key, None)

    def _run_check_task(self, pkey, auto_sync=False):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        if not settings.configured():
            state.plan = None
            state.message = {
                "text": msg(
                    "尚未配置 WebDAV 服务器：请打开 设置 → 插件 → WebDAV Sync 填写地址和账号",
                    "WebDAV server is not configured: open Settings → Plugins → WebDAV Sync and fill in URL and account",
                ),
                "tone": "warning",
            }
            self._render(pkey)
            return
        state.busy = True
        state.busy_text = msg("正在检查远端…", "Checking the remote…")
        state.message = None
        state.confirm_upload = False
        state.confirm_pull = False
        self._render(pkey)
        engine = self._engine(settings)
        engine.on_progress = lambda text: self._progress(pkey, text)
        try:
            plan = engine.check(dict(self.decisions))
        except Exception as exc:
            state.busy = False
            state.plan = None
            state.message = {"text": self._fail_text(exc), "tone": "error"}
            self._render(pkey)
            return
        if pkey not in self.pages:
            return
        state.busy = False
        state.plan = plan
        state.selected_change = None
        self._prune_decisions(plan)
        if plan.conflicts:
            state.message = {
                "text": msg(
                    "发现 %d 处冲突：请为每一项选择保留本地或远端的版本" % len(plan.conflicts),
                    "Found %d conflict(s): choose whether to keep the local or the remote version"
                    % len(plan.conflicts),
                ),
                "tone": "warning",
            }
        elif plan.local_changes or plan.upload_needed:
            state.message = {"text": self._plan_summary(plan), "tone": "info"}
        else:
            state.message = {
                "text": msg("已是最新，没有需要同步的更改", "Already up to date; nothing to sync"),
                "tone": "success",
            }
        self._render(pkey)
        if auto_sync and not plan.conflicts and (plan.local_changes or plan.upload_needed):
            self._run_sync_task(pkey)

    def _run_sync_task(self, pkey):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        if not settings.configured():
            return
        state.busy = True
        state.busy_text = msg("正在同步…", "Syncing…")
        state.message = None
        state.confirm_upload = False
        state.confirm_pull = False
        self._render(pkey)
        engine = self._engine(settings)
        engine.on_progress = lambda text: self._progress(pkey, text)
        try:
            result = engine.sync(dict(self.decisions))
            failure = None
        except Exception as exc:
            result = None
            failure = self._fail_text(exc)
        if result is not None:
            self.last_result = {"status": result.status, "time": iso(now_utc()), "message": result.message}
            if result.status == "ok":
                self.decisions.clear()
        else:
            self.last_result = {"status": "error", "time": iso(now_utc()), "message": failure}
        self._refresh_status()
        if pkey not in self.pages:
            return
        state.busy = False
        state.plan = None
        if result is None:
            state.message = {"text": failure, "tone": "error"}
            self._render(pkey)
            return
        if result.status == "conflict":
            state.message = {"text": result.message, "tone": "warning"}
            try:
                plan = engine.check(dict(self.decisions))
                state.plan = plan
                state.selected_change = None
                self._prune_decisions(plan)
            except Exception:
                pass
        else:
            state.message = {"text": result.message, "tone": "success"}
            if state.history is not None:
                state.history = None
        self._render(pkey)

    def _run_upload_task(self, pkey):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        if not settings.configured():
            return
        state.busy = True
        state.busy_text = msg("正在上传…", "Uploading…")
        state.message = None
        self._render(pkey)
        engine = self._engine(settings)
        engine.on_progress = lambda text: self._progress(pkey, text)
        try:
            result = engine.upload()
            self.last_result = {"status": "ok", "time": iso(now_utc()), "message": result.message}
            state.message = {"text": result.message, "tone": "success"}
            state.plan = None
            state.history = None
            self.decisions.clear()
        except Exception as exc:
            text = self._fail_text(exc)
            self.last_result = {"status": "error", "time": iso(now_utc()), "message": text}
            state.message = {"text": text, "tone": "error"}
        self._refresh_status()
        if pkey in self.pages:
            state.busy = False
            self._render(pkey)

    def _run_pull_task(self, pkey):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        if not settings.configured():
            return
        state.busy = True
        state.busy_text = msg("正在拉取最新快照…", "Pulling the latest snapshot…")
        state.message = None
        self._render(pkey)
        engine = self._engine(settings)
        engine.on_progress = lambda text: self._progress(pkey, text)
        try:
            result = engine.pull_latest()
            self.last_result = {"status": "ok", "time": iso(now_utc()), "message": result.message}
            state.message = {"text": result.message, "tone": "success"}
            state.plan = None
            state.history = None
            self.decisions.clear()
        except Exception as exc:
            text = self._fail_text(exc)
            self.last_result = {"status": "error", "time": iso(now_utc()), "message": text}
            state.message = {"text": text, "tone": "error"}
        self._refresh_status()
        if pkey in self.pages:
            state.busy = False
            self._render(pkey)

    def _run_test_task(self, pkey):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        state.busy = True
        state.busy_text = msg("正在测试连接…", "Testing the connection…")
        state.message = None
        self._render(pkey)
        try:
            info = self._engine(settings).test_connection()
            state.message = {"text": info["message"], "tone": "success"}
        except Exception as exc:
            state.message = {"text": self._fail_text(exc), "tone": "error"}
        if pkey in self.pages:
            state.busy = False
            self._render(pkey)

    def _run_history_task(self, pkey):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        if not settings.configured():
            return
        state.show_history = True
        state.history_loading = True
        state.confirm_restore = False
        state.confirm_upload = False
        state.confirm_pull = False
        self._render(pkey)
        try:
            info = self._engine(settings).list_history()
            state.history = info["snapshots"]
            names = {item["name"] for item in state.history}
            if state.selected_snapshot not in names:
                state.selected_snapshot = None
        except Exception as exc:
            state.history = None
            state.message = {"text": self._fail_text(exc), "tone": "error"}
        state.history_loading = False
        if pkey in self.pages:
            self._render(pkey)

    def _run_restore_task(self, pkey, name):
        state = self.pages.get(pkey)
        if state is None or state.busy:
            return
        settings = self._settings()
        state.busy = True
        state.busy_text = msg("正在恢复快照…", "Restoring the snapshot…")
        state.message = None
        self._render(pkey)
        engine = self._engine(settings)
        engine.on_progress = lambda text: self._progress(pkey, text)
        try:
            result = engine.restore(name)
            state.message = {"text": result.message, "tone": "success"}
            state.plan = None
        except Exception as exc:
            state.message = {"text": self._fail_text(exc), "tone": "error"}
        if pkey in self.pages:
            state.busy = False
            self._render(pkey)

    # -- automatic sync --------------------------------------------------

    def _auto_loop(self):
        while not self._auto_stop.wait(AUTO_TICK):
            try:
                settings = self._settings()
            except Exception:
                continue
            if (
                not self.initialized
                or not settings.configured()
                or not settings.auto_sync
                or settings.auto_interval <= 0
            ):
                self._next_auto = None
                continue
            now = time.monotonic()
            if self._next_auto is None:
                self._next_auto = now + settings.auto_interval * 60
                continue
            if now >= self._next_auto:
                self._next_auto = now + settings.auto_interval * 60
                self.worker.submit(self._auto_sync)

    def _auto_sync(self):
        if any(state.busy for state in self.pages.values()):
            return
        settings = self._settings()
        if not settings.configured():
            return
        engine = self._engine(settings)
        try:
            result = engine.sync(dict(self.decisions))
        except Exception as exc:
            text = self._fail_text(exc)
            self.last_result = {"status": "error", "time": iso(now_utc()), "message": text}
            self._refresh_status()
            self._notify(msg("自动同步失败：", "Auto sync failed: ") + text, error=True)
            return
        previous = (self.last_result or {}).get("status")
        self.last_result = {"status": result.status, "time": iso(now_utc()), "message": result.message}
        tone = "success"
        if result.status == "conflict":
            tone = "warning"
            if previous != "conflict":
                self._notify(
                    msg(
                        "WebDAV 自动同步发现冲突，请打开插件页面处理",
                        "WebDAV auto sync found conflicts; open the plugin page",
                    ),
                    error=True,
                )
        else:
            self.decisions.clear()
            applied = result.applied
            if applied.get("config") or applied.get("plugins"):
                self._notify(msg("WebDAV 自动同步：", "WebDAV auto sync: ") + result.message)
        self._refresh_status()
        for pkey in list(self.pages):
            state = self.pages[pkey]
            if state.busy:
                continue
            state.message = {"text": result.message, "tone": tone}
            state.plan = None
            if result.status == "conflict":
                try:
                    plan = engine.check(dict(self.decisions))
                    state.plan = plan
                    state.selected_change = None
                    self._prune_decisions(plan)
                except Exception:
                    pass
            elif state.history is not None and result.uploaded:
                state.history = None
            self._render(pkey)

    # -- status item & notifications -------------------------------------

    def _refresh_status(self):
        settings = self._settings()
        if not self.transport_ready():
            return
        if settings.configured():
            self._send_status(self._status_text(), self._status_tooltip())
        elif self.status_registered:
            self._send_status(None, None)
            self.status_registered = False

    def transport_ready(self):
        return self.initialized

    def _send_status(self, text, tooltip):
        params = {"id": STATUS_ID, "text": text}
        if text is not None and tooltip:
            params["tooltip"] = shorten(tooltip, 400)
        try:
            self.transport.notify("winc/setStatus", params)
            self.status_registered = text is not None
        except Exception:
            pass

    def _status_text(self):
        last = self.last_result
        if not last:
            return msg("WebDAV 同步", "WebDAV Sync")
        moment = local_time_text(last.get("time"))
        clock = moment.split(" ")[-1] if moment else ""
        status = last.get("status")
        if status == "error":
            return msg("WebDAV ✕ 同步失败 %s" % clock, "WebDAV ✕ sync failed %s" % clock)
        if status == "conflict":
            return msg("WebDAV ⚠ 有冲突 %s" % clock, "WebDAV ⚠ conflict %s" % clock)
        return "WebDAV ✓ %s" % clock

    def _status_tooltip(self):
        last = self.last_result
        if not last:
            return msg("点击打开 WebDAV 同步", "Click to open WebDAV Sync")
        message = last.get("message") or ""
        time_text = local_time_text(last.get("time"))
        return (time_text + "  " + message).strip() if time_text else message

    def _notify(self, text, error=False):
        if not self.initialized:
            return
        params = {"message": shorten(text, 400)}
        if error:
            params["level"] = "error"
        with contextlib.suppress(Exception):
            self.transport.notify("winc/notify", params)

    # -- rendering -------------------------------------------------------

    def _render(self, pkey):
        state = self.pages.get(pkey)
        if state is None or not self.initialized:
            return
        for key in [k for k in self._actions if k[0] == pkey]:
            self._actions.pop(key, None)
        try:
            nodes = self._build_nodes(pkey, state)
        except Exception as exc:
            nodes = [
                {"type": "heading", "text": "WebDAV Sync"},
                {"type": "text", "text": self._fail_text(exc), "tone": "error"},
            ]
        with contextlib.suppress(Exception):
            self.transport.notify("winc/render", {"page": state.page, "tab": state.tab, "nodes": nodes})

    @staticmethod
    def _fmt_value(value, present=True, limit=90):
        if not present:
            return msg("（无）", "(none)")
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            text = str(value)
        return shorten(text, limit)

    @staticmethod
    def _fmt_plugin_state(state, present=True):
        if not present or not isinstance(state, dict):
            return msg("（未安装）", "(not installed)")
        version = state.get("version") or msg("未知版本", "unknown version")
        files = state.get("files") or {}
        import hashlib

        digest = hashlib.sha256(
            json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:8]
        return "%s · %d %s · #%s" % (version, len(files), msg("个文件", "files"), digest)

    def _show(self, change, key):
        fmt = self._fmt_plugin_state if change["kind"] == "plugin" else self._fmt_value
        return fmt(change.get(key), change.get(key + "Present", False))

    @staticmethod
    def _action_label(action):
        return {
            "added": msg("新增", "added"),
            "updated": msg("更新", "updated"),
            "removed": msg("移除", "removed"),
            "install": msg("安装", "install"),
            "update": msg("更新", "update"),
            "remove": msg("移除", "remove"),
        }.get(action, action)

    def _plan_summary(self, plan):
        parts = []
        if plan.local_changes:
            items = []
            if plan.config_will_change:
                items.append(msg("设置", "settings"))
            for plugin_id, action, _version in plan.plugin_diff:
                items.append("%s (%s)" % (plugin_id, self._action_label(action)))
            parts.append(msg("将更新本机：", "Will update locally: ") + ", ".join(items))
        if plan.upload_needed:
            if plan.latest is None:
                parts.append(
                    msg("将上传本机状态（远端还没有快照）", "Will upload the local state (no remote snapshot yet)")
                )
            else:
                parts.append(msg("将把合并后的状态上传为新快照", "Will upload the merged state as a new snapshot"))
        if not parts:
            return msg("已是最新，没有需要同步的更改", "Already up to date; nothing to sync")
        return msg("；", "; ").join(parts)

    def _content_label(self, settings):
        parts = []
        if settings.include_settings:
            parts.append(msg("设置", "settings"))
        if settings.include_plugins:
            parts.append(msg("插件", "plugins"))
        text = msg("、", " + ").join(parts) if parts else msg("无", "none")
        if settings.passphrase:
            text += msg("（已启用加密）", " (encrypted)")
        if settings.conflict_policy != "ask":
            text += msg(
                "（冲突时自动保留%s）" % ("本地" if settings.conflict_policy == "local" else "远端"),
                " (conflicts: keep %s)" % settings.conflict_policy,
            )
        return text

    def _origin_label(self, change):
        origin = change["origin"]
        if origin == "local":
            return msg("仅本地修改", "local only")
        if origin == "remote":
            return msg("仅远端修改", "remote only")
        if origin == "both":
            return msg("两端一致修改", "both sides")
        decision = change.get("decision")
        if decision == "local":
            return msg("冲突 · 已选本地", "conflict · keep local")
        if decision == "remote":
            return msg("冲突 · 已选远端", "conflict · keep remote")
        return msg("冲突 · 待选择", "conflict · undecided")

    def _change_title(self, change):
        if change["kind"] == "config":
            return "/".join(change["path"])
        return change["path"][0]

    def _change_detail(self, change):
        origin = change["origin"]
        if origin == "local":
            return (
                msg("本地：", "local: ")
                + self._show(change, "local")
                + "  ←  "
                + msg("远端：", "remote: ")
                + self._show(change, "remote")
            )
        if origin == "remote":
            return (
                msg("远端：", "remote: ")
                + self._show(change, "remote")
                + "  ←  "
                + msg("本地：", "local: ")
                + self._show(change, "local")
            )
        if origin == "both":
            return msg("两端现在都是：", "both now: ") + self._show(change, "merged")
        return (
            msg("本地：", "local: ")
            + self._show(change, "local")
            + "  |  "
            + msg("远端：", "remote: ")
            + self._show(change, "remote")
        )

    def _log_lines(self, settings, count=10):
        try:
            lines = SyncLog(settings.resolved_state_dir()).tail(count)
        except Exception:
            lines = []
        result = []
        total = 0
        for line in lines:
            clipped = shorten(line, 170)
            if total + len(clipped) > 1800:
                break
            result.append(clipped)
            total += len(clipped) + 1
        return result

    def _build_nodes(self, pkey, state):
        settings = self._settings()
        configured = settings.configured()
        nodes = []
        nodes.append({"type": "heading", "text": msg("WebDAV 同步", "WebDAV Sync")})
        nodes.append(
            {
                "type": "text",
                "muted": True,
                "text": msg(
                    "把 Winc 的设置和已安装插件备份到 WebDAV，并在多台设备之间进行三路合并同步。",
                    "Back up Winc settings and installed plugins to WebDAV and merge them across devices (three-way sync).",
                ),
            }
        )

        # -- summary card ------------------------------------------------
        summary = []
        if configured:
            summary.append(msg("服务器：", "Server: ") + settings.resolved_url())
            summary.append(msg("设备名：", "Device: ") + settings.resolved_device_name())
            summary.append(msg("同步内容：", "Content: ") + self._content_label(settings))
        else:
            summary.append(msg("服务器：尚未配置", "Server: not configured"))
        last_state = load_state(settings.resolved_state_dir())
        base = last_state.get("base")
        last = self.last_result
        if last:
            summary.append(
                msg("上次同步：", "Last sync: ")
                + local_time_text(last.get("time"))
                + " · "
                + (last.get("message") or "")
            )
        if base:
            summary.append(
                msg("本地基线：", "Local base: ")
                + str(base.get("snapshot"))
                + " · "
                + local_time_text(base.get("savedAt"))
            )
        else:
            summary.append(msg("本地基线：尚无（首次同步）", "Local base: none (first sync)"))
        nodes.append(
            {"type": "box", "style": "surface", "children": [{"type": "text", "text": line} for line in summary]}
        )

        if not configured:
            nodes.append(
                {
                    "type": "text",
                    "tone": "warning",
                    "text": msg(
                        "尚未配置：请打开 设置 → 插件 → WebDAV Sync，填写 WebDAV 地址、用户名和密码（坚果云请使用“应用密码”）。",
                        "Not configured: open Settings → Plugins → WebDAV Sync and fill in the WebDAV URL, user name and password.",
                    ),
                }
            )

        # -- action buttons ---------------------------------------------
        disabled = state.busy or not configured
        nodes.append(
            {
                "type": "box",
                "direction": "row",
                "gap": 8,
                "children": [
                    {
                        "type": "button",
                        "id": "sync",
                        "text": msg("立即同步", "Sync now"),
                        "primary": True,
                        "disabled": disabled,
                    },
                    {"type": "button", "id": "check", "text": msg("检查更改", "Check"), "disabled": disabled},
                    {
                        "type": "button",
                        "id": "pull",
                        "text": msg("拉取最新", "Pull latest"),
                        "subtle": True,
                        "disabled": disabled,
                    },
                    {
                        "type": "button",
                        "id": "upload",
                        "text": msg("强制上传", "Force upload"),
                        "subtle": True,
                        "disabled": disabled,
                    },
                    {
                        "type": "button",
                        "id": "history",
                        "text": msg("历史快照", "History"),
                        "subtle": True,
                        "disabled": disabled,
                    },
                    {
                        "type": "button",
                        "id": "test",
                        "text": msg("测试连接", "Test"),
                        "subtle": True,
                        "disabled": disabled,
                    },
                ],
            }
        )

        if state.busy:
            nodes.append({"type": "progress", "kind": "spinner", "text": state.busy_text or msg("处理中…", "Working…")})

        if state.message:
            nodes.append({"type": "text", "tone": state.message.get("tone", "info"), "text": state.message["text"]})

        if state.confirm_pull and not state.busy and configured:
            nodes.append(
                {
                    "type": "box",
                    "style": "card",
                    "children": [
                        {
                            "type": "text",
                            "tone": "warning",
                            "text": msg(
                                "拉取最新会下载远端的当前最新快照并覆盖本机的设置和已安装插件（快照中没有的插件会被移除，被排除的键和插件保持不动），本机当前状态会先备份。",
                                "Pull latest downloads the current remote latest snapshot and overwrites local settings and installed plugins (plugins missing from it are removed; excluded keys and plugins stay untouched); the current local state is backed up first.",
                            ),
                        },
                        {
                            "type": "box",
                            "direction": "row",
                            "gap": 8,
                            "children": [
                                {
                                    "type": "button",
                                    "id": "pull-confirm",
                                    "text": msg("确认拉取", "Pull"),
                                    "primary": True,
                                },
                                {
                                    "type": "button",
                                    "id": "pull-cancel",
                                    "text": msg("取消", "Cancel"),
                                    "subtle": True,
                                },
                            ],
                        },
                    ],
                }
            )

        if state.confirm_upload and not state.busy and configured:
            nodes.append(
                {
                    "type": "box",
                    "style": "card",
                    "children": [
                        {
                            "type": "text",
                            "tone": "warning",
                            "text": msg(
                                "强制上传会用本机当前状态覆盖远端的最新版本，其他设备下次同步时将以本机为准。",
                                "Force upload overwrites the remote latest version with the local state; other devices will follow this device on their next sync.",
                            ),
                        },
                        {
                            "type": "box",
                            "direction": "row",
                            "gap": 8,
                            "children": [
                                {
                                    "type": "button",
                                    "id": "upload-confirm",
                                    "text": msg("确认上传", "Upload"),
                                    "primary": True,
                                },
                                {
                                    "type": "button",
                                    "id": "upload-cancel",
                                    "text": msg("取消", "Cancel"),
                                    "subtle": True,
                                },
                            ],
                        },
                    ],
                }
            )

        plan = state.plan
        if plan is not None and not state.busy:
            self._append_plan_nodes(nodes, pkey, state, plan, settings)

        if state.show_history and not state.busy:
            self._append_history_nodes(nodes, state)

        lines = self._log_lines(settings)
        if lines:
            nodes.append({"type": "text", "muted": True, "text": msg("最近日志", "Recent log")})
            nodes.append({"type": "code", "language": "text", "text": "\n".join(lines)})
        return nodes

    def _append_plan_nodes(self, nodes, pkey, state, plan, settings):
        # Remote snapshot summary.
        if plan.latest is None:
            nodes.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("远端还没有快照。", "There is no snapshot on the remote yet."),
                }
            )
        else:
            data = plan.latest.data
            nodes.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg(
                        "远端最新快照：%s · 设备 %s · %s%s"
                        % (
                            local_time_text(data.get("time")),
                            data.get("device") or "?",
                            human_size(data.get("size")),
                            msg(" · 已加密", " · encrypted") if data.get("encrypted") else "",
                        ),
                        "Remote latest snapshot: %s · device %s · %s%s"
                        % (
                            local_time_text(data.get("time")),
                            data.get("device") or "?",
                            human_size(data.get("size")),
                            " · encrypted" if data.get("encrypted") else "",
                        ),
                    ),
                }
            )

        # Conflicts.
        conflict_changes = [change for change in plan.changes if change["origin"] == "conflict"]
        if conflict_changes:
            nodes.append(
                {
                    "type": "heading",
                    "text": msg("冲突（%d）" % len(conflict_changes), "Conflicts (%d)" % len(conflict_changes)),
                }
            )
            hook = msg(
                "冲突项在做出选择之前不会写入本机，也不会改变远端。全部选择后将自动继续同步。",
                "Conflicting items are not written locally or remotely until you decide. Sync continues automatically once all are decided.",
            )
            nodes.append({"type": "text", "muted": True, "text": hook})
            for index, change in enumerate(conflict_changes):
                decision = change.get("decision")
                kind_label = msg("设置", "Setting") if change["kind"] == "config" else msg("插件", "Plugin")
                children = [
                    {"type": "text", "mono": True, "text": kind_label + " · " + self._change_title(change)},
                    {"type": "text", "text": msg("本地：", "Local: ") + self._show(change, "local")},
                    {"type": "text", "text": msg("远端：", "Remote: ") + self._show(change, "remote")},
                ]
                row = []
                for side, suffix, text in (
                    ("local", "l", msg("保留本地", "Keep local")),
                    ("remote", "r", msg("保留远端", "Keep remote")),
                ):
                    action_id = "dec-%d-%s" % (index, suffix)
                    self._actions[(pkey, action_id)] = ("decide", change["key"], side)
                    row.append(
                        {
                            "type": "button",
                            "id": action_id,
                            "text": text,
                            "primary": decision == side,
                            "disabled": bool(decision),
                        }
                    )
                if decision:
                    action_id = "undo-%d" % index
                    self._actions[(pkey, action_id)] = ("decide", change["key"], None)
                    row.append(
                        {"type": "button", "id": action_id, "text": msg("重新选择", "Change choice"), "subtle": True}
                    )
                    children.append(
                        {
                            "type": "text",
                            "tone": "info",
                            "text": msg("已选择：保留本地", "Chosen: keep local")
                            if decision == "local"
                            else msg("已选择：保留远端", "Chosen: keep remote"),
                        }
                    )
                children.append({"type": "box", "direction": "row", "gap": 8, "children": row})
                nodes.append({"type": "box", "style": "card", "children": children})

        # Changes preview.
        if plan.changes:
            nodes.append(
                {
                    "type": "heading",
                    "text": msg("更改预览（%d）" % len(plan.changes), "Changes (%d)" % len(plan.changes)),
                }
            )
            items = []
            for index, change in enumerate(plan.changes):
                items.append(
                    {
                        "id": "c-%d" % index,
                        "text": self._change_title(change) + "  —  " + self._origin_label(change),
                        "detail": self._change_detail(change),
                    }
                )
            tree = {"type": "tree", "id": "changes", "items": items}
            selected_change = None
            if state.selected_change:
                for index, change in enumerate(plan.changes):
                    if "c-%d" % index == state.selected_change:
                        selected_change = change
                        break
            if selected_change is not None:
                tree["selected"] = state.selected_change
            nodes.append(tree)
            nodes.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("点击列表项可查看完整更改内容。", "Select an item to view its full content."),
                }
            )
            if selected_change is not None:
                nodes.append({"type": "heading", "text": msg("更改内容", "Change content")})
                self._append_change_detail(nodes, plan, selected_change, settings)
        elif not conflict_changes:
            nodes.append(
                {
                    "type": "text",
                    "tone": "success",
                    "text": msg(
                        "没有未同步的更改：本机与远端一致。", "No pending changes: local and remote are identical."
                    ),
                }
            )

    # -- change content detail -------------------------------------------

    @staticmethod
    def _clip_text(text, limit):
        if len(text) <= limit:
            return text
        marker = msg("\n…（内容过长，已截断，原长 %d 字符）", "\n… (truncated, %d characters in total)") % len(text)
        return text[: max(0, limit - len(marker))] + marker

    @staticmethod
    def _pretty_json(value):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except Exception:
            return str(value)

    @staticmethod
    def _bytes_size(data):
        if data is None:
            return msg("（无）", "(none)")
        return human_size(len(data))

    def _append_value_block(self, children, label, value, present):
        if not present:
            children.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": label + msg("：（无）", ": (none)"),
                }
            )
            return
        children.append({"type": "text", "text": label + msg("：", ": ")})
        children.append(
            {
                "type": "code",
                "language": "json",
                "text": self._clip_text(self._pretty_json(value), MAX_CONFIG_VALUE_CHARS),
            }
        )

    def _append_config_detail(self, children, change):
        local_present = bool(change.get("localPresent"))
        merged_present = bool(change.get("mergedPresent"))
        self._append_value_block(children, msg("本地当前值", "Local (current)"), change.get("local"), local_present)
        self._append_value_block(
            children, msg("远端快照值", "Remote (snapshot)"), change.get("remote"), bool(change.get("remotePresent"))
        )
        if change.get("basePresent"):
            self._append_value_block(children, msg("上次同步基线", "Last synced base"), change.get("base"), True)
        if change.get("origin") == "conflict":
            decision = change.get("decision")
            if decision in ("local", "remote"):
                label = (
                    msg("已选择：保留本地", "Chosen: keep local")
                    if decision == "local"
                    else msg("已选择：保留远端", "Chosen: keep remote")
                )
                self._append_value_block(children, label, change.get("merged"), merged_present)
        else:
            merged = change.get("merged")
            differs = (merged_present != local_present) or (merged_present and merged != change.get("local"))
            if differs:
                self._append_value_block(
                    children,
                    msg("合并结果（将写入本地）", "Merged result (will be applied locally)"),
                    merged,
                    merged_present,
                )

    def _plugin_state_line(self, label, state):
        if not isinstance(state, dict):
            return label + msg("：（未安装）", ": (not installed)")
        version = state.get("version") or msg("未知版本", "unknown version")
        files = state.get("files")
        count = len(files) if isinstance(files, dict) else 0
        return label + msg("：版本 %s，%d 个文件", ": version %s, %d files") % (version, count)

    @staticmethod
    def _local_plugin_bytes(data_dir, plugin_id, rel, digest):
        try:
            id_parts = safe_rel(plugin_id)
            parts = safe_rel(rel)
        except ValueError:
            return None
        path = os.path.join(data_dir, "plugins", *id_parts, *parts)
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        if digest is not None and sha256_bytes(data) != digest:
            return None
        return data

    @staticmethod
    def _remote_plugin_bytes(plan, plugin_id, rel, digest):
        snapshot = getattr(plan, "snapshot", None)
        files = getattr(snapshot, "files", None) if snapshot is not None else None
        if not isinstance(files, dict):
            return None
        data = files.get("plugins/%s/%s" % (plugin_id, rel))
        if not isinstance(data, bytes):
            return None
        if digest is not None and sha256_bytes(data) != digest:
            return None
        return data

    @staticmethod
    def _diff_lines(left, right, left_name, right_name, limit):
        def split(data):
            if data is None:
                return []
            if b"\x00" in data:
                return None
            try:
                return data.decode("utf-8").splitlines()
            except UnicodeDecodeError:
                return None

        left_lines = split(left)
        right_lines = split(right)
        if left_lines is None or right_lines is None:
            return None
        diff = list(
            difflib.unified_diff(
                left_lines,
                right_lines,
                fromfile=left_name if left is not None else "/dev/null",
                tofile=right_name if right is not None else "/dev/null",
                lineterm="",
            )
        )
        if not diff:
            return ""
        return Ui._clip_text("\n".join(diff), limit)

    def _append_plugin_detail(self, children, plan, change, settings):
        local_state = change.get("local") if change.get("localPresent") else None
        remote_state = change.get("remote") if change.get("remotePresent") else None
        base_state = change.get("base") if change.get("basePresent") else None
        children.append({"type": "text", "text": self._plugin_state_line(msg("本地", "Local"), local_state)})
        children.append({"type": "text", "text": self._plugin_state_line(msg("远端", "Remote"), remote_state)})
        if change.get("basePresent"):
            children.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": self._plugin_state_line(msg("上次同步基线", "Last synced base"), base_state),
                }
            )
        local_files = local_state.get("files") if isinstance(local_state, dict) else {}
        remote_files = remote_state.get("files") if isinstance(remote_state, dict) else {}
        if not isinstance(local_files, dict):
            local_files = {}
        if not isinstance(remote_files, dict):
            remote_files = {}
        changed = [
            rel for rel in sorted(set(local_files) | set(remote_files)) if local_files.get(rel) != remote_files.get(rel)
        ]
        local_version = local_state.get("version") if isinstance(local_state, dict) else None
        remote_version = remote_state.get("version") if isinstance(remote_state, dict) else None
        if not changed:
            children.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("本地与远端的插件文件内容相同。", "Local and remote plugin files are identical."),
                }
            )
            if local_version != remote_version:
                children.append(
                    {
                        "type": "text",
                        "text": msg("仅版本号不同：%s → %s", "Only the version differs: %s → %s")
                        % (local_version or "?", remote_version or "?"),
                    }
                )
            return

        lines = []
        for rel in changed[:MAX_FILES_LISTED]:
            in_local = rel in local_files
            in_remote = rel in remote_files
            if in_remote and not in_local:
                mark = "+ "
            elif in_local and not in_remote:
                mark = "- "
            else:
                mark = "~ "
            lines.append(mark + rel)
        if len(changed) > MAX_FILES_LISTED:
            lines.append(msg("… 还有 %d 个文件", "… and %d more files") % (len(changed) - MAX_FILES_LISTED))
        children.append(
            {
                "type": "text",
                "muted": True,
                "text": msg(
                    "文件差异（本地 → 远端，共 %d 个文件；+ 仅远端有，- 仅本地有，~ 内容不同）",
                    "File changes (local → remote, %d files; + remote only, - local only, ~ changed)",
                )
                % len(changed),
            }
        )
        children.append({"type": "code", "language": "text", "text": "\n".join(lines)})

        plugin_id = change["path"][0]
        data_dir = settings.resolved_data_dir()
        local_label = msg("本地", "local")
        remote_label = msg("远端", "remote")
        blocks = []
        notes = []
        budget = MAX_PLUGIN_DIFF_CHARS
        shown_files = 0
        skipped = 0
        for rel in changed:
            if budget <= 0 or shown_files >= MAX_DIFF_FILES:
                skipped += 1
                continue
            left = None
            right = None
            missing = False
            if rel in local_files:
                left = self._local_plugin_bytes(data_dir, plugin_id, rel, local_files.get(rel))
                if left is None:
                    missing = True
            if rel in remote_files:
                right = self._remote_plugin_bytes(plan, plugin_id, rel, remote_files.get(rel))
                if right is None:
                    missing = True
            if missing:
                note = msg("无法读取 %s 的内容", "Cannot read the content of %s") % rel
                notes.append(note)
                budget -= len(note) + 1
                continue
            if (left is not None and len(left) > MAX_DIFF_FILE_BYTES) or (
                right is not None and len(right) > MAX_DIFF_FILE_BYTES
            ):
                note = msg(
                    "文件过大，未展开差异：%s（本地 %s，远端 %s）",
                    "File too large to show a diff: %s (local %s, remote %s)",
                ) % (rel, self._bytes_size(left), self._bytes_size(right))
                notes.append(note)
                budget -= len(note) + 1
                continue
            text = self._diff_lines(left, right, local_label + "/" + rel, remote_label + "/" + rel, budget)
            if text is None:
                note = msg(
                    "二进制文件 %s：本地 %s，远端 %s",
                    "Binary file %s: local %s, remote %s",
                ) % (rel, self._bytes_size(left), self._bytes_size(right))
                notes.append(note)
                budget -= len(note) + 1
                continue
            if not text:
                continue
            blocks.append(text)
            shown_files += 1
            budget -= len(text) + 1
        if blocks:
            children.append({"type": "code", "language": "diff", "text": "\n".join(blocks)})
        for note in notes[:MAX_FILES_LISTED]:
            children.append({"type": "text", "muted": True, "text": note})
        if len(notes) > MAX_FILES_LISTED:
            children.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("… 还有 %d 条说明", "… and %d more notes") % (len(notes) - MAX_FILES_LISTED),
                }
            )
        if skipped:
            children.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("其余 %d 个文件未展开。", "%d more files are not expanded.") % skipped,
                }
            )

    def _append_change_detail(self, nodes, plan, change, settings):
        kind_label = msg("设置", "Setting") if change["kind"] == "config" else msg("插件", "Plugin")
        children = [
            {"type": "text", "mono": True, "text": "%s · %s" % (kind_label, self._change_title(change))},
            {"type": "text", "muted": True, "text": self._origin_label(change)},
        ]
        if change["kind"] == "config":
            self._append_config_detail(children, change)
        else:
            self._append_plugin_detail(children, plan, change, settings)
        nodes.append({"type": "box", "style": "card", "children": children})

    def _append_history_nodes(self, nodes, state):
        nodes.append({"type": "heading", "text": msg("历史快照", "Snapshot history")})
        if state.history_loading:
            nodes.append(
                {"type": "progress", "kind": "spinner", "text": msg("正在读取历史快照…", "Loading snapshots…")}
            )
            return
        if not state.history:
            nodes.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("远端还没有历史快照。", "There are no snapshots on the remote yet."),
                }
            )
            return
        items = []
        for snapshot in state.history:
            name = snapshot["name"]
            time_text = local_time_text(snapshot.get("time")) if snapshot.get("time") else name
            flags = []
            if snapshot.get("latest"):
                flags.append(msg("最新", "latest"))
            if snapshot.get("encrypted"):
                flags.append(msg("已加密", "encrypted"))
            if snapshot.get("size"):
                flags.append(human_size(snapshot["size"]))
            detail = " · ".join(flags)
            items.append(
                {
                    "id": name,
                    "text": time_text + " · " + (snapshot.get("device") or "?"),
                    "detail": detail,
                    "tooltip": name,
                }
            )
        tree = {"type": "tree", "id": "history-list", "items": items}
        if state.selected_snapshot and any(item["id"] == state.selected_snapshot for item in items):
            tree["selected"] = state.selected_snapshot
        nodes.append(tree)
        selected = state.selected_snapshot
        if not selected:
            nodes.append(
                {
                    "type": "text",
                    "muted": True,
                    "text": msg("在上方选择一个快照以恢复。", "Select a snapshot above to restore it."),
                }
            )
            return
        note = msg(
            "恢复会用所选快照覆盖本机的设置和已安装插件（快照中没有的插件会被移除，被排除的键和插件保持不动），当前状态会先备份。恢复不会删除远端历史；之后执行“立即同步”可把这个版本推送到其他设备。",
            "Restoring overwrites local settings and installed plugins with the snapshot (plugins missing from it are removed; excluded keys and plugins stay untouched); the current state is backed up first. Remote history is not changed; run Sync afterwards to push this version to other devices.",
        )
        if state.confirm_restore:
            nodes.append(
                {
                    "type": "box",
                    "style": "card",
                    "children": [
                        {
                            "type": "text",
                            "tone": "warning",
                            "text": msg("确认恢复快照 %s？" % selected, "Restore snapshot %s?" % selected),
                        },
                        {"type": "text", "muted": True, "text": note},
                        {
                            "type": "box",
                            "direction": "row",
                            "gap": 8,
                            "children": [
                                {
                                    "type": "button",
                                    "id": "restore-confirm",
                                    "text": msg("确认恢复", "Restore"),
                                    "primary": True,
                                },
                                {
                                    "type": "button",
                                    "id": "restore-cancel",
                                    "text": msg("取消", "Cancel"),
                                    "subtle": True,
                                },
                            ],
                        },
                    ],
                }
            )
        else:
            nodes.append(
                {
                    "type": "box",
                    "style": "card",
                    "children": [
                        {"type": "text", "mono": True, "text": selected},
                        {"type": "text", "muted": True, "text": note},
                        {
                            "type": "box",
                            "direction": "row",
                            "gap": 8,
                            "children": [
                                {"type": "button", "id": "restore", "text": msg("恢复此快照", "Restore this snapshot")},
                            ],
                        },
                    ],
                }
            )
