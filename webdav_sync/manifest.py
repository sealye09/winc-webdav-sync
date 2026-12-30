"""Local scanning, snapshot archives and applying merged state to the local Winc data directory."""

import contextlib
import io
import json
import os
import shutil
import zipfile

from . import FORMAT, SyncError, jsonc
from .exclude import apply_filtered, filter_config, plugin_excluded
from .i18n import msg
from .util import atomic_write, safe_rel, sha256_bytes, sha256_file

MAX_FILES = 4096
MAX_TOTAL_BYTES = 96 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 160 * 1024 * 1024
SKIP_DIRS = {"__pycache__", ".git", ".svn"}


def empty_manifest():
    return {"format": FORMAT, "plugins": {}}


def normalize_plugin(version, files):
    return {"version": version, "files": dict(sorted(files.items()))}


def read_plugin_version(folder, files):
    """Best-effort read of the version field from plugin.json inside a plugin folder."""
    if "plugin.json" not in files:
        return None
    try:
        with open(os.path.join(folder, "plugin.json"), "rb") as handle:
            raw = handle.read(256 * 1024)
        parsed = jsonc.loads(raw)
        version = parsed.get("version")
        return version if isinstance(version, str) else None
    except Exception:
        return None


class LocalScan:
    def __init__(self, manifest, config_filtered):
        self.manifest = manifest
        self.config_filtered = config_filtered  # dict or None

    @property
    def config(self):
        return self.config_filtered or {}


def _config_path(data_dir):
    return os.path.join(data_dir, "config.json")


def _plugins_path(data_dir):
    return os.path.join(data_dir, "plugins")


def read_local_config(data_dir):
    """Read config.json as JSONC. Returns (raw_bytes or None, parsed dict or None)."""
    path = _config_path(data_dir)
    if not os.path.isfile(path):
        return None, None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise SyncError(msg("无法读取 %s：%s" % (path, exc), "Cannot read %s: %s" % (path, exc))) from exc
    try:
        parsed = jsonc.loads(raw)
    except Exception as exc:
        raise SyncError(
            msg(
                "%s 不是有效的 JSON 配置：%s" % (path, exc),
                "%s is not valid JSON configuration: %s" % (path, exc),
            )
        ) from exc
    return raw, parsed


