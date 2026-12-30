"""In-memory WebDAV server used by the test suite (GET, PUT, DELETE, MKCOL, PROPFIND)."""

import base64
import http.server
import itertools
import threading
from urllib.parse import quote, unquote, urlsplit

PROPFIND_PROPS = (
    "<D:resourcetype>{}</D:resourcetype>"
    "<D:getcontentlength>{}</D:getcontentlength>"
    "<D:getlastmodified>{}</D:getlastmodified>"
    "<D:getetag>{}</D:getetag>"
)
MODIFIED = "Mon, 30 Dec 2026 10:00:00 GMT"
AUTH = "Basic " + base64.b64encode(b"admin:secret").decode("ascii")


class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.files = {}  # path -> (bytes, etag)
        self.dirs = {"/dav", "/dav/root", "/dav/root/snapshots"}
        self.counter = itertools.count(1)
        self.before_put = None  # callable(path, store) invoked before a PUT is applied
        self.requests = []

    def next_etag(self):
        return '"e%d"' % next(self.counter)

    def add_file(self, path, data):
        with self.lock:
            etag = self.next_etag()
            self.files[path] = (data, etag)
            return etag

    def get_file(self, path):
        with self.lock:
            return self.files.get(path)

    def delete_file(self, path):
        with self.lock:
            return self.files.pop(path, None)

    def list_files(self, prefix):
        with self.lock:
            return sorted(p for p in self.files if p.startswith(prefix))


class DavHTTPServer(http.server.ThreadingHTTPServer):
    store: Store


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    @property
    def store(self) -> Store:
        server = self.server
        if not isinstance(server, DavHTTPServer):
            raise RuntimeError("unexpected server type")
        return server.store

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _reply(self, status, body=b"", headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _authorized(self):
        return self.headers.get("Authorization") == AUTH

    def _norm(self):
        raw = urlsplit(self.path).path
        path = unquote(raw)
        if len(path) > 1:
            path = path.rstrip("/")
        return path

    def _entry_xml(self, path, is_dir):
        if is_dir:
            href = quote(path) + "/"
            props = PROPFIND_PROPS.format("<D:collection/>", 0, MODIFIED, "")
        else:
            data, etag = self.store.files[path]
            href = quote(path)
            props = PROPFIND_PROPS.format("", len(data), MODIFIED, etag)
        return (
            "<D:response><D:href>%s</D:href><D:propstat><D:prop>%s</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            % (href, props)
        )

    def do_PROPFIND(self):
        self._body()
        if not self._authorized():
            self._reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
            return
        store = self.store
        depth = self.headers.get("Depth", "infinity")
        path = self._norm()
        with store.lock:
            store.requests.append(("PROPFIND", path, depth))
            if path in store.dirs:
                parts = [self._entry_xml(path, True)]
                if depth != "0":
                    for folder in sorted(store.dirs):
                        if folder != path and folder.rsplit("/", 1)[0] == path:
                            parts.append(self._entry_xml(folder, True))
                    for name in sorted(store.files):
                        if name.rsplit("/", 1)[0] == path:
                            parts.append(self._entry_xml(name, False))
                body = (
                    '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">'
                    + "".join(parts)
                    + "</D:multistatus>"
                ).encode("utf-8")
                self._reply(207, body, {"Content-Type": "application/xml; charset=utf-8"})
            elif path in store.files:
                body = (
                    '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">'
                    + self._entry_xml(path, False)
                    + "</D:multistatus>"
                ).encode("utf-8")
                self._reply(207, body, {"Content-Type": "application/xml; charset=utf-8"})
            else:
                self._reply(404)

    def do_GET(self):
        self._body()
        if not self._authorized():
            self._reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
            return
        path = self._norm()
        with self.store.lock:
            self.store.requests.append(("GET", path))
            item = self.store.files.get(path)
            if item is None:
                self._reply(404)
                return
            data, etag = item
            self._reply(200, data, {"ETag": etag})

    def do_PUT(self):
        body = self._body()
        if not self._authorized():
            self._reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
            return
        path = self._norm()
        store = self.store
        with store.lock:
            store.requests.append(("PUT", path))
            if self.path.endswith("/") or path in store.dirs:
                self._reply(405)
                return
            parent = path.rsplit("/", 1)[0]
            if parent not in store.dirs:
                self._reply(409)
                return
            if store.before_put is not None:
                store.before_put(path, store)
            existing = store.files.get(path)
            if_match = self.headers.get("If-Match")
            if if_match is not None and (existing is None or existing[1] != if_match):
                self._reply(412)
                return
            if self.headers.get("If-None-Match") == "*" and existing is not None:
                self._reply(412)
                return
            etag = store.next_etag()
            store.files[path] = (body, etag)
            self._reply(204 if existing is not None else 201, b"", {"ETag": etag})

    def do_DELETE(self):
        self._body()
        if not self._authorized():
            self._reply(401)
            return
        path = self._norm()
        with self.store.lock:
            self.store.requests.append(("DELETE", path))
            if path in self.store.files:
                del self.store.files[path]
                self._reply(204)
            else:
                self._reply(404)

    def do_MKCOL(self):
        self._body()
        if not self._authorized():
            self._reply(401)
            return
        path = self._norm()
        with self.store.lock:
            self.store.requests.append(("MKCOL", path))
            if path in self.store.dirs or path in self.store.files:
                self._reply(405)
                return
            parent = path.rsplit("/", 1)[0]
            if parent not in self.store.dirs:
                self._reply(409)
                return
            self.store.dirs.add(path)
            self._reply(201)


class DavServer:
    def __init__(self):
        self.store = Store()
        self.httpd = DavHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.store = self.store
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/dav/root/" % self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
