"""Sync engine: settings, three-way merge planning, sync, preview, upload, restore and history."""

import contextlib
import os
import socket
from dataclasses import dataclass, field

from . import FORMAT, SyncError, jsonc
from .exclude import DEFAULT_EXCLUDE_KEYS, filter_config, parse_patterns, plugin_excluded
from .i18n import msg
from .manifest import (
    apply_config,
    apply_plugins,
    build_snapshot,
    normalize_plugin,
    read_snapshot,
    scan_local,
)
from .merge import merge_configs, merge_plugins, plugin_actions, same
from .remote import (
    Remote,
    RemoteChanged,
    check_url,
)
from .state import (
    SyncLock,
    SyncLog,
    cleanup_staging,
    load_state,
    new_backup_dir,
    record_last,
    save_state,
    staging_dir,
)
from .util import default_data_dir, default_state_dir, human_size, iso, local_time_text, now_utc, sha256_bytes
from .webdav import WebDAVClient, WebDAVError

MAX_ATTEMPTS = 4
DEFAULT_URL = "https://dav.jianguoyun.com/dav"
DEFAULT_FOLDER = "winc"
DEFAULT_AUTO_INTERVAL = 360


def _as_bool(value, default=True):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def _as_int(value, default, low, high):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def default_exclude_text():
    return "\n".join(DEFAULT_EXCLUDE_KEYS)


@dataclass
class Settings:
    url: str = DEFAULT_URL
    folder: str = DEFAULT_FOLDER
    username: str = ""
    password: str = ""
    passphrase: str = ""
    device_name: str = ""
    data_dir: str = ""
    include_settings: bool = True
    include_plugins: bool = True
    conflict_policy: str = "ask"
    keep_snapshots: int = 20
    auto_check: bool = True
    auto_sync: bool = True
    auto_interval: int = DEFAULT_AUTO_INTERVAL
    exclude_keys: str = field(default_factory=default_exclude_text)
    exclude_plugins: str = ""
    state_dir: str = ""

    @classmethod
    def from_plugin(cls, values, password=None, passphrase=None):
        values = values or {}

        def text(key, default=""):
            value = values.get(key, default)
            return "" if value is None else str(value)

        policy = text("conflictPolicy", "ask").strip().lower()
        if policy not in ("ask", "local", "remote"):
            policy = "ask"
        exclude_keys = values.get("excludeKeys")
        return cls(
            url=text("url", DEFAULT_URL).strip(),
            folder=text("folder", DEFAULT_FOLDER),
            username=text("username"),
            password=password or "",
            passphrase=passphrase or "",
            device_name=text("deviceName").strip(),
            data_dir=text("dataDirectory").strip(),
            include_settings=_as_bool(values.get("includeSettings"), True),
            include_plugins=_as_bool(values.get("includePlugins"), True),
            conflict_policy=policy,
            keep_snapshots=_as_int(values.get("keepSnapshots"), 20, 1, 100),
            auto_check=_as_bool(values.get("autoCheck"), True),
            auto_sync=_as_bool(values.get("autoSync"), True),
            auto_interval=_as_int(values.get("autoInterval"), DEFAULT_AUTO_INTERVAL, 1, 1440),
            exclude_keys=default_exclude_text() if exclude_keys is None else str(exclude_keys),
            exclude_plugins=text("excludePlugins"),
            state_dir=text("stateDirectory").strip(),
        )

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ

        def get(name, default=None):
            value = env.get("WDS_" + name)
            return default if value is None else value

        policy = get("CONFLICT_POLICY", "ask").strip().lower()
        if policy not in ("ask", "local", "remote"):
            policy = "ask"
        exclude_keys = get("EXCLUDE_KEYS")
        return cls(
            url=get("URL", DEFAULT_URL).strip(),
            folder=get("FOLDER", DEFAULT_FOLDER),
            username=get("USERNAME", ""),
            password=get("PASSWORD", ""),
            passphrase=get("PASSPHRASE", ""),
            device_name=get("DEVICE_NAME", "").strip(),
            data_dir=get("DATA_DIR", "").strip(),
            include_settings=_as_bool(get("INCLUDE_SETTINGS"), True),
            include_plugins=_as_bool(get("INCLUDE_PLUGINS"), True),
            conflict_policy=policy,
            keep_snapshots=_as_int(get("KEEP_SNAPSHOTS"), 20, 1, 100),
            auto_check=_as_bool(get("AUTO_CHECK"), True),
            auto_sync=_as_bool(get("AUTO_SYNC"), True),
            auto_interval=_as_int(get("AUTO_INTERVAL"), DEFAULT_AUTO_INTERVAL, 1, 1440),
            exclude_keys=default_exclude_text() if exclude_keys is None else exclude_keys,
            exclude_plugins=get("EXCLUDE_PLUGINS", ""),
            state_dir=get("STATE_DIR", "").strip(),
        )

    # -- derived values --------------------------------------------------

    def resolved_url(self):
        """Base URL with the sync folder appended (e.g. https://dav.jianguoyun.com/dav/winc/)."""
        base = self.url.strip()
        folder = self.folder.strip().strip("/")
        if not base or not folder:
            return base
        trimmed = base.rstrip("/")
        if trimmed.endswith("/" + folder):
            return trimmed + "/"
        return trimmed + "/" + folder + "/"

    def key_patterns(self):
        return parse_patterns(self.exclude_keys)

    def plugin_patterns(self):
        return parse_patterns(self.exclude_plugins)

    def resolved_data_dir(self):
        path = self.data_dir.strip()
        if path:
            return os.path.expanduser(path)
        return default_data_dir()

    def resolved_state_dir(self):
        if self.state_dir:
            return os.path.abspath(os.path.expanduser(self.state_dir))
        return default_state_dir()

    def resolved_device_name(self):
        name = self.device_name.strip()
        if name:
            return name[:64]
        try:
            host = socket.gethostname()
        except OSError:
            host = ""
        return (host or "device")[:64]

    def configured(self):
        return bool(self.url.strip() and self.username.strip() and self.password)

    def validate(self):
        check_url(self.resolved_url())
        if not self.include_settings and not self.include_plugins:
            raise SyncError(
                msg(
                    "设置中“同步设置”和“同步插件”都未开启，没有可同步的内容",
                    "Both 'sync settings' and 'sync plugins' are disabled; nothing to sync",
                )
            )


