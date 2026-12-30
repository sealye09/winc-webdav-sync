import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from davserver import DavServer  # noqa: E402
from test_sync import Device  # noqa: E402

MAIN = os.path.join(ROOT, "main.py")


def frame(message):
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


class PluginProcess:
    """Runs main.py in serve mode and speaks the Content-Length JSON-RPC framing."""

    def __init__(self, secrets=None):
        proc = subprocess.Popen(
            [sys.executable, "-B", MAIN],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=ROOT,
        )
        if proc.stdin is None or proc.stdout is None or proc.stderr is None:
            raise RuntimeError("failed to start the plugin process")
        self.proc = proc
        self._stdin = proc.stdin
        self._stdout = proc.stdout
        self._stderr = proc.stderr
        self.secrets = secrets or {"password": "secret", "passphrase": ""}
        self.received = []
        self._errors = []
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._cond = threading.Condition()

    def _read_loop(self):
        stream = self._stdout
        try:
            while True:
                headers = {}
                while True:
                    line = stream.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        if headers:
                            break
                        continue
                    name, _, value = line.decode("latin-1").partition(":")
                    headers[name.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "0"))
                data = b""
                while len(data) < length:
                    chunk = stream.read(length - len(data))
                    if not chunk:
                        return
                    data += chunk
                message = json.loads(data.decode("utf-8"))
                self._handle(message)
        except Exception as exc:  # pragma: no cover - debugging aid
            self._errors.append(repr(exc))

    def _handle(self, message):
        if "method" in message and "id" in message:
            method = message["method"]
            if method == "winc/getSecret":
                value = self.secrets.get(message["params"]["key"])
                self._write({"jsonrpc": "2.0", "id": message["id"], "result": {"value": value}})
            elif method == "winc/showPage":
                self._write({"jsonrpc": "2.0", "id": message["id"], "result": None})
            else:
                self._write({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -1, "message": "no"}})
            return
        with self._cond:
            self.received.append(message)
            self._cond.notify_all()

    def _write(self, message):
        self._stdin.write(frame(message))
        self._stdin.flush()

    def send(self, message):
        self._write(message)

    def wait_for(self, predicate, timeout=20):
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for message in self.received:
                    if predicate(message):
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("timed out waiting for message; got %r" % (self.received[-5:],))
                self._cond.wait(remaining)

    def renders(self):
        with self._cond:
            return [m["params"]["nodes"] for m in self.received if m.get("method") == "winc/render"]

    def last_render(self):
        renders = self.renders()
        if not renders:
            raise AssertionError("no render received")
        return renders[-1]

    def close(self):
        with contextlib.suppress(Exception):
            self._stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        with contextlib.suppress(Exception):
            self._stdout.close()
            self._stderr.close()


def all_texts(nodes):
    result = []

    def visit(items):
        for node in items:
            if isinstance(node.get("text"), str):
                result.append(node["text"])
            if node.get("type") == "box":
                visit(node.get("children", []))
            if node.get("type") == "tree":
                for item in node.get("items", []):
                    result.append(item.get("text", ""))

    visit(nodes)
    return "\n".join(result)


