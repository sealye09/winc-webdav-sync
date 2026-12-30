"""Small platform and file helpers shared by the sync modules."""

import contextlib
import datetime
import hashlib
import os
import re
import sys

from . import PLUGIN_ID

CHUNK = 256 * 1024
# Default state folder name is the plugin id itself, so it follows the id when the plugin is renamed.
STATE_DIR_NAME = PLUGIN_ID


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def iso(moment=None):
    return (moment or now_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def stamp():
    return now_utc().strftime("%Y%m%d%H%M%S")


def local_time_text(moment_iso):
    """Format an ISO UTC time in the local timezone for display."""
    moment = parse_iso(moment_iso)
    if moment is None:
        return moment_iso or ""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def default_data_dir():
    """The Winc user data directory that holds config.json and plugins/."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "winc")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "winc")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "winc")


def default_state_dir():
    """Local directory where this plugin keeps its baseline, backups and logs.

    The folder name is the plugin id (see STATE_DIR_NAME); WDS_STATE_DIR overrides it.
    """
    override = os.environ.get("WDS_STATE_DIR")
    if override:
        return os.path.abspath(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, STATE_DIR_NAME)
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", STATE_DIR_NAME)
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, STATE_DIR_NAME)


def atomic_write(path, data):
    """Write bytes to path through a temporary file in the same directory."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    temp = os.path.join(folder, ".%s.tmp-%s" % (os.path.basename(path), os.urandom(4).hex()))
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp)
        raise


def safe_rel(rel):
    """Split a relative path with '/' separators and reject anything that escapes its root."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel or rel.startswith("/"):
        raise ValueError("unsafe relative path: %r" % (rel,))
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", "..") or ":" in part:
            raise ValueError("unsafe relative path: %r" % (rel,))
    return parts


def safe_name(name):
    """Validate a flat remote file name such as a snapshot name."""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        return False
    return all(ch.isalnum() or ch in "._-" for ch in name)


def sanitize_name(text, limit=32):
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text or "").strip("_")
    return (cleaned or "device")[:limit]


def human_size(size):
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%d B" % int(size or 0)


def shorten(text, limit=60):
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"