class Plan:
    """Result of comparing local, base and remote. Building a plan reads only."""

    def __init__(self):
        self.latest = None  # Latest or None
        self.snapshot = None  # manifest.Snapshot or None
        self.state = None
        self.local = None
        self.local_config = {}
        self.local_plugins = {}
        self.base_config = {}
        self.base_plugins = {}
        self.remote_config = {}
        self.remote_plugins = {}
        self.merged_config = {}
        self.merged_plugins = {}
        self.conflicts = []
        self.changes = []
        self.desired_manifest = None
        self.remote_manifest = None
        self.plugin_diff = []
        self.config_will_change = False

    @property
    def upload_needed(self):
        if self.latest is None or self.snapshot is None:
            return True
        if self.desired_manifest is None or self.remote_manifest is None:
            return True
        return jsonc.canonical(self.desired_manifest) != jsonc.canonical(self.remote_manifest)

    @property
    def local_changes(self):
        return self.config_will_change or bool(self.plugin_diff)

    @property
    def remote_changed(self):
        """Whether the remote snapshot differs from the base we last synced with."""
        base = (self.state or {}).get("base") if self.state else None
        if not base:
            return self.latest is not None
        base_plugins = (base.get("manifest") or {}).get("plugins") or {}
        base_manifest = {"format": FORMAT, "plugins": base_plugins}
        if base.get("config"):
            base_manifest["config"] = {"sha256": jsonc.canonical_hash(base["config"])}
        return jsonc.canonical(self.remote_manifest) != jsonc.canonical(base_manifest)