class ServeModeTests(unittest.TestCase):
    def setUp(self):
        self.server = DavServer()
        self.root = tempfile.mkdtemp(prefix="wds-proto-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(self.server.close)

    def settings_for(self, device):
        return {
            "url": device.url,
            "folder": "",
            "username": "admin",
            "deviceName": device.name,
            "dataDirectory": device.data_dir,
            "stateDirectory": device.state_dir,
            "includeSettings": True,
            "includePlugins": True,
            "conflictPolicy": "ask",
            "keepSnapshots": 10,
            "autoCheck": True,
            "autoInterval": 0,
            "excludeKeys": "ai/apiKey\nplugins/settings/seal.webdav-sync",
            "excludePlugins": "",
        }

    def test_full_session_over_stdio(self):
        a = Device(self.root, "A", self.server.url)
        a.write_config({"theme": "paper", "ai": {"apiKey": "k"}})
        a.add_plugin("acme.alpha", {"plugin.json": '{"version":"1.0.0"}', "main.py": "print(1)\n"})
        proc = PluginProcess({"password": "secret", "passphrase": ""})
        self.addCleanup(proc.close)
        try:
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/initialize",
                    "params": {
                        "protocol": 1,
                        "version": "0.4.0",
                        "plugin": "seal.webdav-sync",
                        "locale": "zh-CN",
                        "settings": self.settings_for(a),
                    },
                }
            )
            status = proc.wait_for(lambda m: m.get("method") == "winc/setStatus")
            self.assertEqual(status["params"]["id"], "sync")
            self.assertIn("WebDAV", status["params"]["text"])

            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/pageOpened",
                    "params": {"page": "sync", "tab": 1, "width": 800, "height": 600},
                }
            )
            proc.wait_for(lambda m: m.get("method") == "winc/setTitle")
            # The automatic check finishes and the page shows the change preview
            # (the remote has no snapshot yet, so this first sync uploads local state).
            proc.wait_for(
                lambda m: m.get("method") == "winc/render" and "更改预览（2）" in all_texts(m["params"]["nodes"]),
                timeout=20,
            )
            self.assertIsNone(self.server.store.get_file("/dav/root/latest.json"))

            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/click",
                    "params": {"page": "sync", "tab": 1, "id": "sync", "version": 1},
                }
            )
            proc.wait_for(
                lambda m: m.get("method") == "winc/render" and "同步完成" in all_texts(m["params"]["nodes"]), timeout=20
            )
            self.assertIsNotNone(self.server.store.get_file("/dav/root/latest.json"))
            latest = json.loads(self.server.store.get_file("/dav/root/latest.json")[0].decode("utf-8"))
            self.assertEqual(latest["device"], "A")
            # Every rendered node must be a plain JSON object with a known type.
            known = {"heading", "text", "box", "button", "tree", "progress", "code", "separator"}
            for nodes in proc.renders():
                for node in nodes:
                    self.assertIn(node["type"], known)
                    self.assertLess(len(json.dumps(node, ensure_ascii=False)), 20000)

            # Page close and exit.
            proc.send({"jsonrpc": "2.0", "method": "winc/pageClosed", "params": {"page": "sync", "tab": 1}})
            proc.send({"jsonrpc": "2.0", "method": "winc/exit", "params": {}})
            code = proc.proc.wait(timeout=10)
            self.assertEqual(code, 0)
            self.assertEqual(proc._errors, [])
        finally:
            proc.close()

    def test_change_preview_shows_content(self):
        b = Device(self.root, "B", self.server.url)
        b.write_config({"theme": "paper", "editor": {"fontSize": 16}})
        b.add_plugin(
            "acme.alpha",
            {
                "plugin.json": json.dumps({"id": "acme.alpha", "version": "2.0.0"}),
                "main.py": "print('remote')\n",
            },
        )
        b.engine().sync()
        a = Device(self.root, "A", self.server.url)
        a.write_config({"theme": "paper", "editor": {"fontSize": 14}})
        a.add_plugin(
            "acme.alpha",
            {
                "plugin.json": json.dumps({"id": "acme.alpha", "version": "1.0.0"}),
                "main.py": "print('local')\n",
            },
        )
        proc = PluginProcess({"password": "secret", "passphrase": ""})
        self.addCleanup(proc.close)
        try:
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/initialize",
                    "params": {
                        "protocol": 1,
                        "version": "0.4.0",
                        "plugin": "seal.webdav-sync",
                        "locale": "zh-CN",
                        "settings": self.settings_for(a),
                    },
                }
            )
            proc.wait_for(lambda m: m.get("method") == "winc/setStatus")
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/pageOpened",
                    "params": {"page": "sync", "tab": 1, "width": 800, "height": 600},
                }
            )

            def changes_tree(message):
                return message.get("method") == "winc/render" and any(
                    node.get("type") == "tree" and node.get("id") == "changes" for node in message["params"]["nodes"]
                )

            render = proc.wait_for(changes_tree, timeout=20)
            tree = next(
                node for node in render["params"]["nodes"] if node.get("type") == "tree" and node.get("id") == "changes"
            )
            config_item = next(item for item in tree["items"] if "fontSize" in item["text"])
            plugin_item = next(item for item in tree["items"] if item["text"].startswith("acme.alpha"))

            # Selecting a config change shows the full local, remote and base values.
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/click",
                    "params": {"page": "sync", "tab": 1, "id": "changes", "item": config_item["id"]},
                }
            )
            render = proc.wait_for(
                lambda m: (
                    m.get("method") == "winc/render"
                    and "更改内容" in all_texts(m["params"]["nodes"])
                    and "本地当前值：" in all_texts(m["params"]["nodes"])
                ),
                timeout=20,
            )
            text = all_texts(render["params"]["nodes"])
            self.assertIn("设置 · editor/fontSize", text)
            self.assertIn("本地当前值：\n14\n远端快照值：\n16", text)

            # Selecting a plugin change shows the version and a unified diff of the file contents.
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/click",
                    "params": {"page": "sync", "tab": 1, "id": "changes", "item": plugin_item["id"]},
                }
            )
            render = proc.wait_for(
                lambda m: m.get("method") == "winc/render" and "-print('local')" in all_texts(m["params"]["nodes"]),
                timeout=20,
            )
            text = all_texts(render["params"]["nodes"])
            self.assertIn("+print('remote')", text)
            self.assertIn("版本 1.0.0", text)
            self.assertIn("版本 2.0.0", text)
            self.assertIn("main.py", text)
            proc.send({"jsonrpc": "2.0", "method": "winc/exit", "params": {}})
            self.assertEqual(proc.proc.wait(timeout=10), 0)
            self.assertEqual(proc._errors, [])
        finally:
            proc.close()

    def test_status_click_opens_page_and_secret_request(self):
        a = Device(self.root, "A", self.server.url)
        a.write_config({"theme": "paper"})
        proc = PluginProcess({"password": "wrong-password", "passphrase": None})
        self.addCleanup(proc.close)
        try:
            proc.send(
                {
                    "jsonrpc": "2.0",
                    "method": "winc/initialize",
                    "params": {
                        "protocol": 1,
                        "version": "0.4.0",
                        "plugin": "seal.webdav-sync",
                        "locale": "en-US",
                        "settings": self.settings_for(a),
                    },
                }
            )
            proc.wait_for(lambda m: m.get("method") == "winc/setStatus")
            proc.send({"jsonrpc": "2.0", "method": "winc/statusClicked", "params": {"id": "sync"}})
            # The fake host answered winc/showPage with a result (no error frame), which the
            # plugin treats as success; nothing else to observe here than no crash.
            time.sleep(0.3)
            proc.send({"jsonrpc": "2.0", "method": "winc/pageOpened", "params": {"page": "sync", "tab": 2}})
            # English locale is used for renders after initialize.
            proc.wait_for(
                lambda m: m.get("method") == "winc/render" and "WebDAV Sync" in all_texts(m["params"]["nodes"]),
                timeout=20,
            )
            # The automatic check fails with 401 and shows the localized error.
            proc.wait_for(
                lambda m: (
                    m.get("method") == "winc/render"
                    and "Authentication failed (401)" in all_texts(m["params"]["nodes"])
                ),
                timeout=20,
            )
            proc.send({"jsonrpc": "2.0", "method": "winc/exit", "params": {}})
            self.assertEqual(proc.proc.wait(timeout=10), 0)
            self.assertEqual(proc._errors, [])
        finally:
            proc.close()