def scan_local(data_dir, include_settings, include_plugins, patterns, exclude_plugins):
    """Scan the local Winc data directory into a manifest plus the filtered config."""
    manifest = empty_manifest()
    config_filtered = None
    if include_settings:
        _, parsed = read_local_config(data_dir)
        if parsed is not None:
            filtered = filter_config(parsed, patterns)
            if filtered:
                config_filtered = filtered
                manifest["config"] = {"sha256": jsonc.canonical_hash(filtered)}

    if include_plugins:
        root = _plugins_path(data_dir)
        plugins = {}
        total_bytes = 0
        total_files = 0
        if os.path.isdir(root):
            for entry in sorted(os.listdir(root)):
                if entry.startswith("."):
                    continue
                if plugin_excluded(entry, exclude_plugins):
                    continue
                folder = os.path.join(root, entry)
                if os.path.islink(folder) or not os.path.isdir(folder):
                    continue
                files = {}
                for base, dirs, names in os.walk(folder, followlinks=False):
                    dirs[:] = sorted(
                        d
                        for d in dirs
                        if d not in SKIP_DIRS and not d.startswith(".") and not os.path.islink(os.path.join(base, d))
                    )
                    for name in sorted(names):
                        if name.startswith("."):
                            continue
                        full = os.path.join(base, name)
                        if os.path.islink(full) or not os.path.isfile(full):
                            continue
                        rel = os.path.relpath(full, folder).replace(os.sep, "/")
                        try:
                            safe_rel(rel)
                        except ValueError:
                            continue
                        size = os.path.getsize(full)
                        total_bytes += size
                        total_files += 1
                        if total_files > MAX_FILES:
                            raise SyncError(
                                msg(
                                    "同步的文件超过 %d 个，已停止。请在设置中排除部分插件（excludePlugins）。"
                                    % MAX_FILES,
                                    "More than %d files to sync; exclude some plugins in excludePlugins." % MAX_FILES,
                                )
                            )
                        if total_bytes > MAX_TOTAL_BYTES:
                            raise SyncError(
                                msg(
                                    "同步的数据超过 %d MB，已停止。请在设置中排除部分插件（excludePlugins）。"
                                    % (MAX_TOTAL_BYTES // (1024 * 1024)),
                                    "Data to sync exceeds %d MB; exclude some plugins in excludePlugins."
                                    % (MAX_TOTAL_BYTES // (1024 * 1024)),
                                )
                            )
                        files[rel] = sha256_file(full)
                if files:
                    plugins[entry] = normalize_plugin(read_plugin_version(folder, files), files)
        manifest["plugins"] = plugins
    return LocalScan(manifest, config_filtered)


# -- snapshot archives ------------------------------------------------------


def _zip_entry(name):
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def build_snapshot(manifest, data_dir, config_filtered, passthrough_files=None):
    """Pack the given manifest into ZIP bytes.

    Plugin files are read from the local data directory and verified against the manifest.
    When passthrough_files is given (a mapping "plugins/<id>/<rel>" -> bytes, taken from the
    remote snapshot), plugin files come from there instead; used when plugins are not synced.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            _zip_entry("manifest.json"),
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8"),
        )
        if manifest.get("config"):
            if not isinstance(config_filtered, dict):
                raise SyncError(msg("内部错误：缺少要写入快照的配置", "Internal error: missing config for snapshot"))
            if jsonc.canonical_hash(config_filtered) != manifest["config"]["sha256"]:
                raise SyncError(
                    msg("内部错误：配置哈希与清单不一致", "Internal error: config hash does not match the manifest")
                )
            archive.writestr(
                _zip_entry("config.json"),
                json.dumps(config_filtered, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"),
            )
        for plugin_id, state in sorted((manifest.get("plugins") or {}).items()):
            folder = os.path.join(_plugins_path(data_dir), plugin_id)
            for rel, digest in sorted((state.get("files") or {}).items()):
                entry = "plugins/%s/%s" % (plugin_id, rel)
                if passthrough_files is not None:
                    data = passthrough_files.get(entry)
                    if data is None or sha256_bytes(data) != digest:
                        raise SyncError(
                            msg(
                                "内部错误：无法取得远端快照中的插件文件 %s" % entry,
                                "Internal error: remote plugin file %s is unavailable" % entry,
                            )
                        )
                else:
                    try:
                        parts = safe_rel(rel)
                    except ValueError:
                        raise SyncError(
                            msg("内部错误：无效的文件路径 %s" % rel, "Internal error: bad path %s" % rel)
                        ) from None
                    full = os.path.join(folder, *parts)
                    try:
                        with open(full, "rb") as handle:
                            data = handle.read()
                    except OSError as exc:
                        raise SyncError(
                            msg(
                                "无法读取插件文件 %s/%s：%s" % (plugin_id, rel, exc),
                                "Cannot read plugin file %s/%s: %s" % (plugin_id, rel, exc),
                            )
                        ) from exc
                    if sha256_bytes(data) != digest:
                        raise SyncError(
                            msg(
                                "插件文件在同步期间被修改：%s/%s。请稍后重试。" % (plugin_id, rel),
                                "Plugin file changed during sync: %s/%s. Try again." % (plugin_id, rel),
                            )
                        )
                archive.writestr(_zip_entry(entry), data)
    return buffer.getvalue()


class Snapshot:
    def __init__(self, manifest, config, files):
        self.manifest = manifest
        self.config = config  # dict or None
        self.files = files  # "plugins/<id>/<rel>" -> bytes


def read_snapshot(zip_bytes):
    """Parse and fully verify a snapshot archive."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise SyncError(
            msg("快照文件已损坏（不是有效的 ZIP）", "The snapshot is corrupted (not a valid ZIP)")
        ) from None
    with archive:
        infos = archive.infolist()
        total = sum(info.file_size for info in infos)
        if total > MAX_SNAPSHOT_BYTES or len(infos) > MAX_FILES + 16:
            raise SyncError(msg("快照内容超出大小限制", "The snapshot exceeds the size limits"))
        names = {info.filename: info for info in infos}
        if "manifest.json" not in names:
            raise SyncError(msg("快照缺少 manifest.json", "The snapshot has no manifest.json"))
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except Exception as exc:
            raise SyncError(
                msg("快照的 manifest.json 无效：%s" % exc, "Invalid manifest.json in snapshot: %s" % exc)
            ) from exc
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise SyncError(msg("不支持的快照格式", "Unsupported snapshot format"))

        normalized = {"format": FORMAT, "plugins": {}}
        config = None
        if manifest.get("config"):
            if "config.json" not in names:
                raise SyncError(msg("快照缺少 config.json", "The snapshot has no config.json"))
            try:
                config = jsonc.loads(archive.read("config.json"))
            except Exception as exc:
                raise SyncError(
                    msg("快照中的配置无法解析：%s" % exc, "Cannot parse config in snapshot: %s" % exc)
                ) from exc
            if jsonc.canonical_hash(config) != manifest["config"].get("sha256"):
                raise SyncError(
                    msg("快照校验失败：config.json 哈希不一致", "Snapshot check failed: config.json hash mismatch")
                )
            normalized["config"] = {"sha256": manifest["config"]["sha256"]}

        files = {}
        plugins = manifest.get("plugins") or {}
        if not isinstance(plugins, dict):
            raise SyncError(msg("快照的插件清单无效", "Invalid plugin list in snapshot"))
        for plugin_id, state in plugins.items():
            if not isinstance(plugin_id, str) or "/" in plugin_id or "\\" in plugin_id or plugin_id.startswith("."):
                raise SyncError(msg("快照中的插件标识无效", "Invalid plugin id in snapshot"))
            if not isinstance(state, dict) or not isinstance(state.get("files"), dict):
                raise SyncError(msg("快照的插件清单无效", "Invalid plugin entry in snapshot"))
            clean_files = {}
            for rel, digest in state["files"].items():
                try:
                    safe_rel(rel)
                except ValueError:
                    raise SyncError(msg("快照中的文件路径无效", "Invalid file path in snapshot")) from None
                entry = "plugins/%s/%s" % (plugin_id, rel)
                if entry not in names:
                    raise SyncError(msg("快照缺少文件：%s" % entry, "Snapshot is missing file: %s" % entry))
                data = archive.read(entry)
                if sha256_bytes(data) != digest:
                    raise SyncError(
                        msg("快照校验失败：%s 哈希不一致" % entry, "Snapshot check failed: %s hash mismatch" % entry)
                    )
                files[entry] = data
                clean_files[rel] = digest
            normalized["plugins"][plugin_id] = normalize_plugin(state.get("version"), clean_files)
        return Snapshot(normalized, config, files)


# -- applying merged state to the local data directory ----------------------


def apply_config(data_dir, merged_filtered, patterns, backup_dir):
    """Write the merged config into config.json, keeping excluded local keys. Returns True if changed."""
    raw, parsed = read_local_config(data_dir)
    if parsed is None:
        parsed = {}
    updated = apply_filtered(parsed, merged_filtered, patterns)
    if updated == parsed:
        return False
    if not updated and not merged_filtered and not parsed:
        return False
    os.makedirs(backup_dir, exist_ok=True)
    if raw is not None:
        with open(os.path.join(backup_dir, "config.json"), "wb") as handle:
            handle.write(raw)
    atomic_write(_config_path(data_dir), jsonc.dumps(updated).encode("utf-8"))
    return True


def apply_plugins(
    data_dir, target_plugins, local_plugins, remote_snapshot, backup_dir, staging_root, apply_plugins_enabled=True
):
    """Make the local plugins directory match target_plugins.

    target_plugins: {id: {"version":..., "files": {rel: sha}}} (missing id means delete)
    local_plugins: current local manifest["plugins"]
    Returns a list of (plugin_id, action) where action is "added", "updated" or "removed".
    """
    if not apply_plugins_enabled:
        return []
    applied = []
    root = _plugins_path(data_dir)
    os.makedirs(root, exist_ok=True)
    os.makedirs(staging_root, exist_ok=True)
    for plugin_id in sorted(set(target_plugins) | set(local_plugins)):
        target = target_plugins.get(plugin_id)
        current = local_plugins.get(plugin_id)
        if target == current:
            continue
        target_dir = os.path.join(root, plugin_id)
        old_backup = os.path.join(backup_dir, "plugins", plugin_id)
        staged = None
        if target is not None:
            files = target.get("files") or {}
            staged = os.path.join(staging_root, "plugin-%s-%s" % (plugin_id, os.urandom(4).hex()))
            os.makedirs(staged, exist_ok=True)
            old_files = (current or {}).get("files") or {}
            for rel, digest in sorted(files.items()):
                parts = safe_rel(rel)
                data = None
                if old_files.get(rel) == digest and os.path.isfile(os.path.join(target_dir, *parts)):
                    local_path = os.path.join(target_dir, *parts)
                    try:
                        with open(local_path, "rb") as handle:
                            data = handle.read()
                        if sha256_bytes(data) != digest:
                            data = None
                    except OSError:
                        data = None
                if data is None:
                    key = "plugins/%s/%s" % (plugin_id, rel)
                    if remote_snapshot is None or key not in remote_snapshot.files:
                        raise SyncError(
                            msg(
                                "缺少远端快照中的文件 %s，无法应用更改" % key,
                                "Missing file %s in the remote snapshot" % key,
                            )
                        )
                    data = remote_snapshot.files[key]
                destination = os.path.join(staged, *parts)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                with open(destination, "wb") as handle:
                    handle.write(data)
        # Swap the directories, keeping the previous version in the backup folder.
        moved_old = False
        try:
            if os.path.isdir(target_dir):
                os.makedirs(os.path.dirname(old_backup), exist_ok=True)
                if os.path.exists(old_backup):
                    shutil.rmtree(old_backup, ignore_errors=True)
                shutil.move(target_dir, old_backup)
                moved_old = True
            if staged is not None:
                shutil.move(staged, target_dir)
        except OSError as exc:
            # Try to put the previous directory back before reporting the failure.
            if moved_old and not os.path.isdir(target_dir) and os.path.isdir(old_backup):
                with contextlib.suppress(OSError):
                    shutil.move(old_backup, target_dir)
            if staged and os.path.isdir(staged):
                shutil.rmtree(staged, ignore_errors=True)
            raise SyncError(
                msg(
                    "无法更新插件 %s：%s（该插件的文件可能正被占用，请关闭 Winc 后重试或手动覆盖）" % (plugin_id, exc),
                    "Cannot update plugin %s: %s (files may be in use; try again or update manually)"
                    % (plugin_id, exc),
                )
            ) from exc
        if target is None:
            applied.append((plugin_id, "removed"))
        elif current is None:
            applied.append((plugin_id, "added"))
        else:
            applied.append((plugin_id, "updated"))
    return applied


def prune_backups(backup_root, keep=10):
    try:
        entries = sorted(name for name in os.listdir(backup_root) if os.path.isdir(os.path.join(backup_root, name)))
    except OSError:
        return
    for name in entries[:-keep] if keep > 0 else []:
        shutil.rmtree(os.path.join(backup_root, name), ignore_errors=True)
