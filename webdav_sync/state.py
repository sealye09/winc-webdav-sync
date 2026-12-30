"""Local plugin state: baseline, backups, lock and log kept in the state directory."""

import contextlib
import json
import os
import threading
import time

from . import FORMAT, SyncError
from .i18n import msg
from .util import atomic_write, iso, now_utc, stamp

LOCK_STALE_SECONDS = 15 * 60
LOG_MAX_BYTES = 1024 * 1024
LOG_KEEP_LINES = 200


def empty_state():
    return {"format": FORMAT, "base": None, "last": None}


def load_state(state_dir):
    path = os.path.join(state_dir, "state.json")
    if not os.path.isfile(path):
        return empty_state()
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read().decode("utf-8"))
    except Exception:
        return empty_state()
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        return empty_state()
    base = data.get("base")
    if isinstance(base, dict):
        manifest = base.get("manifest")
        if not isinstance(manifest, dict) or not isinstance(base.get("snapshot"), str):
            base = None
        else:
            base.setdefault("config", None)
            base.setdefault("sha256", "")
            base.setdefault("savedAt", None)
    else:
        base = None
    state = empty_state()
    state["base"] = base
    state["last"] = data.get("last") if isinstance(data.get("last"), dict) else None
    return state


def save_state(state_dir, state):
    os.makedirs(state_dir, exist_ok=True)
    atomic_write(
        os.path.join(state_dir, "state.json"),
        (json.dumps(state, ensure_ascii=False, indent=1) + "\n").encode("utf-8"),
    )


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel32.CloseHandle(handle)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except Exception:
        return False


class SyncLock:
    """Exclusive lock in the state directory, shared by the GUI page, the status process and CLI."""

    def __init__(self, state_dir, on_wait=None):
        self.path = os.path.join(state_dir, ".lock")
        self.state_dir = state_dir
        self.on_wait = on_wait
        self.held = False

    def acquire(self, wait_seconds=60):
        os.makedirs(self.state_dir, exist_ok=True)
        deadline = time.monotonic() + wait_seconds
        notified = False
        while True:
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    payload = json.dumps({"pid": os.getpid(), "time": time.time()}).encode("utf-8")
                    os.write(handle, payload)
                finally:
                    os.close(handle)
                self.held = True
                return
            except FileExistsError:
                self._maybe_break_stale()
                if time.monotonic() >= deadline:
                    raise SyncError(
                        msg(
                            "另一个同步任务正在进行中，请稍后再试",
                            "Another sync is already running; please try again later",
                        )
                    ) from None
                if not notified and self.on_wait:
                    notified = True
                    self.on_wait()
                time.sleep(0.25)

    def _maybe_break_stale(self):
        try:
            with open(self.path, "rb") as handle:
                info = json.loads(handle.read().decode("utf-8") or "{}")
            created = float(info.get("time", 0))
            pid = info.get("pid")
        except Exception:
            # Unreadable lock file: treat as stale only if it is old.
            try:
                age = time.time() - os.path.getmtime(self.path)
            except OSError:
                return
            if age > 5:
                self._remove()
            return
        if time.time() - created > LOCK_STALE_SECONDS or not _pid_alive(pid):
            self._remove()

    def _remove(self):
        with contextlib.suppress(OSError):
            os.remove(self.path)

    def release(self):
        if self.held:
            self._remove()
            self.held = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def new_backup_dir(state_dir, kind):
    root = os.path.join(state_dir, "backups")
    os.makedirs(root, exist_ok=True)
    base = "%s-%s" % (stamp(), kind)
    name = base
    counter = 1
    while os.path.exists(os.path.join(root, name)):
        counter += 1
        name = "%s-%d" % (base, counter)
    path = os.path.join(root, name)
    os.makedirs(path)
    return path


def staging_dir(state_dir):
    path = os.path.join(state_dir, "staging")
    os.makedirs(path, exist_ok=True)
    return path


def cleanup_staging(state_dir):
    import shutil

    path = os.path.join(state_dir, "staging")
    if os.path.isdir(path):
        for name in os.listdir(path):
            shutil.rmtree(os.path.join(path, name), ignore_errors=True)


class SyncLog:
    """Append-only sync log shared between GUI and CLI processes."""

    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, "logs", "sync.log")
        self._memory = []
        self._lock = threading.Lock()

    def write(self, text):
        line = "[%s] %s" % (iso(), text.replace("\r", " ").strip())
        with self._lock:
            self._memory.append(line)
            if len(self._memory) > LOG_KEEP_LINES:
                del self._memory[:-LOG_KEEP_LINES]
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                if os.path.isfile(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                    rotated = self.path + ".1"
                    try:
                        if os.path.exists(rotated):
                            os.remove(rotated)
                        os.replace(self.path, rotated)
                    except OSError:
                        pass
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                pass

    def tail(self, count=15):
        lines = []
        try:
            with open(self.path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            lines = []
        with self._lock:
            if not lines:
                lines = list(self._memory)
            elif self._memory:
                # Include lines from other processes that have not reached the file yet.
                tail_memory = [ln for ln in self._memory if ln not in lines[-LOG_KEEP_LINES:]]
                lines = lines + tail_memory
        return lines[-count:]


def record_last(state_dir, state, status, message, snapshot=None):
    state["last"] = {
        "time": iso(now_utc()),
        "status": status,
        "message": message,
        "snapshot": snapshot,
    }
    with contextlib.suppress(OSError):
        save_state(state_dir, state)
