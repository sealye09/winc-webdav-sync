"""Minimal WebDAV client built on http.client (GET, PUT, DELETE, MKCOL, PROPFIND, MOVE)."""

import base64
import contextlib
import http.client
import ssl
import urllib.parse
import xml.etree.ElementTree as ET

from .i18n import msg

PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:prop>'
    b"<D:resourcetype/><D:getcontentlength/><D:getlastmodified/><D:getetag/>"
    b"</D:prop></D:propfind>"
)


class WebDAVError(Exception):
    """A failed WebDAV request; status is the HTTP status when one was received."""

    def __init__(self, message, status=None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _status_error(status, detail=None, headers=None):
    if status == 401:
        text = msg(
            "认证失败（401）：请检查用户名和应用密码（坚果云需要在账户安全中生成应用密码）",
            "Authentication failed (401): check the username and app password",
        )
    elif status == 403:
        text = msg("没有权限访问该 WebDAV 地址（403）", "Access denied by the WebDAV server (403)")
    elif status == 404:
        text = msg("远端目录或文件不存在（404）", "Remote folder or file does not exist (404)")
    elif status == 405:
        text = msg("服务器不允许此操作（405）", "The server does not allow this operation (405)")
    elif status == 409:
        text = msg("远端父目录不存在（409）", "Remote parent folder does not exist (409)")
    elif status == 412:
        text = msg("远端内容已被其他设备更新（412）", "Remote content was changed by another device (412)")
    elif status == 413:
        text = msg("文件过大，服务器拒绝接收（413）", "The file is too large for the server (413)")
    elif status == 423:
        text = msg("远端资源被锁定（423）", "Remote resource is locked (423)")
    elif status == 507:
        text = msg("WebDAV 空间不足（507）", "Not enough space on the WebDAV server (507)")
    else:
        text = msg("WebDAV 服务器返回错误 %s" % status, "WebDAV server returned status %s" % status)
    return WebDAVError(text, status, detail)


class WebDAVClient:
    def __init__(self, base_url, username="", password="", timeout=30):
        parts = urllib.parse.urlsplit(base_url)
        self.scheme = parts.scheme.lower()
        self.host = parts.hostname
        self.port = parts.port
        self.netloc = parts.netloc
        path = parts.path or "/"
        if not path.endswith("/"):
            path += "/"
        self.base_path = path
        self.username = username or ""
        self.password = password or ""
        self.timeout = timeout
        self._ssl_context = ssl.create_default_context() if self.scheme == "https" else None

    # -- URL helpers -----------------------------------------------------

    def _path(self, rel=""):
        path = self.base_path + rel
        if rel.endswith("/") and not path.endswith("/"):
            path += "/"
        return path

    def _abs_url(self, path):
        return "%s://%s%s" % (self.scheme, self.netloc, path)

    @staticmethod
    def _quote_rel(rel):
        return "/".join(urllib.parse.quote(part, safe="") for part in rel.split("/"))

    # -- transport -------------------------------------------------------

    def _send(self, method, path, headers=None, body=None):
        if self.scheme == "https":
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self._ssl_context)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            send_headers = {"User-Agent": "winc-webdav-sync/0.1", "Accept": "*/*"}
            if self.username or self.password:
                token = base64.b64encode(("%s:%s" % (self.username, self.password)).encode("utf-8")).decode("ascii")
                send_headers["Authorization"] = "Basic " + token
            if headers:
                send_headers.update(headers)
            conn.request(method, path, body=body, headers=send_headers)
            raw = conn.getresponse()
            data = raw.read()
            lowered = {}
            for key, value in raw.getheaders():
                lowered[key.lower()] = value
            return Response(raw.status, lowered, data)
        except TimeoutError:
            raise WebDAVError(
                msg("连接 WebDAV 服务器超时", "Timed out connecting to the WebDAV server"),
                None,
                "timeout",
            ) from None
        except ssl.SSLError as exc:
            raise WebDAVError(msg("TLS 连接失败：%s" % exc, "TLS connection failed: %s" % exc), None, str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise WebDAVError(
                msg(
                    "无法连接 WebDAV 服务器：%s" % exc,
                    "Cannot connect to the WebDAV server: %s" % exc,
                ),
                None,
                repr(exc),
            ) from exc
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    # -- operations ------------------------------------------------------

    def propfind(self, rel="", depth="0"):
        """Return a list of entries: href, name, is_dir, size, modified, etag."""
        path = self._path(rel)
        resp = self._send(
            "PROPFIND",
            path,
            {
                "Depth": depth,
                "Content-Type": "application/xml; charset=utf-8",
                "Content-Length": str(len(PROPFIND_BODY)),
            },
            PROPFIND_BODY,
        )
        if resp.status == 207:
            return self._parse_multistatus(resp.body)
        if resp.status == 200:
            entries = self._parse_multistatus(resp.body)
            if entries:
                return entries
            return [{"href": path, "name": "", "is_dir": True, "size": 0, "modified": None, "etag": None}]
        raise _status_error(resp.status, resp.body[:200].decode("utf-8", "replace")[:200])

    def _parse_multistatus(self, body):
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            raise WebDAVError(
                msg("WebDAV 服务器返回了无法解析的响应", "The WebDAV server returned an unreadable response")
            ) from None
        entries = []
        for response in root.iter():
            if _local(response.tag) != "response":
                continue
            href = ""
            props = {}
            for child in response:
                name = _local(child.tag)
                if name == "href":
                    href = (child.text or "").strip()
                elif name == "propstat":
                    status_text = ""
                    for item in child:
                        if _local(item.tag) == "status":
                            status_text = item.text or ""
                    if status_text and " 200 " not in status_text:
                        continue
                    for prop in child:
                        if _local(prop.tag) != "prop":
                            continue
                        for field in prop:
                            key = _local(field.tag)
                            if key == "resourcetype":
                                props["is_dir"] = any(_local(c.tag) == "collection" for c in field)
                            elif key == "getcontentlength":
                                with contextlib.suppress(ValueError):
                                    props["size"] = int((field.text or "0").strip())
                            elif key == "getlastmodified":
                                props["modified"] = (field.text or "").strip() or None
                            elif key == "getetag":
                                props["etag"] = (field.text or "").strip() or None
            if not href:
                continue
            path = urllib.parse.urlsplit(href).path
            decoded = urllib.parse.unquote(path)
            stripped = decoded.rstrip("/")
            name = stripped.rsplit("/", 1)[-1] if stripped else ""
            entries.append(
                {
                    "href": decoded,
                    "name": name,
                    "is_dir": props.get("is_dir", False),
                    "size": props.get("size", 0),
                    "modified": props.get("modified"),
                    "etag": props.get("etag"),
                }
            )
        return entries

    def list_dir(self, rel=""):
        """List directory entries of rel (relative to the base URL), excluding the directory itself."""
        entries = self.propfind(rel, "1")
        own = urllib.parse.unquote(self._path(rel)).rstrip("/")
        result = []
        for entry in entries:
            if entry["href"].rstrip("/") == own:
                continue
            if entry["name"]:
                result.append(entry)
        return result

    def get(self, rel):
        """Return (body, etag) or None when the resource does not exist."""
        resp = self._send("GET", self._path(rel))
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise _status_error(resp.status)
        return resp.body, resp.headers.get("etag")

    def put(self, rel, data, if_match=None, if_none_match=False):
        """Upload data. Returns the ETag header of the response (may be None)."""
        headers = {"Content-Type": "application/octet-stream", "Content-Length": str(len(data))}
        if if_match:
            headers["If-Match"] = if_match
        elif if_none_match:
            headers["If-None-Match"] = "*"
        resp = self._send("PUT", self._path(rel), headers, data)
        if resp.status in (200, 201, 204):
            return resp.headers.get("etag")
        raise _status_error(resp.status)

    def delete(self, rel):
        resp = self._send("DELETE", self._path(rel))
        if resp.status in (200, 204, 404):
            return
        raise _status_error(resp.status)

    def move(self, rel_src, rel_dst, overwrite=True):
        headers = {"Destination": self._abs_url(self._path(rel_dst))}
        if overwrite:
            headers["Overwrite"] = "T"
        resp = self._send("MOVE", self._path(rel_src), headers)
        if resp.status not in (200, 201, 204):
            raise _status_error(resp.status)

    def ensure_dir(self, rel=""):
        """Make sure the base directory plus rel exists, creating missing collections."""
        try:
            self.propfind(rel, "0")
            return
        except WebDAVError as exc:
            if exc.status != 404:
                raise
        target = (self.base_path + self._quote_rel(rel)).rstrip("/")
        if not target:
            return
        segments = target.split("/")
        existing = 0
        for index in range(len(segments), 0, -1):
            prefix = "/".join(segments[:index]) + "/"
            try:
                resp = self._send(
                    "PROPFIND",
                    prefix,
                    {
                        "Depth": "0",
                        "Content-Length": str(len(PROPFIND_BODY)),
                        "Content-Type": "application/xml; charset=utf-8",
                    },
                    PROPFIND_BODY,
                )
                if resp.status in (200, 207):
                    existing = index
                    break
                if resp.status != 404:
                    raise _status_error(resp.status)
            except WebDAVError as exc:
                if exc.status != 404:
                    raise
        if existing == 0:
            # The server root itself answers nothing useful; try creating the top-most segment.
            existing = 1
            segments = ["", *segments[1:]]
        for index in range(existing + 1, len(segments) + 1):
            prefix = "/".join(segments[:index])
            resp = self._send("MKCOL", prefix)
            if resp.status in (200, 201, 204, 405):
                continue
            raise _status_error(resp.status)
