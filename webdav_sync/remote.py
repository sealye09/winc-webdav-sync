"""Sync protocol on top of the WebDAV client.

Remote layout below the configured base URL:
  latest.json            pointer to the newest snapshot (format, latest, sha256, size, device, time, encrypted)
  snapshots/<name>.zip[.enc]  snapshot archives (optionally encrypted)
  devices.json           best-effort list of devices that synced
"""

import contextlib
import json
import os
import re
from typing import Any

from . import FORMAT, SyncError
from .crypto import CryptoError, decrypt_blob, encrypt_blob
from .i18n import msg
from .util import iso, parse_iso, safe_name, sanitize_name, sha256_bytes
from .webdav import WebDAVError

LATEST = "latest.json"
DEVICES = "devices.json"
SNAPSHOTS = "snapshots/"
MAGIC = b"WDS1"
MAX_SNAPSHOT_DOWNLOAD = 170 * 1024 * 1024
AAD = b"winc-webdav-sync"
NAME_RE = re.compile(r"^(\d{8}-\d{6})-([A-Za-z0-9_-]+)-([0-9a-f]{4})\.zip(\.enc)?$")


class RemoteChanged(SyncError):
    """The remote latest.json changed while we were preparing our upload (HTTP 412)."""


def parse_snapshot_name(name):
    """Return (datetime or None, device, encrypted) for a snapshot file name."""
    match = NAME_RE.match(name or "")
    if not match:
        return None, "?", (name or "").endswith(".enc")
    stamp = match.group(1)
    try:
        import datetime

        moment = datetime.datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        moment = None
    return moment, match.group(2), bool(match.group(4))


def make_snapshot_name(device, encrypted):
    from .util import now_utc

    moment = now_utc().strftime("%Y%m%d-%H%M%S")
    return "%s-%s-%s.zip%s" % (
        moment,
        sanitize_name(device, 24),
        os.urandom(2).hex(),
        ".enc" if encrypted else "",
    )


class Latest:
    def __init__(self, data, etag):
        self.data = data
        self.etag = etag

    @property
    def name(self):
        return self.data["latest"]


def _valid_latest(data):
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        return False
    if not isinstance(data.get("latest"), str) or not safe_name(data["latest"]):
        return False
    return not (not isinstance(data.get("sha256"), str) or len(data["sha256"]) != 64)