class SyncResult:
    def __init__(
        self, status, message, snapshot=None, uploaded=False, remote=None, applied=None, changes=None, conflicts=None
    ):
        self.status = status
        self.message = message
        self.snapshot = snapshot
        self.uploaded = uploaded
        self.remote = remote
        self.applied = applied or {"config": False, "plugins": []}
        self.changes = changes or []
        self.conflicts = conflicts or []

    def as_dict(self):
        return {
            "status": self.status,
            "message": self.message,
            "snapshot": self.snapshot,
            "uploaded": self.uploaded,
            "remote": self.remote,
            "applied": self.applied,
            "changes": self.changes,
            "conflicts": self.conflicts,
        }


class Engine:
    def __init__(self, settings, log=None):
        self.settings = settings
        self.state_dir = settings.resolved_state_dir()
        self.data_dir = settings.resolved_data_dir()
        self.log = log or SyncLog(self.state_dir)
        self.on_progress = None

    # -- helpers ---------------------------------------------------------

    def _progress(self, text):
        with contextlib.suppress(Exception):
            self.log.write(text)
        if self.on_progress:
            with contextlib.suppress(Exception):
                self.on_progress(text)

    def make_client(self):
        return WebDAVClient(
            check_url(self.settings.resolved_url()),
            self.settings.username,
            self.settings.password,
            timeout=30,
        )

    def make_remote(self, client):
        return Remote(client, self.settings.passphrase)

    def _check_data_dir(self):
        if not os.path.isdir(self.data_dir):
            raise SyncError(
                msg(
                    "找不到 Winc 数据目录：%s（可在插件设置中填写“Winc 数据目录”）" % self.data_dir,
                    "Winc data directory not found: %s (set 'Winc data directory' in the settings)" % self.data_dir,
                )
            )

    def _scan_local(self):
        return scan_local(
            self.data_dir,
            self.settings.include_settings,
            self.settings.include_plugins,
            self.settings.key_patterns(),
            self.settings.plugin_patterns(),
        )

    @staticmethod
    def _raw_remote(snapshot):
        """All content of a remote snapshot that belongs to the synced areas, without local filters."""
        if snapshot is None:
            return {}, {}
        config = snapshot.config if isinstance(snapshot.config, dict) else {}
        plugins = {}
        for pid, state in snapshot.manifest.get("plugins", {}).items():
            plugins[pid] = normalize_plugin(state.get("version"), state.get("files", {}))
        return config, plugins

    @staticmethod
    def _filter_remote(snapshot, settings):
        """The part of a remote snapshot this device syncs, after applying its own exclusions."""
        raw_config, raw_plugins = Engine._raw_remote(snapshot)
        key_patterns = settings.key_patterns()
        plugin_patterns = settings.plugin_patterns()
        if settings.include_settings:
            config = filter_config(raw_config, key_patterns) if raw_config else {}
        else:
            # Settings are not synced on this device: keep the remote settings as they are.
            config = raw_config
        if settings.include_plugins:
            plugins = {pid: st for pid, st in raw_plugins.items() if not plugin_excluded(pid, plugin_patterns)}
        else:
            # Plugins are not synced on this device: keep the remote plugins as they are.
            plugins = raw_plugins
        return config, plugins

    def _load_remote(self, remote):
        latest = remote.get_latest()
        snapshot = None
        if latest is not None:
            raw = remote.fetch_snapshot(latest)
            snapshot = read_snapshot(raw)
        return latest, snapshot

    def _build_plan(self, latest, snapshot, decisions):
        settings = self.settings
        plan = Plan()
        plan.latest = latest
        plan.snapshot = snapshot
        state = load_state(self.state_dir)
        plan.state = state
        base = state.get("base")
        key_patterns = settings.key_patterns()
        plugin_patterns = settings.plugin_patterns()

        plan.local = self._scan_local()
        plan.local_config = plan.local.config if settings.include_settings else {}
        plan.local_plugins = plan.local.manifest.get("plugins", {}) if settings.include_plugins else {}

        if base:
            base_config = base.get("config")
            plan.base_config = filter_config(base_config, key_patterns) if base_config else {}
            base_plugins = base.get("manifest", {}).get("plugins", {}) or {}
            plan.base_plugins = {}
            for pid, st in base_plugins.items():
                if not isinstance(st, dict) or plugin_excluded(pid, plugin_patterns):
                    continue
                plan.base_plugins[pid] = normalize_plugin(st.get("version"), st.get("files", {}) or {})

        plan.remote_config, plan.remote_plugins = self._filter_remote(snapshot, settings)

        if settings.include_settings:
            plan.merged_config, config_conflicts, config_changes = merge_configs(
                plan.base_config, plan.local_config, plan.remote_config, settings.conflict_policy, decisions
            )
        else:
            # Not synced on this device: pass the remote settings through untouched.
            plan.merged_config, config_conflicts, config_changes = plan.remote_config, [], []
        if settings.include_plugins:
            plan.merged_plugins, plugin_conflicts, plugin_changes = merge_plugins(
                plan.base_plugins, plan.local_plugins, plan.remote_plugins, settings.conflict_policy, decisions
            )
        else:
            # Not synced on this device: pass the remote plugins through untouched.
            plan.merged_plugins, plugin_conflicts, plugin_changes = plan.remote_plugins, [], []
        plan.conflicts = config_conflicts + plugin_conflicts
        plan.changes = config_changes + plugin_changes

        plan.config_will_change = bool(settings.include_settings and not same(plan.merged_config, plan.local_config))
        if settings.include_plugins:
            plan.plugin_diff = plugin_actions(plan.local_plugins, plan.merged_plugins)
        plan.desired_manifest = self._manifest_for(plan.merged_config, plan.merged_plugins)
        plan.remote_manifest = self._manifest_for(plan.remote_config, plan.remote_plugins)
        return plan

    @staticmethod
    def _manifest_for(config, plugins):
        manifest = {"format": FORMAT, "plugins": dict(plugins)}
        if config:
            manifest["config"] = {"sha256": jsonc.canonical_hash(config)}
        return manifest

    # -- operations ------------------------------------------------------

    def test_connection(self):
        client = self.make_client()
        try:
            client.propfind("", "0")
            exists = True
        except WebDAVError as exc:
            if exc.status != 404:
                raise
            exists = False
        notes = []
        if not exists:
            notes.append(
                msg(
                    "远端目录尚不存在，首次同步时会自动创建",
                    "The remote folder does not exist yet; it will be created on the first sync",
                )
            )
        remote = self.make_remote(client)
        latest = None
        try:
            latest = remote.get_latest()
        except SyncError:
            latest = None
        if latest is not None:
            if latest.data.get("encrypted") and not self.settings.passphrase:
                notes.append(
                    msg(
                        "远端快照已加密，需要填写加密口令（passphrase）",
                        "The remote snapshot is encrypted; a passphrase is required",
                    )
                )
            else:
                notes.append(
                    msg(
                        "远端最新快照：%s（%s，%s）"
                        % (
                            local_time_text(latest.data.get("time")),
                            latest.data.get("device") or "?",
                            human_size(latest.data.get("size")),
                        ),
                        "Remote latest snapshot: %s (%s, %s)"
                        % (
                            local_time_text(latest.data.get("time")),
                            latest.data.get("device") or "?",
                            human_size(latest.data.get("size")),
                        ),
                    )
                )
        else:
            notes.append(msg("远端还没有快照", "No snapshots on the remote yet"))
        message = msg("连接成功。", "Connection OK. ") + " ".join(notes)
        return {"ok": True, "message": message, "exists": exists, "latest": latest.data if latest else None}

    def check(self, decisions=None):
        """Build the plan without touching local files or creating remote folders."""
        self.settings.validate()
        self._check_data_dir()
        client = self.make_client()
        remote = self.make_remote(client)
        self._progress(msg("检查远端状态…", "Checking remote state…"))
        latest, snapshot = self._load_remote(remote)
        return self._build_plan(latest, snapshot, decisions or {})

    def sync(self, decisions=None):
        settings = self.settings
        settings.validate()
        self._check_data_dir()
        decisions = decisions or {}
        lock = SyncLock(self.state_dir)
        lock.acquire()
        try:
            cleanup_staging(self.state_dir)
            state = load_state(self.state_dir)
            client = self.make_client()
            remote = self.make_remote(client)
            attempt = 0
            while True:
                attempt += 1
                self._progress(msg("读取远端最新快照…", "Fetching the latest remote snapshot…"))
                latest, snapshot = self._load_remote(remote)
                plan = self._build_plan(latest, snapshot, decisions)
                state = plan.state

                if plan.conflicts:
                    message = msg(
                        "发现 %d 处冲突，请先在“同步”页面选择保留本地或远端版本" % len(plan.conflicts),
                        "%d conflict(s) found; choose local or remote for each in the Sync page" % len(plan.conflicts),
                    )
                    record_last(self.state_dir, state, "conflict", message)
                    self._progress(message)
                    return SyncResult(
                        "conflict",
                        message,
                        remote=self._remote_info(latest),
                        changes=plan.changes,
                        conflicts=plan.conflicts,
                    )

                # 1. Apply merged state to local files when needed.
                applied = {"config": False, "plugins": []}
                if plan.local_changes:
                    self._apply_local(plan, snapshot)
                    applied["config"] = plan.config_will_change
                    applied["plugins"] = [
                        {"id": pid, "action": action, "version": version} for pid, action, version in plan.plugin_diff
                    ]

                # 2. Upload a new snapshot when the remote is missing or outdated.
                uploaded = False
                snapshot_name = latest.name if latest else None
                if plan.upload_needed:
                    self._progress(msg("打包并上传快照…", "Packing and uploading a snapshot…"))
                    try:
                        snapshot_name = self._upload_state(remote, plan, latest, state)
                        uploaded = True
                    except RemoteChanged as exc:
                        self._progress(
                            msg(
                                "远端刚刚被其他设备更新，重新合并…",
                                "The remote was just updated by another device; merging again…",
                            )
                        )
                        if attempt >= MAX_ATTEMPTS:
                            raise SyncError(
                                msg(
                                    "远端在同步期间持续被其他设备更新，请稍后重试",
                                    "The remote keeps changing during sync; please try again later",
                                )
                            ) from exc
                        continue
                else:
                    # Local matches the remote snapshot: remember the remote snapshot as the new base.
                    self._save_base(
                        latest.name, latest.data.get("sha256", ""), plan.remote_manifest, plan.remote_config or None
                    )

                # 3. Bookkeeping.
                if uploaded and snapshot_name:
                    self._progress(msg("登记设备并清理旧快照…", "Registering device and pruning old snapshots…"))
                    remote.register_device(settings.resolved_device_name(), snapshot_name)
                    protect = [snapshot_name]
                    with contextlib.suppress(Exception):
                        remote.prune(settings.keep_snapshots, protect=protect)
                    message = self._ok_message(applied, snapshot_name)
                else:
                    if applied["config"] or applied["plugins"]:
                        message = self._pulled_message(applied)
                    else:
                        message = msg("已是最新，没有需要同步的更改", "Already up to date; nothing to sync")
                state = load_state(self.state_dir)
                record_last(self.state_dir, state, "ok", message, snapshot_name)
                self._progress(message)
                return SyncResult(
                    "ok",
                    message,
                    snapshot=snapshot_name,
                    uploaded=uploaded,
                    remote=self._remote_info(latest),
                    applied=applied,
                    changes=plan.changes,
                    conflicts=[],
                )
        except Exception as exc:
            state = load_state(self.state_dir)
            known = isinstance(exc, (SyncError, WebDAVError))
            message = str(exc) if known else msg("同步失败：%s" % exc, "Sync failed: %s" % exc)
            record_last(self.state_dir, state, "error", message)
            self._progress(msg("失败：", "Failed: ") + message)
            raise
        finally:
            lock.release()

    def _apply_local(self, plan, snapshot):
        backup = new_backup_dir(self.state_dir, "sync")
        stage = staging_dir(self.state_dir)
        if plan.plugin_diff:
            self._progress(msg("正在更新本地插件…", "Updating local plugins…"))
            apply_plugins(
                self.data_dir,
                plan.merged_plugins,
                plan.local_plugins,
                snapshot,
                backup,
                stage,
                apply_plugins_enabled=self.settings.include_plugins,
            )
        if plan.config_will_change:
            self._progress(msg("正在更新本地设置…", "Updating local settings…"))
            apply_config(self.data_dir, plan.merged_config, self.settings.key_patterns(), backup)
        cleanup_staging(self.state_dir)
        self._progress(msg("本地备份已保存到 %s" % backup, "Local backup saved to %s" % backup))

    def _upload_state(self, remote, plan, latest, state):
        manifest = plan.desired_manifest
        passthrough = None
        if not self.settings.include_plugins:
            # Plugins are not synced here: the remote plugin files are copied into the new snapshot.
            passthrough = plan.snapshot.files if plan.snapshot is not None else {}
        zip_bytes = build_snapshot(manifest, self.data_dir, plan.merged_config or None, passthrough)
        blob, encrypted = remote.encode(zip_bytes)
        name = remote_snapshot_name(self.settings.resolved_device_name(), encrypted)
        remote.ensure_layout()
        remote.upload_snapshot(name, blob)
        data = {
            "format": FORMAT,
            "latest": name,
            "sha256": sha256_bytes(blob),
            "size": len(blob),
            "device": self.settings.resolved_device_name(),
            "time": iso(now_utc()),
            "encrypted": encrypted,
        }
        try:
            remote.put_latest(data, latest)
        except Exception:
            with contextlib.suppress(Exception):
                remote.delete_snapshot(name)
            raise
        self._save_base(name, data["sha256"], manifest, plan.merged_config or None)
        return name

    def _save_base(self, snapshot_name, sha, manifest, config):
        state = load_state(self.state_dir)
        state["base"] = {
            "snapshot": snapshot_name,
            "sha256": sha,
            "manifest": manifest,
            "config": config,
            "savedAt": iso(now_utc()),
        }
        save_state(self.state_dir, state)

    def _remote_info(self, latest):
        if latest is None:
            return None
        return {
            "snapshot": latest.name,
            "device": latest.data.get("device"),
            "time": latest.data.get("time"),
            "encrypted": bool(latest.data.get("encrypted")),
        }

    @staticmethod
    def _describe_applied(applied):
        parts = []
        if applied.get("config"):
            parts.append(msg("设置已更新", "settings updated"))
        plugins = applied.get("plugins") or []
        if plugins:
            names = {
                "added": msg("新增", "added"),
                "updated": msg("更新", "updated"),
                "removed": msg("移除", "removed"),
            }
            parts.append(
                msg("插件：", "plugins: ")
                + ", ".join("%s (%s)" % (item["id"], names.get(item["action"], item["action"])) for item in plugins)
            )
        return parts

    def _ok_message(self, applied, snapshot_name):
        parts = self._describe_applied(applied)
        head = msg("同步完成，已上传快照 %s" % snapshot_name, "Sync complete; uploaded snapshot %s" % snapshot_name)
        if parts:
            return head + msg("；本地", "; local ") + msg("，", ", ").join(parts)
        return head

    def _pulled_message(self, applied):
        parts = self._describe_applied(applied)
        return msg("已从远端更新：", "Updated from remote: ") + msg("，", ", ").join(parts)

    # -- force upload ----------------------------------------------------

    def upload(self):
        """Upload the local state as the new remote latest, overwriting the remote pointer."""
        settings = self.settings
        settings.validate()
        self._check_data_dir()
        lock = SyncLock(self.state_dir)
        lock.acquire()
        try:
            state = load_state(self.state_dir)
            client = self.make_client()
            remote = self.make_remote(client)
            self._progress(msg("准备强制上传本地状态…", "Preparing to upload the local state…"))
            remote.ensure_layout()
            local = self._scan_local()
            config = local.config if settings.include_settings else {}
            manifest = local.manifest
            if not settings.include_settings:
                manifest.pop("config", None)
            if not settings.include_plugins:
                manifest["plugins"] = {}
            latest = remote.get_latest()
            zip_bytes = build_snapshot(manifest, self.data_dir, config or None)
            blob, encrypted = remote.encode(zip_bytes)
            name = remote_snapshot_name(settings.resolved_device_name(), encrypted)
            remote.upload_snapshot(name, blob)
            data = {
                "format": FORMAT,
                "latest": name,
                "sha256": sha256_bytes(blob),
                "size": len(blob),
                "device": settings.resolved_device_name(),
                "time": iso(now_utc()),
                "encrypted": encrypted,
            }
            try:
                remote.put_latest(data, latest)
            except RemoteChanged as exc:
                with contextlib.suppress(Exception):
                    remote.delete_snapshot(name)
                raise SyncError(
                    msg(
                        "上传期间远端已被其他设备更新，强制上传已取消。请先执行同步。",
                        "The remote was updated by another device during upload; the upload was cancelled. Run a sync first.",
                    )
                ) from exc
            except Exception:
                with contextlib.suppress(Exception):
                    remote.delete_snapshot(name)
                raise
            self._save_base(
                name, data["sha256"], manifest, (local.config if settings.include_settings else None) or None
            )
            remote.register_device(settings.resolved_device_name(), name)
            protect = [name]
            with contextlib.suppress(Exception):
                remote.prune(settings.keep_snapshots, protect=protect)
            message = msg("已强制上传本地状态（快照 %s）" % name, "Uploaded the local state (snapshot %s)" % name)
            state = load_state(self.state_dir)
            record_last(self.state_dir, state, "ok", message, name)
            self._progress(message)
            return SyncResult("ok", message, snapshot=name, uploaded=True, remote=self._remote_info(latest))
        finally:
            lock.release()

    # -- history and restore ---------------------------------------------

    def list_history(self):
        settings = self.settings
        check_url(settings.resolved_url())
        client = self.make_client()
        remote = self.make_remote(client)
        latest = remote.get_latest()
        snapshots = []
        try:
            snapshots = remote.list_snapshots()
        except WebDAVError as exc:
            if exc.status != 404:
                raise
        for item in snapshots:
            item["latest"] = bool(latest is not None and latest.name == item["name"])
        # The current snapshot first, then newest first.
        snapshots.sort(key=lambda item: 0 if item["latest"] else 1)
        return {"latest": latest.data if latest else None, "snapshots": snapshots}

    def _apply_remote_snapshot(self, remote, snapshot_name, backup_kind):
        """Download a remote snapshot and overwrite local settings/plugins with it."""
        settings = self.settings
        self._progress(msg("下载快照 %s…" % snapshot_name, "Downloading snapshot %s…" % snapshot_name))
        zip_bytes = remote.download_snapshot(snapshot_name)
        snapshot = read_snapshot(zip_bytes)
        remote_config, remote_plugins = self._filter_remote(snapshot, settings)
        local = self._scan_local()
        local_plugins = local.manifest.get("plugins", {}) if settings.include_plugins else {}
        target_plugins = remote_plugins if settings.include_plugins else {}
        diff = plugin_actions(local_plugins, target_plugins) if settings.include_plugins else []
        config_target = remote_config if (settings.include_settings and snapshot.config is not None) else None
        config_changed = bool(
            config_target is not None and not same(config_target, local.config if settings.include_settings else {})
        )
        applied = {"config": False, "plugins": []}
        backup = None
        if diff or config_changed:
            backup = new_backup_dir(self.state_dir, backup_kind)
            if diff:
                apply_plugins(
                    self.data_dir,
                    target_plugins,
                    local_plugins,
                    snapshot,
                    backup,
                    staging_dir(self.state_dir),
                    apply_plugins_enabled=True,
                )
                applied["plugins"] = [
                    {"id": pid, "action": action, "version": version} for pid, action, version in diff
                ]
            if config_changed:
                apply_config(self.data_dir, config_target, settings.key_patterns(), backup)
                applied["config"] = True
            cleanup_staging(self.state_dir)
        return snapshot, remote_config, remote_plugins, applied, backup

    def restore(self, snapshot_name):
        """Apply a remote snapshot to the local data directory (settings and/or plugins)."""
        settings = self.settings
        settings.validate()
        self._check_data_dir()
        lock = SyncLock(self.state_dir)
        lock.acquire()
        try:
            client = self.make_client()
            remote = self.make_remote(client)
            _snapshot, _config, _plugins, applied, backup = self._apply_remote_snapshot(
                remote, snapshot_name, "restore"
            )
            if applied["config"] or applied["plugins"]:
                parts = self._describe_applied(applied)
                message = msg(
                    "已恢复快照 %s：%s。如需让其他设备也使用此版本，请执行“同步”。"
                    % (snapshot_name, msg("，", ", ").join(parts)),
                    "Restored snapshot %s: %s. Run Sync to push this version to other devices."
                    % (snapshot_name, ", ".join(parts)),
                )
            else:
                message = msg(
                    "快照 %s 与本地当前状态一致，无需恢复" % snapshot_name,
                    "Snapshot %s already matches the local state; nothing to restore" % snapshot_name,
                )
            if backup and (applied["config"] or applied["plugins"]):
                message += msg("（原状态已备份到 %s）" % backup, " (previous state backed up to %s)" % backup)
            self._progress(message)
            return SyncResult("ok", message, snapshot=snapshot_name, applied=applied)
        finally:
            lock.release()

    def pull_latest(self):
        """Overwrite local settings and plugins with the remote latest snapshot."""
        settings = self.settings
        settings.validate()
        self._check_data_dir()
        lock = SyncLock(self.state_dir)
        lock.acquire()
        try:
            client = self.make_client()
            remote = self.make_remote(client)
            self._progress(msg("读取远端最新快照…", "Fetching the latest remote snapshot…"))
            latest = remote.get_latest()
            if latest is None:
                raise SyncError(msg("远端还没有快照，无法拉取", "There is no snapshot on the remote to pull yet"))
            snapshot_name = latest.name
            _snapshot, remote_config, remote_plugins, applied, backup = self._apply_remote_snapshot(
                remote, snapshot_name, "pull"
            )
            # Local now matches the remote latest, so remember it as the new sync base.
            self._save_base(
                snapshot_name,
                latest.data.get("sha256", ""),
                self._manifest_for(remote_config, remote_plugins),
                remote_config or None,
            )
            if applied["config"] or applied["plugins"]:
                parts = self._describe_applied(applied)
                message = msg(
                    "已拉取远端最新快照 %s：%s" % (snapshot_name, msg("，", ", ").join(parts)),
                    "Pulled the latest remote snapshot %s: %s" % (snapshot_name, ", ".join(parts)),
                )
                if backup:
                    message += msg("（原状态已备份到 %s）" % backup, " (previous state backed up to %s)" % backup)
            else:
                message = msg(
                    "远端最新快照 %s 与本地当前状态一致，无需拉取" % snapshot_name,
                    "The latest remote snapshot %s already matches the local state; nothing to pull" % snapshot_name,
                )
            state = load_state(self.state_dir)
            record_last(self.state_dir, state, "ok", message, snapshot_name)
            self._progress(message)
            return SyncResult("ok", message, snapshot=snapshot_name, applied=applied)
        except Exception as exc:
            state = load_state(self.state_dir)
            known = isinstance(exc, (SyncError, WebDAVError))
            message = str(exc) if known else msg("拉取失败：%s" % exc, "Pull failed: %s" % exc)
            record_last(self.state_dir, state, "error", message)
            self._progress(msg("失败：", "Failed: ") + message)
            raise
        finally:
            lock.release()


def remote_snapshot_name(device, encrypted):
    from .remote import make_snapshot_name

    return make_snapshot_name(device, encrypted)