class CliModeTests(unittest.TestCase):
    def setUp(self):
        self.server = DavServer()
        self.root = tempfile.mkdtemp(prefix="wds-cli-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(self.server.close)

    def run_cli(self, device, *args, password="secret"):
        env = dict(os.environ)
        env.update(
            {
                "WDS_URL": device.url,
                "WDS_FOLDER": "",
                "WDS_USERNAME": "admin",
                "WDS_PASSWORD": password,
                "WDS_PASSPHRASE": "",
                "WDS_DEVICE_NAME": device.name,
                "WDS_DATA_DIR": device.data_dir,
                "WDS_STATE_DIR": device.state_dir,
                "WDS_EXCLUDE_KEYS": "ai/apiKey",
                "WDS_LOCALE": "en-US",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        proc = subprocess.run(
            [sys.executable, "-B", MAIN, "--cli", *list(args)],
            capture_output=True,
            env=env,
            cwd=ROOT,
            timeout=60,
        )
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

    def test_cli_sync_check_history_upload_restore(self):
        a = Device(self.root, "A", self.server.url)
        a.write_config({"theme": "paper", "editor": {"fontSize": 14}})
        a.add_plugin("acme.alpha", {"main.py": "alpha\n"})
        code, out, err = self.run_cli(a, "sync")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Sync complete", out)
        latest = json.loads(self.server.store.get_file("/dav/root/latest.json")[0].decode("utf-8"))
        first = latest["latest"]

        code, out, err = self.run_cli(a, "test")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Connection OK", out)

        code, out, err = self.run_cli(a, "history")
        self.assertEqual(code, 0, out + err)
        self.assertIn(first, out)

        # Divergence: B pulls, then both change the theme; B uploads; A's CLI sync reports conflict (exit 2).
        b = Device(self.root, "B", self.server.url)
        code, out, err = self.run_cli(b, "sync")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(b.config()["theme"], "paper")

        cfg_b = b.config()
        cfg_b["theme"] = "b-theme"
        b.write_config(cfg_b)
        code, out, err = self.run_cli(b, "sync")
        self.assertEqual(code, 0, out + err)

        cfg_a = a.config()
        cfg_a["theme"] = "a-theme"
        a.write_config(cfg_a)
        code, out, err = self.run_cli(a, "check")
        self.assertEqual(code, 2, out + err)
        self.assertIn("1 conflict(s)", out)
        code, out, err = self.run_cli(a, "sync")
        self.assertEqual(code, 2, out + err)
        self.assertIn("1 conflict(s) found", out)
        self.assertEqual(a.config()["theme"], "a-theme")
        # The blocking conflict leaves the local file untouched.
        self.assertEqual(json.loads(a.raw_config())["theme"], "a-theme")

        # Force upload from A pushes its local state regardless of the remote.
        code, out, err = self.run_cli(a, "upload")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Uploaded the local state", out)
        latest = json.loads(self.server.store.get_file("/dav/root/latest.json")[0].decode("utf-8"))
        self.assertEqual(latest["device"], "A")

        # Pull latest overwrites B's diverged local state with A's latest snapshot.
        self.assertEqual(b.config()["theme"], "b-theme")
        code, out, err = self.run_cli(b, "pull")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Pulled the latest remote snapshot", out)
        self.assertEqual(b.config()["theme"], "a-theme")

        # Restore the first snapshot on A through the CLI.
        code, out, err = self.run_cli(a, "restore", first)
        self.assertEqual(code, 0, out + err)
        self.assertIn("Restored snapshot", out)
        self.assertEqual(a.config()["theme"], "paper")

        # Wrong password gives a readable error and exit code 1.
        code, out, err = self.run_cli(a, "sync", password="bad")
        self.assertEqual(code, 1, out + err)
        self.assertIn("401", out)

        # Unknown command.
        code, out, err = self.run_cli(a, "nope")
        self.assertEqual(code, 2, out + err)


if __name__ == "__main__":
    unittest.main()