class Remote:
    def __init__(self, client, passphrase=""):
        self.client = client
        self.passphrase = passphrase or ""

    # -- pointer ---------------------------------------------------------

    def ensure_layout(self):
        """Create the base folder and snapshots/ on the server if they do not exist yet."""
        self.client.ensure_dir(SNAPSHOTS.rstrip("/"))

    def get_latest(self):
        result = self.client.get(LATEST)
        if result is None:
            return None
        body, etag = result
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise SyncError(
                msg(
                    "远端的 latest.json 无法解析，可能不是本插件创建的同步目录",
                    "The remote latest.json is unreadable; this folder may not belong to this plugin",
                )
            ) from exc
        if not _valid_latest(data):
            raise SyncError(msg("远端的 latest.json 格式不受支持", "The remote latest.json has an unsupported format"))
        return Latest(data, etag)

    def put_latest(self, data, expected):
        """Upload latest.json. expected is the Latest we based on, or None when it did not exist."""
        body = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")
        if expected is None:
            try:
                self.client.put(LATEST, body, if_none_match=True)
                return
            except WebDAVError as exc:
                if exc.status != 412:
                    raise
                # Some servers do not support If-None-Match; compare content before overwriting.
                current = self.get_latest()
                if current is not None:
                    raise RemoteChanged() from exc
                self.client.put(LATEST, body)
                return
        etag = expected.etag
        if etag and not etag.startswith("W/"):
            try:
                self.client.put(LATEST, body, if_match=etag)
                return
            except WebDAVError as exc:
                if exc.status != 412:
                    raise
                raise RemoteChanged() from exc
        # No strong ETag available: guard with a content comparison right before writing.
        current = self.get_latest()
        if current is None:
            if expected is not None:
                raise RemoteChanged()
        elif current.data.get("latest") != expected.data.get("latest") or current.data.get(
            "sha256"
        ) != expected.data.get("sha256"):
            raise RemoteChanged()
        try:
            self.client.put(LATEST, body, if_match=etag or None)
        except WebDAVError as exc:
            if exc.status == 412:
                raise RemoteChanged() from exc
            raise

    # -- snapshots -------------------------------------------------------

    def encode(self, zip_bytes):
        if self.passphrase:
            return encrypt_blob(self.passphrase, zip_bytes, AAD), True
        return zip_bytes, False

    def decode(self, blob):
        if blob[:4] == MAGIC:
            if not self.passphrase:
                raise SyncError(
                    msg(
                        "远端快照已加密，请在设置中填写加密口令（passphrase）",
                        "The remote snapshot is encrypted; set the passphrase in the settings",
                    )
                )
            try:
                return decrypt_blob(self.passphrase, blob, AAD)
            except CryptoError:
                raise SyncError(
                    msg(
                        "解密失败：加密口令不正确，或快照已损坏",
                        "Decryption failed: wrong passphrase or corrupted snapshot",
                    )
                ) from None
        return blob

    def download_snapshot(self, name):
        if not safe_name(name):
            raise SyncError(msg("快照名称无效", "Invalid snapshot name"))
        result = self.client.get(SNAPSHOTS + name)
        if result is None:
            raise SyncError(msg("远端快照 %s 不存在" % name, "Remote snapshot %s does not exist" % name))
        blob = result[0]
        if len(blob) > MAX_SNAPSHOT_DOWNLOAD:
            raise SyncError(msg("远端快照过大", "The remote snapshot is too large"))
        return self.decode(blob)

    def fetch_snapshot(self, latest):
        """Download and verify the snapshot referenced by a latest.json record."""
        if latest.data.get("encrypted") and not self.passphrase:
            raise SyncError(
                msg(
                    "远端快照已加密，请在设置中填写加密口令（passphrase）",
                    "The remote snapshot is encrypted; set the passphrase in the settings",
                )
            )
        result = self.client.get(SNAPSHOTS + latest.name)
        if result is None:
            raise SyncError(
                msg(
                    "远端缺少 latest.json 指向的快照 %s" % latest.name,
                    "The snapshot %s referenced by latest.json is missing on the remote" % latest.name,
                )
            )
        blob = result[0]
        if len(blob) > MAX_SNAPSHOT_DOWNLOAD:
            raise SyncError(msg("远端快照过大", "The remote snapshot is too large"))
        if sha256_bytes(blob) != latest.data.get("sha256"):
            raise SyncError(
                msg(
                    "远端快照校验失败（sha256 不一致），文件可能已损坏",
                    "Remote snapshot verification failed (sha256 mismatch); the file may be corrupted",
                )
            )
        return self.decode(blob)

    def upload_snapshot(self, name, blob):
        if not safe_name(name):
            raise SyncError(msg("快照名称无效", "Invalid snapshot name"))
        self.client.put(SNAPSHOTS + name, blob)

    def delete_snapshot(self, name):
        if safe_name(name):
            self.client.delete(SNAPSHOTS + name)

    def list_snapshots(self):
        entries = self.client.list_dir(SNAPSHOTS)
        result: list[dict[str, Any]] = []
        for entry in entries:
            if entry["is_dir"]:
                continue
            name = entry["name"]
            if not (name.endswith(".zip") or name.endswith(".zip.enc")):
                continue
            moment, device, encrypted = parse_snapshot_name(name)
            result.append(
                {
                    "name": name,
                    "size": entry.get("size") or 0,
                    "modified": entry.get("modified"),
                    "time": iso(moment) if moment else None,
                    "device": device,
                    "encrypted": encrypted,
                }
            )
        result.sort(key=lambda item: str(item["name"]), reverse=True)
        return result

    def prune(self, keep, protect=()):
        """Delete old snapshots, keeping at most `keep` in total, protected ones counted first."""
        if keep <= 0:
            return []
        snapshots = self.list_snapshots()
        protected = set(protect)
        protected_items = [item for item in snapshots if item["name"] in protected]
        others = [item for item in snapshots if item["name"] not in protected]
        keep_names = {item["name"] for item in (protected_items + others)[:keep]}
        keep_names.update(protected)
        deleted = []
        for item in snapshots:
            if item["name"] in keep_names:
                continue
            try:
                self.delete_snapshot(item["name"])
                deleted.append(item["name"])
            except (SyncError, WebDAVError):
                pass
        return deleted

    # -- devices ---------------------------------------------------------

    def register_device(self, device_name, snapshot_name):
        devices = {}
        result = None
        try:
            result = self.client.get(DEVICES)
        except SyncError:
            result = None
        if result is not None:
            try:
                parsed = json.loads(result[0].decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("devices"), dict):
                    devices = parsed["devices"]
            except Exception:
                devices = {}
        devices[device_name] = {"lastSync": iso(), "snapshot": snapshot_name}
        payload = {"format": FORMAT, "devices": devices}
        with contextlib.suppress(SyncError):
            self.client.put(DEVICES, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))


def check_url(url):
    """Validate the sync URL. Plain HTTP is only allowed for loopback hosts."""
    import urllib.parse

    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SyncError(
            msg(
                "WebDAV 地址无效：需要以 https:// 开头，例如 https://dav.jianguoyun.com/dav/winc-sync/",
                "Invalid WebDAV URL: it must start with https://, e.g. https://dav.jianguoyun.com/dav/winc-sync/",
            )
        )
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SyncError(
            msg(
                "出于安全考虑，只允许对 localhost 使用 http://，其他地址请使用 https://",
                "For security, http:// is only allowed for localhost; use https:// for other hosts",
            )
        )
    return url.strip()


def remote_time_text(latest):
    moment = parse_iso((latest or {}).get("time"))
    return moment
