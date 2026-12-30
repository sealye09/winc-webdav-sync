"""JSON-RPC 2.0 transport with Content-Length framing and a single worker thread.

The reader thread only parses frames and routes answers to pending requests; every host
notification is handed to one worker thread so that UI state is only touched there.
"""

import contextlib
import json
import queue
import sys
import threading
import traceback

MAX_FRAME = 64 * 1024 * 1024


class RpcError(Exception):
    pass


class Transport:
    def __init__(self, reader, writer):
        self._reader = reader
        self._writer = writer
        self._write_lock = threading.Lock()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._closed = False

    def send(self, message):
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        header = ("Content-Length: %d\r\n\r\n" % len(body)).encode("ascii")
        with self._write_lock:
            if self._closed:
                raise RpcError("transport closed")
            self._writer.write(header + body)
            self._writer.flush()

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def request(self, method, params=None, timeout=15):
        with self._pending_lock:
            request_id = self._next_id
            self._next_id += 1
            slot = {"event": threading.Event(), "result": None, "error": None}
            self._pending[request_id] = slot
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            self.send(message)
        except Exception:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise
        if not slot["event"].wait(timeout):
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise RpcError("timeout waiting for %s" % method)
        if slot["error"] is not None:
            error = slot["error"]
            if isinstance(error, dict):
                raise RpcError(str(error.get("message") or error))
            raise RpcError(str(error))
        return slot["result"]

    def _answer(self, message):
        request_id = message.get("id")
        with self._pending_lock:
            slot = self._pending.pop(request_id, None)
        if slot is None:
            return
        if message.get("error") is not None:
            slot["error"] = message.get("error")
        else:
            slot["result"] = message.get("result")
        slot["event"].set()

    def read_message(self):
        """Read one framed JSON message. Returns None on EOF or a broken frame."""
        headers = {}
        while True:
            line = self._reader.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                if headers:
                    break
                continue
            text = line.decode("latin-1", "replace").strip()
            if ":" in text:
                name, value = text.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return None
        if length <= 0 or length > MAX_FRAME:
            return None
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = self._reader.read(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        try:
            return json.loads(b"".join(chunks).decode("utf-8"))
        except Exception:
            return None

    def close(self):
        with self._write_lock:
            self._closed = True
        with self._pending_lock:
            for slot in self._pending.values():
                slot["error"] = "closed"
                slot["event"].set()
            self._pending.clear()


class Worker:
    """One background thread executing submitted callables in order."""

    def __init__(self):
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="webdav-sync-worker", daemon=True)
        self._thread.start()

    def _run(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, args, kwargs = item
            try:
                fn(*args, **kwargs)
            except Exception:
                with contextlib.suppress(Exception):
                    traceback.print_exc(file=sys.stderr)

    def submit(self, fn, *args, **kwargs):
        self._queue.put((fn, args, kwargs))

    def stop(self):
        self._queue.put(None)
