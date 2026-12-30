import json
import os
import shutil
import sys
import tempfile
import unittest
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from davserver import DavServer

from webdav_sync import SyncError, jsonc
from webdav_sync.engine import Engine, Settings
from webdav_sync.manifest import read_snapshot
from webdav_sync.remote import Remote
from webdav_sync.ui import Ui
from webdav_sync.webdav import WebDAVClient, WebDAVError

BASE_CONFIG = """{
  // user settings with comments
  "theme": "paper",
  "language": "zh-CN",
  "editor": {"fontSize": 14, "tabSize": 2},
  "ai": {"apiKey": "sk-local-secret", "model": "m1"},
  "plugins": {
    "active": {"acme.alpha": true},
    "settings": {
      "seal.webdav-sync": {"url": "https://local.invalid/"},
      "acme.alpha": {"level": 2},
    },
  },
}
"""


def plugin_files(version, main_text):
    return {
        "plugin.json": json.dumps({"id": "acme.alpha", "version": version}),
        "main.py": main_text,
        "lib/util.py": "# util\n",
    }


class Device:
    def __init__(self, root, name, url, passphrase="", password="secret"):
        self.name = name
        self.url = url
        self.passphrase = passphrase
        self.password = password
        self.data_dir = os.path.join(root, "data-" + name)
        self.state_dir = os.path.join(root, "state-" + name)
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)

    def settings(self, **kw):
        options: dict[str, Any] = {
            "url": self.url,
            "folder": "",
            "username": "admin",
            "password": self.password,
            "passphrase": self.passphrase,
            "device_name": self.name,
            "data_dir": self.data_dir,
            "state_dir": self.state_dir,
        }
        options.update(kw)
        return Settings(**options)

    def engine(self, **kw):
        return Engine(self.settings(**kw))

    # files ---------------------------------------------------------------

    def write_config(self, config, raw=None):
        path = os.path.join(self.data_dir, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            if raw is not None:
                handle.write(raw)
            else:
                json.dump(config, handle, ensure_ascii=False, indent=2)

    def raw_config(self):
        with open(os.path.join(self.data_dir, "config.json"), encoding="utf-8") as handle:
            return handle.read()

    def config(self):
        return jsonc.loads(self.raw_config())

    def add_plugin(self, plugin_id, files):
        base = os.path.join(self.data_dir, "plugins", plugin_id)
        for rel, text in files.items():
            path = os.path.join(base, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)

    def read_plugin(self, plugin_id, rel):
        with open(os.path.join(self.data_dir, "plugins", plugin_id, *rel.split("/")), encoding="utf-8") as handle:
            return handle.read()

    def plugin_exists(self, plugin_id):
        return os.path.isdir(os.path.join(self.data_dir, "plugins", plugin_id))

    def backup_dirs(self):
        root = os.path.join(self.state_dir, "backups")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        self.server = DavServer()
        self.root = tempfile.mkdtemp(prefix="wds-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(self.server.close)

    def device(self, name, passphrase="", password="secret", url=None):
        return Device(self.root, name, url or self.server.url, passphrase=passphrase, password=password)

    def remote(self, passphrase=""):
        return Remote(WebDAVClient(self.server.url, "admin", "secret"), passphrase)

    def latest_snapshot(self, passphrase=""):
        remote = self.remote(passphrase)
        latest = remote.get_latest()
        self.assertIsNotNone(latest)
        return latest, read_snapshot(remote.fetch_snapshot(latest))

    def snapshot_names(self):
        return [p.rsplit("/", 1)[1] for p in self.server.store.list_files("/dav/root/snapshots/")]


class FirstSyncTests(SyncTestCase):
    def test_first_sync_uploads_filtered_state(self):
        a = self.device("A")
        a.write_config(None, raw=BASE_CONFIG)
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "print('alpha')\n"))
        a.add_plugin("acme.beta", {"plugin.json": '{"id":"acme.beta","version":"0.2.0"}', "main.py": "pass\n"})
        # Hidden entries and caches are not synced.
        a.add_plugin(".hidden", {"x.txt": "no"})
        a.add_plugin("acme.alpha", {".cache": "no", "__pycache__/main.cpython-313.pyc": "no"})
        with open(os.path.join(a.data_dir, "plugins", "acme.beta", ".secret"), "w") as handle:
            handle.write("no")

        result = a.engine().sync()
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.uploaded)
        self.assertEqual(result.applied, {"config": False, "plugins": []})
        # Nothing to rewrite locally: the comments stay.
        self.assertIn("// user settings with comments", a.raw_config())

        latest, snap = self.latest_snapshot()
        self.assertEqual(latest.data["device"], "A")
        self.assertFalse(latest.data["encrypted"])
        self.assertEqual(snap.config["theme"], "paper")
        self.assertEqual(snap.config["editor"], {"fontSize": 14, "tabSize": 2})
        self.assertNotIn("apiKey", snap.config.get("ai", {}))
        self.assertEqual(snap.config["ai"], {"model": "m1"})
        self.assertNotIn("seal.webdav-sync", snap.config["plugins"]["settings"])
        self.assertEqual(snap.config["plugins"]["settings"]["acme.alpha"], {"level": 2})
        self.assertEqual(sorted(snap.manifest["plugins"]), ["acme.alpha", "acme.beta"])
        self.assertEqual(snap.manifest["plugins"]["acme.alpha"]["version"], "1.0.0")
        self.assertEqual(
            sorted(snap.manifest["plugins"]["acme.alpha"]["files"]), ["lib/util.py", "main.py", "plugin.json"]
        )
        self.assertEqual(snap.files["plugins/acme.alpha/main.py"], b"print('alpha')\n")
        self.assertEqual(a.config()["ai"]["apiKey"], "sk-local-secret")

        # Remote layout.
        self.assertTrue(self.server.store.get_file("/dav/root/latest.json"))
        self.assertTrue(self.server.store.get_file("/dav/root/devices.json"))
        devices = json.loads(self.server.store.get_file("/dav/root/devices.json")[0].decode("utf-8"))
        self.assertIn("A", devices["devices"])

        # The local state remembers the base.
        with open(os.path.join(a.state_dir, "state.json"), encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["base"]["snapshot"], latest.name)
        self.assertEqual(state["last"]["status"], "ok")

        # Second run: nothing to do and no new snapshot.
        again = a.engine().sync()
        self.assertEqual(again.status, "ok")
        self.assertFalse(again.uploaded)
        self.assertEqual(self.snapshot_names(), [latest.name])

    def test_pull_latest_without_remote_snapshot(self):
        a = self.device("A")
        a.write_config({"theme": "paper"})
        with self.assertRaises(SyncError):
            a.engine().pull_latest()
        self.assertEqual(a.config(), {"theme": "paper"})

    def test_plugin_exclude_and_disabled_sections(self):
        a = self.device("A")
        a.write_config({"theme": "paper", "x": 1})
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "a\n"))
        a.add_plugin("acme.beta", {"plugin.json": '{"id":"acme.beta","version":"1.0.0"}', "main.py": "b\n"})
        result = a.engine(exclude_plugins="acme.beta*\n# comment\n").sync()
        self.assertEqual(result.status, "ok")
        _, snap = self.latest_snapshot()
        self.assertEqual(sorted(snap.manifest["plugins"]), ["acme.alpha"])
        self.assertTrue(a.plugin_exists("acme.beta"))

        # Device B with the same exclusion never sees acme.beta, and its own acme.beta stays.
        b = self.device("B")
        b.add_plugin("acme.beta", {"main.py": "local beta\n"})
        result = b.engine(exclude_plugins="acme.beta").sync()
        self.assertEqual(result.status, "ok")
        self.assertEqual(b.config(), {"theme": "paper", "x": 1})
        self.assertTrue(b.plugin_exists("acme.alpha"))
        self.assertEqual(b.read_plugin("acme.beta", "main.py"), "local beta\n")
        self.assertEqual(b.read_plugin("acme.alpha", "main.py"), "a\n")

    def test_include_plugins_off_keeps_remote_plugins(self):
        a = self.device("A")
        a.write_config({"theme": "paper", "editor": {"fontSize": 14}})
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "a\n"))
        a.engine().sync()

        b = self.device("B")
        b.write_config({"theme": "local-b", "onlyB": True})
        b.add_plugin("acme.beta", {"main.py": "b\n"})
        # Plugins are not synced on B: B's plugins stay local, the remote plugins pass through.
        result = b.engine(include_plugins=False, conflict_policy="remote").sync()
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.uploaded)
        self.assertEqual(b.config(), {"theme": "paper", "editor": {"fontSize": 14}, "onlyB": True})
        self.assertFalse(b.plugin_exists("acme.alpha"))
        self.assertEqual(b.read_plugin("acme.beta", "main.py"), "b\n")
        _, snap = self.latest_snapshot()
        self.assertEqual(snap.config["theme"], "paper")
        self.assertEqual(snap.config["onlyB"], True)
        self.assertEqual(sorted(snap.manifest["plugins"]), ["acme.alpha"])

        # A pulls B's settings change and keeps its plugins.
        res_a = a.engine().sync()
        self.assertEqual(res_a.status, "ok")
        self.assertFalse(res_a.uploaded)
        self.assertEqual(a.config()["onlyB"], True)
        self.assertTrue(a.plugin_exists("acme.alpha"))
        self.assertFalse(a.plugin_exists("acme.beta"))

    def test_include_settings_only(self):
        a = self.device("A")
        a.write_config({"theme": "paper"})
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "a\n"))
        a.engine(include_plugins=False).sync()
        _, snap = self.latest_snapshot()
        self.assertEqual(snap.config, {"theme": "paper"})
        self.assertEqual(snap.manifest["plugins"], {})

    def test_validation_errors(self):
        a = self.device("A")
        with self.assertRaises(SyncError):
            a.engine(url="ftp://example.com/x").sync()
        with self.assertRaises(SyncError):
            a.engine(url="http://example.com/x").sync()
        with self.assertRaises(SyncError):
            a.engine(include_settings=False, include_plugins=False).sync()
        with self.assertRaises(SyncError):
            a.engine(data_dir=os.path.join(self.root, "missing")).sync()

    def test_wrong_password_and_connection_test(self):
        a = self.device("A", password="wrong")
        a.write_config({"theme": "paper"})
        with self.assertRaises(WebDAVError) as ctx:
            a.engine().sync()
        self.assertEqual(ctx.exception.status, 401)

        fresh_url = "http://127.0.0.1:%d/dav/new-root/" % self.server.httpd.server_address[1]
        ok = self.device("B", url=fresh_url)
        info = ok.engine().test_connection()
        self.assertTrue(info["ok"])
        self.assertFalse(info["exists"])
        self.assertIn("首次同步", info["message"])
        with self.assertRaises(WebDAVError) as ctx:
            ok.engine(password="nope").test_connection()
        self.assertEqual(ctx.exception.status, 401)

        # Existing remote with a snapshot: test reports it.
        existing = self.device("C")
        existing.write_config({"theme": "paper"})
        existing.engine().sync()
        info = self.device("D").engine().test_connection()
        self.assertTrue(info["exists"])
        self.assertIn("远端最新快照", info["message"])

    def test_ensure_dirs_created_by_first_upload(self):
        # Start with a brand new remote prefix that has no snapshots folder yet.
        self.server.store.dirs.discard("/dav/root/snapshots")
        self.assertNotIn("/dav/root/snapshots", self.server.store.dirs)
        a = self.device("A")
        a.write_config({"theme": "paper"})
        result = a.engine().sync()
        self.assertEqual(result.status, "ok")
        self.assertIn("/dav/root/snapshots", self.server.store.dirs)


class MultiDeviceTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.device("A")
        self.a.write_config(None, raw=BASE_CONFIG)
        self.a.add_plugin("acme.alpha", plugin_files("1.0.0", "alpha-1\n"))
        self.a.add_plugin("acme.beta", {"plugin.json": '{"id":"acme.beta","version":"0.1.0"}', "main.py": "beta-1\n"})
        self.a.engine().sync()
        self.b = self.device("B")
        self.b.engine().sync()

    def test_new_device_pulls_everything(self):
        # Excluded keys (ai/apiKey, the plugin's own settings) are never transferred; B gets
        # everything else from A in plain JSON.
        self.assertEqual(
            self.b.config(),
            {
                "theme": "paper",
                "language": "zh-CN",
                "editor": {"fontSize": 14, "tabSize": 2},
                "ai": {"model": "m1"},
                "plugins": {
                    "active": {"acme.alpha": True},
                    "settings": {"acme.alpha": {"level": 2}},
                },
            },
        )
        raw = self.b.raw_config()
        self.assertNotIn("//", raw)
        self.assertEqual(self.b.read_plugin("acme.alpha", "main.py"), "alpha-1\n")
        self.assertEqual(self.b.read_plugin("acme.alpha", "lib/util.py"), "# util\n")
        self.assertEqual(self.b.read_plugin("acme.beta", "main.py"), "beta-1\n")
        # B has nothing to upload.
        self.assertEqual(len(self.snapshot_names()), 1)

    def test_b_excluded_keys_are_kept(self):
        self.b.write_config(None, raw=BASE_CONFIG.replace("sk-local-secret", "sk-B-local"))
        # Nothing differs in the filtered config, so B stays clean.
        result = self.b.engine().sync()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.applied["config"], False)
        self.assertEqual(self.b.config()["ai"]["apiKey"], "sk-B-local")

    def test_divergent_changes_merge(self):
        # A edits tabSize and adds a plugin; B edits fontSize and updates alpha.
        raw_a = self.a.config()
        raw_a["editor"]["tabSize"] = 4
        self.a.write_config(raw_a)
        self.a.add_plugin("acme.gamma", {"plugin.json": '{"id":"acme.gamma","version":"3.0.0"}', "main.py": "gamma\n"})
        res_a = self.a.engine().sync()
        self.assertEqual(res_a.status, "ok")
        self.assertTrue(res_a.uploaded)

        raw_b = self.b.config()
        raw_b["editor"]["fontSize"] = 18
        self.b.write_config(raw_b)
        self.b.add_plugin("acme.alpha", plugin_files("1.1.0", "alpha-2\n"))
        res_b = self.b.engine().sync()
        self.assertEqual(res_b.status, "ok")
        self.assertTrue(res_b.uploaded)
        # B already had its own plugin change locally and pulls A's new plugin gamma.
        self.assertEqual(res_b.applied["plugins"], [{"id": "acme.gamma", "action": "install", "version": "3.0.0"}])

        # A syncs: pulls B's changes and keeps its own, then uploads the merge.
        res_a2 = self.a.engine().sync()
        self.assertEqual(res_a2.status, "ok")
        # B's upload already contained A's earlier changes, so A only pulls B's plugin update.
        self.assertFalse(res_a2.uploaded)
        self.assertEqual(res_a2.applied["plugins"], [{"id": "acme.alpha", "action": "update", "version": "1.1.0"}])
        cfg_a = self.a.config()
        self.assertEqual(cfg_a["editor"], {"fontSize": 18, "tabSize": 4})
        self.assertEqual(self.a.read_plugin("acme.alpha", "main.py"), "alpha-2\n")
        self.assertEqual(self.a.read_plugin("acme.alpha", "plugin.json"), plugin_files("1.1.0", "")["plugin.json"])
        self.assertTrue(self.a.plugin_exists("acme.gamma"))
        self.assertTrue(res_a2.applied["config"])

        # B syncs: gets tabSize=4 and gamma.
        res_b2 = self.b.engine().sync()
        self.assertEqual(res_b2.status, "ok")
        self.assertFalse(res_b2.uploaded)
        self.assertEqual(res_b2.applied["plugins"], [])
        cfg_b = self.b.config()
        self.assertEqual(cfg_b["editor"], {"fontSize": 18, "tabSize": 4})
        self.assertTrue(self.b.plugin_exists("acme.gamma"))
        self.assertEqual(self.b.read_plugin("acme.gamma", "main.py"), "gamma\n")
        self.assertEqual(self.remote().get_latest().name, res_b.snapshot)

        # Both are now in sync: further syncs are no-ops.
        before = len(self.snapshot_names())
        self.assertFalse(self.b.engine().sync().uploaded)
        self.assertFalse(self.a.engine().sync().uploaded)
        self.assertEqual(len(self.snapshot_names()), before)

    def test_plugin_delete_and_uninstall(self):
        # A removes acme.beta locally; B adds a new plugin.
        shutil.rmtree(os.path.join(self.a.data_dir, "plugins", "acme.beta"))
        self.a.add_plugin("acme.gamma", {"main.py": "g\n"})
        res_a = self.a.engine().sync()
        self.assertEqual(res_a.status, "ok")
        self.b.add_plugin("acme.delta", {"main.py": "d\n"})
        res_b = self.b.engine().sync()
        self.assertEqual(res_b.status, "ok")
        self.assertEqual(
            res_b.applied["plugins"],
            [
                {"id": "acme.beta", "action": "remove", "version": None},
                {"id": "acme.gamma", "action": "install", "version": None},
            ],
        )
        self.assertFalse(self.b.plugin_exists("acme.beta"))
        self.assertTrue(self.b.plugin_exists("acme.delta"))
        self.assertTrue(self.b.plugin_exists("acme.gamma"))
        res_a2 = self.a.engine().sync()
        self.assertEqual(res_a2.status, "ok")
        self.assertTrue(self.a.plugin_exists("acme.delta"))
        self.assertFalse(self.a.plugin_exists("acme.beta"))
        # The removed plugin folder is kept in the local backup.
        backups = self.b.backup_dirs()
        self.assertTrue(
            any(
                os.path.isdir(os.path.join(self.b.state_dir, "backups", name, "plugins", "acme.beta"))
                for name in backups
            )
        )

    def test_conflict_ask_blocks_until_decided(self):
        raw_a = self.a.config()
        raw_a["theme"] = "light"
        self.a.write_config(raw_a)
        raw_b = self.b.config()
        raw_b["theme"] = "dark"
        self.b.write_config(raw_b)
        self.assertTrue(self.b.engine().sync().uploaded)
        latest_before = self.remote().get_latest().name

        # Without decisions the sync reports the conflict and writes nothing.
        res = self.a.engine().sync()
        self.assertEqual(res.status, "conflict")
        self.assertEqual([c["key"] for c in res.conflicts], ["config:theme"])
        self.assertEqual(self.a.config()["theme"], "light")
        self.assertEqual(self.remote().get_latest().name, latest_before)
        self.assertEqual(self.a.backup_dirs(), [])

        # Check shows the conflict too, with both values.
        plan = self.a.engine().check()
        self.assertEqual([c["key"] for c in plan.conflicts], ["config:theme"])
        conflict = plan.conflicts[0]
        self.assertEqual(conflict["local"], "light")
        self.assertEqual(conflict["remote"], "dark")
        self.assertEqual(conflict["base"], "paper")

        # Resolve with the remote value.
        res = self.a.engine().sync({"config:theme": "remote"})
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.applied["config"])
        self.assertEqual(self.a.config()["theme"], "dark")
        # Local now equals the remote: the resolution is not re-uploaded.
        self.assertFalse(res.uploaded)
        self.assertEqual(self.remote().get_latest().name, latest_before)
        self.assertEqual(self.b.engine().sync().status, "ok")
        self.assertEqual(self.b.config()["theme"], "dark")
        self.assertTrue(self.a.backup_dirs())

    def test_conflict_resolved_to_local_uploads(self):
        raw_a = self.a.config()
        raw_a["theme"] = "solarized"
        raw_a["editor"]["fontSize"] = 20
        self.a.write_config(raw_a)
        raw_b = self.b.config()
        raw_b["theme"] = "nord"
        raw_b["editor"]["fontSize"] = 16
        self.b.write_config(raw_b)
        self.b.engine().sync()

        res = self.a.engine().sync()
        self.assertEqual(res.status, "conflict")
        self.assertEqual(sorted(c["key"] for c in res.conflicts), ["config:editor/fontSize", "config:theme"])

        decisions = {"config:theme": "local", "config:editor/fontSize": "remote"}
        res = self.a.engine().sync(decisions)
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.uploaded)
        cfg = self.a.config()
        self.assertEqual(cfg["theme"], "solarized")
        self.assertEqual(cfg["editor"]["fontSize"], 16)

        res_b = self.b.engine().sync()
        self.assertEqual(res_b.status, "ok")
        self.assertFalse(res_b.uploaded)
        cfg_b = self.b.config()
        self.assertEqual(cfg_b["theme"], "solarized")
        self.assertEqual(cfg_b["editor"]["fontSize"], 16)

    def test_conflict_policies_local_and_remote(self):
        raw_a = self.a.config()
        raw_a["theme"] = "a-theme"
        self.a.write_config(raw_a)
        raw_b = self.b.config()
        raw_b["theme"] = "b-theme"
        self.b.write_config(raw_b)
        self.b.engine().sync()

        res = self.a.engine(conflict_policy="remote").sync()
        self.assertEqual(res.status, "ok")
        self.assertEqual(self.a.config()["theme"], "b-theme")

        # Now B changes the theme; A changes it too and forces local.
        self.a.write_config(dict(self.a.config(), theme="a-theme-2"))
        self.b.write_config(dict(self.b.config(), theme="b-theme-2"))
        self.b.engine().sync()
        res = self.a.engine(conflict_policy="local").sync()
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.uploaded)
        self.assertEqual(self.a.config()["theme"], "a-theme-2")
        self.b.engine().sync()
        self.assertEqual(self.b.config()["theme"], "a-theme-2")

    def test_plugin_conflict(self):
        self.a.add_plugin("acme.alpha", plugin_files("1.0.0", "from-A\n"))
        self.b.add_plugin("acme.alpha", plugin_files("1.0.0", "from-B\n"))
        self.b.engine().sync()
        res = self.a.engine().sync()
        self.assertEqual(res.status, "conflict")
        self.assertEqual([c["key"] for c in res.conflicts], ["plugin:acme.alpha"])
        self.assertEqual(self.a.read_plugin("acme.alpha", "main.py"), "from-A\n")
        res = self.a.engine().sync({"plugin:acme.alpha": "remote"})
        self.assertEqual(res.status, "ok")
        self.assertEqual(self.a.read_plugin("acme.alpha", "main.py"), "from-B\n")

    def test_new_device_with_existing_data_conflicts(self):
        c = self.device("C")
        c.write_config({"theme": "c-theme", "onlyC": 1})
        plan = c.engine().check()
        # C has no editor section: it is added from the remote without conflict; only "theme"
        # differs on both sides.
        keys = sorted(x["key"] for x in plan.conflicts)
        self.assertEqual(keys, ["config:theme"])
        res = c.engine(conflict_policy="remote").sync()
        self.assertEqual(res.status, "ok")
        cfg = c.config()
        self.assertEqual(cfg["theme"], "paper")
        self.assertEqual(cfg["editor"], {"fontSize": 14, "tabSize": 2})
        self.assertEqual(cfg["onlyC"], 1)  # local-only key is kept

    def test_check_preview_reports_changes_without_writing(self):
        raw_b = self.b.config()
        raw_b["editor"]["fontSize"] = 22
        self.b.write_config(raw_b)
        self.assertTrue(self.b.engine().sync().uploaded)
        plan = self.a.engine().check()
        kinds = {(c["key"], c["origin"]) for c in plan.changes}
        self.assertEqual(kinds, {("config:editor/fontSize", "remote")})
        # Only the remote changed: after applying it the local state equals the remote, so
        # nothing needs to be uploaded.
        self.assertFalse(plan.upload_needed)
        self.assertTrue(plan.local_changes)
        self.assertEqual(len(self.snapshot_names()), 2)  # from setUp: A's and B's snapshot
        # apply the preview with sync
        res = self.a.engine().sync()
        self.assertEqual(res.status, "ok")
        self.assertFalse(res.uploaded)
        self.assertTrue(res.applied["config"])
        self.assertEqual(self.a.config()["editor"]["fontSize"], 22)
        self.assertEqual(len(self.snapshot_names()), 2)

    def test_412_retry_and_orphan_cleanup(self):
        raw_a = self.a.config()
        raw_a["editor"]["fontSize"] = 30
        self.a.write_config(raw_a)

        calls = {"n": 0}

        def hook(path, store):
            if path == "/dav/root/latest.json" and calls["n"] == 0:
                calls["n"] += 1
                data, _etag = store.files[path]
                # Simulate another device touching latest.json right before our PUT.
                store.add_file(path, data + b" ")

        before = self.snapshot_names()
        self.server.store.before_put = hook
        res = self.a.engine().sync()
        self.server.store.before_put = None
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.uploaded)
        self.assertEqual(calls["n"], 1)
        # The snapshot uploaded before the 412 was removed: only the first snapshot from
        # setUp and the retried upload remain.
        self.assertEqual(self.snapshot_names(), sorted([*before, res.snapshot]))
        latest = self.remote().get_latest()
        self.assertEqual(latest.name, res.snapshot)
        raw_a = self.a.config()
        self.assertEqual(raw_a["editor"]["fontSize"], 30)

    def test_encryption_roundtrip(self):
        url = "http://127.0.0.1:%d/dav/enc/" % self.server.httpd.server_address[1]
        self.server.store.dirs.update({"/dav/enc", "/dav/enc/snapshots"})
        a = self.device("EA", passphrase="correct horse", url=url)
        a.write_config({"theme": "paper", "editor": {"fontSize": 15}})
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "secret-plugin\n"))
        res = a.engine().sync()
        self.assertEqual(res.status, "ok")
        blob = self.server.store.get_file("/dav/enc/snapshots/" + res.snapshot)[0]
        self.assertTrue(blob.startswith(b"WDS1"))
        self.assertNotIn(b"secret-plugin", blob)
        self.assertNotIn(b"paper", blob)
        latest = Remote(WebDAVClient(url, "admin", "secret")).get_latest()
        self.assertTrue(latest.data["encrypted"])
        self.assertTrue(res.snapshot.endswith(".zip.enc"))

        b = self.device("EB", passphrase="correct horse", url=url)
        res = b.engine().sync()
        self.assertEqual(res.status, "ok")
        self.assertEqual(b.config()["editor"]["fontSize"], 15)
        self.assertEqual(b.read_plugin("acme.alpha", "main.py"), "secret-plugin\n")

        nopass = self.device("EC", url=url)
        with self.assertRaises(SyncError) as ctx:
            nopass.engine().sync()
        self.assertIn("passphrase", str(ctx.exception))
        wrong = self.device("ED", passphrase="wrong", url=url)
        with self.assertRaises(SyncError) as ctx:
            wrong.engine().sync()
        self.assertIn("口令", str(ctx.exception))

        # History listing works without the passphrase (names/sizes only).
        self.assertEqual(len(self.device("EE", url=url).engine().list_history()["snapshots"]), 1)

    def test_tampered_snapshot_is_rejected(self):
        latest = self.remote().get_latest()
        path = "/dav/root/snapshots/" + latest.name
        data, _etag = self.server.store.get_file(path)
        self.server.store.add_file(path, data[:-1] + bytes([data[-1] ^ 0xFF]))
        with self.assertRaises(SyncError):
            self.a.engine().sync()

    def test_force_upload(self):
        raw_b = self.b.config()
        raw_b["theme"] = "forced"
        self.b.write_config(raw_b)
        self.b.add_plugin("acme.onlyb", {"main.py": "x\n"})
        res = self.b.engine().upload()
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.uploaded)
        latest = self.remote().get_latest()
        self.assertEqual(latest.data["device"], "B")

        res_a = self.a.engine().sync()
        self.assertEqual(res_a.status, "ok")
        self.assertFalse(res_a.uploaded)
        self.assertEqual(self.a.config()["theme"], "forced")
        self.assertTrue(self.a.plugin_exists("acme.onlyb"))

    def test_keep_snapshots_prunes_old_ones(self):
        for index in range(5):
            cfg = self.a.config()
            cfg["editor"]["fontSize"] = 40 + index
            self.a.write_config(cfg)
            res = self.a.engine(keep_snapshots=2).sync()
            self.assertEqual(res.status, "ok")
            self.assertTrue(res.uploaded)
        names = self.snapshot_names()
        self.assertLessEqual(len(names), 2)
        self.assertIn(self.remote().get_latest().name, names)

    def test_restore_history_and_push(self):
        # Build up some history: snapshot 1 (alpha-1), snapshot 2 after A changes.
        first_latest = self.remote().get_latest()
        _, first_snap = self.latest_snapshot()
        cfg = self.a.config()
        cfg["editor"]["fontSize"] = 99
        self.a.write_config(cfg)
        self.a.add_plugin("acme.alpha", plugin_files("2.0.0", "alpha-9\n"))
        self.a.add_plugin("acme.extra", {"main.py": "extra\n"})
        self.a.engine().sync()
        self.b.engine().sync()
        self.assertEqual(self.b.config()["editor"]["fontSize"], 99)
        self.assertTrue(self.b.plugin_exists("acme.extra"))

        history = self.a.engine().list_history()
        names = [s["name"] for s in history["snapshots"]]
        self.assertIn(first_latest.name, names)
        self.assertTrue(history["snapshots"][0]["latest"])  # newest first
        self.assertEqual(len(names), 2)

        res = self.a.engine().restore(first_latest.name)
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.applied["config"])
        self.assertTrue(res.applied["plugins"])
        cfg = self.a.config()
        self.assertEqual(cfg["editor"]["fontSize"], 14)
        self.assertEqual(self.a.read_plugin("acme.alpha", "main.py"), "alpha-1\n")
        self.assertEqual(
            self.a.read_plugin("acme.alpha", "plugin.json"),
            first_snap.manifest and plugin_files("1.0.0", "")["plugin.json"],
        )
        self.assertFalse(self.a.plugin_exists("acme.extra"))
        # Excluded local keys survive the restore.
        self.assertEqual(cfg["ai"]["apiKey"], "sk-local-secret")
        self.assertTrue(any("-restore" in name for name in self.a.backup_dirs()))

        # Syncing after the restore publishes the rolled-back state as a new snapshot.
        res = self.a.engine().sync()
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.uploaded)
        self.assertEqual(len(self.snapshot_names()), 3)  # keepSnapshots=20: nothing pruned
        res_b = self.b.engine().sync()
        self.assertEqual(res_b.status, "ok")
        self.assertEqual(self.b.config()["editor"]["fontSize"], 14)
        self.assertEqual(self.b.read_plugin("acme.alpha", "main.py"), "alpha-1\n")
        self.assertFalse(self.b.plugin_exists("acme.extra"))

    def test_restore_missing_snapshot(self):
        with self.assertRaises(SyncError):
            self.a.engine().restore("20000101-000000-ghost-abcd.zip")

    def test_pull_latest_overwrites_local(self):
        # A publishes a newer snapshot: different config, beta removed, gamma added.
        cfg = self.a.config()
        cfg["theme"] = "remote-theme"
        cfg["editor"]["fontSize"] = 22
        self.a.write_config(cfg)
        shutil.rmtree(os.path.join(self.a.data_dir, "plugins", "acme.beta"))
        self.a.add_plugin("acme.gamma", {"plugin.json": '{"id":"acme.gamma","version":"1.0.0"}', "main.py": "g\n"})
        self.assertEqual(self.a.engine().sync().status, "ok")
        latest = self.remote().get_latest().name

        # B diverges locally before pulling.
        cfg_b = self.b.config()
        cfg_b["theme"] = "local-theme"
        cfg_b["ai"] = {"apiKey": "sk-B-local", "model": "m1"}
        self.b.write_config(cfg_b)
        self.b.add_plugin("acme.local", {"main.py": "l\n"})

        res = self.b.engine().pull_latest()
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.snapshot, latest)
        self.assertTrue(res.applied["config"])
        self.assertIn({"id": "acme.beta", "action": "remove", "version": None}, res.applied["plugins"])
        self.assertIn("acme.gamma", [item["id"] for item in res.applied["plugins"]])
        self.assertEqual(self.b.config()["theme"], "remote-theme")
        self.assertEqual(self.b.config()["editor"]["fontSize"], 22)
        self.assertEqual(self.b.read_plugin("acme.alpha", "main.py"), "alpha-1\n")
        self.assertTrue(self.b.plugin_exists("acme.gamma"))
        self.assertFalse(self.b.plugin_exists("acme.beta"))
        self.assertFalse(self.b.plugin_exists("acme.local"))
        # Excluded local keys are kept.
        self.assertEqual(self.b.config()["ai"]["apiKey"], "sk-B-local")
        self.assertTrue(any("-pull" in name for name in self.b.backup_dirs()))

        # The base now points at the pulled snapshot, so syncing does not upload or conflict.
        names_before = self.snapshot_names()
        again = self.b.engine().sync()
        self.assertEqual(again.status, "ok")
        self.assertFalse(again.uploaded)
        self.assertEqual(self.snapshot_names(), names_before)
        self.assertEqual(self.b.engine().pull_latest().applied, {"config": False, "plugins": []})


class CliAndSettingsTests(SyncTestCase):
    def test_settings_from_plugin_and_env(self):
        s = Settings.from_plugin(
            {
                "url": " https://example.com/dav/x ",
                "username": "u",
                "deviceName": "my-box",
                "includePlugins": False,
                "conflictPolicy": "bogus",
                "keepSnapshots": 1000,
                "autoInterval": -5,
                "excludeKeys": "",
            },
            password="pw",
            passphrase="pp",
        )
        self.assertEqual(s.url, "https://example.com/dav/x")
        self.assertEqual((s.password, s.passphrase), ("pw", "pp"))
        self.assertFalse(s.include_plugins)
        self.assertEqual(s.conflict_policy, "ask")
        self.assertEqual(s.keep_snapshots, 100)
        self.assertEqual(s.auto_interval, 1)
        self.assertEqual(s.key_patterns(), [])
        self.assertEqual(s.resolved_device_name(), "my-box")

        defaults = Settings.from_plugin({})
        self.assertEqual(len(defaults.key_patterns()), 12)
        self.assertIn("ai/apiKey", defaults.key_patterns())
        self.assertTrue(defaults.include_plugins and defaults.include_settings)
        self.assertEqual(defaults.conflict_policy, "ask")
        self.assertEqual(defaults.url, "https://dav.jianguoyun.com/dav")
        self.assertEqual(defaults.folder, "winc")
        self.assertEqual(defaults.resolved_url(), "https://dav.jianguoyun.com/dav/winc/")
        self.assertTrue(defaults.auto_sync)
        self.assertEqual(defaults.auto_interval, 360)
        self.assertEqual(defaults.keep_snapshots, 20)
        self.assertFalse(defaults.configured())

    def test_resolved_url_with_folder(self):
        self.assertEqual(
            Settings(url="https://dav.jianguoyun.com/dav/", folder="winc").resolved_url(),
            "https://dav.jianguoyun.com/dav/winc/",
        )
        self.assertEqual(
            Settings(url="https://dav.jianguoyun.com/dav", folder="/sync/").resolved_url(),
            "https://dav.jianguoyun.com/dav/sync/",
        )
        self.assertEqual(
            Settings(url="https://dav.jianguoyun.com/dav/winc/", folder="winc").resolved_url(),
            "https://dav.jianguoyun.com/dav/winc/",
        )
        self.assertEqual(
            Settings(url="https://dav.jianguoyun.com/dav", folder="").resolved_url(),
            "https://dav.jianguoyun.com/dav",
        )
        self.assertEqual(
            Settings(url="https://dav.jianguoyun.com/dav", folder="team/winc").resolved_url(),
            "https://dav.jianguoyun.com/dav/team/winc/",
        )
        self.assertTrue(Settings(url="https://dav.jianguoyun.com/dav", username="u", password="p").configured())
        self.assertFalse(Settings(url="https://dav.jianguoyun.com/dav", username="u").configured())
        self.assertFalse(Settings(url="https://dav.jianguoyun.com/dav", password="p").configured())

        env = {
            "WDS_URL": "https://example.com/dav/y",
            "WDS_USERNAME": "u2",
            "WDS_PASSWORD": "p2",
            "WDS_PASSPHRASE": "",
            "WDS_DEVICE_NAME": "env-box",
            "WDS_DATA_DIR": "/tmp/data",
            "WDS_INCLUDE_SETTINGS": "false",
            "WDS_INCLUDE_PLUGINS": "true",
            "WDS_CONFLICT_POLICY": "remote",
            "WDS_KEEP_SNAPSHOTS": "3",
            "WDS_EXCLUDE_KEYS": "ai/apiKey\nterminal/shell",
            "WDS_EXCLUDE_PLUGINS": "acme.*",
            "WDS_STATE_DIR": "/tmp/state",
        }
        e = Settings.from_env(env)
        self.assertEqual(
            (e.url, e.username, e.password, e.device_name), ("https://example.com/dav/y", "u2", "p2", "env-box")
        )
        self.assertFalse(e.include_settings)
        self.assertEqual(e.conflict_policy, "remote")
        self.assertEqual(e.keep_snapshots, 3)
        self.assertEqual(e.key_patterns(), ["ai/apiKey", "terminal/shell"])
        self.assertEqual(e.plugin_patterns(), ["acme.*"])
        self.assertEqual(e.resolved_state_dir(), os.path.abspath("/tmp/state"))
        # Absent variables fall back to defaults.
        bare = Settings.from_env({})
        self.assertEqual(len(bare.key_patterns()), 12)

    def test_cli_env_flow(self):
        a = self.device("A")
        a.write_config({"theme": "paper"})
        a.engine().sync()
        b = self.device("B")
        env = dict(os.environ)
        env.update(
            {
                "WDS_URL": self.server.url,
                "WDS_FOLDER": "",
                "WDS_USERNAME": "admin",
                "WDS_PASSWORD": "secret",
                "WDS_DEVICE_NAME": "cli-B",
                "WDS_DATA_DIR": b.data_dir,
                "WDS_STATE_DIR": b.state_dir,
            }
        )
        orig = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(env)
            self.assertEqual(Settings.from_env().password, "secret")
            result = b.engine().sync()
            self.assertEqual(result.status, "ok")
            self.assertEqual(b.config(), {"theme": "paper"})
        finally:
            os.environ.clear()
            os.environ.update(orig)


class FakeTransport:
    def __init__(self, secrets=None):
        self.notifications = []
        self.requests = []
        self.secrets = secrets or {}

    def notify(self, method, params=None):
        self.notifications.append((method, params))

    def request(self, method, params=None, timeout=15):
        self.requests.append((method, params))
        if method == "winc/getSecret":
            key = (params or {})["key"]
            return {"value": self.secrets.get(key)}
        if method == "winc/showPage":
            return None
        raise RuntimeError("unexpected request %s" % method)

    def renders(self):
        return [params["nodes"] for method, params in self.notifications if method == "winc/render"]

    def last_nodes(self):
        return self.renders()[-1]


def walk(nodes):
    for node in nodes:
        yield node
        if node.get("type") == "box":
            yield from walk(node.get("children", []))


def find_button(nodes, button_id):
    for node in walk(nodes):
        if node.get("type") == "button" and node.get("id") == button_id:
            return node
    return None


def texts(nodes):
    return [n.get("text", "") for n in walk(nodes) if n.get("type") == "text"]


class UiTests(SyncTestCase):
    def make_ui(self, device, secrets=None):
        transport = FakeTransport(secrets or {"password": "secret", "passphrase": ""})
        ui = Ui(transport, None)
        settings = {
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
            "autoSync": False,
            "autoInterval": 360,
            "excludeKeys": Settings().exclude_keys,
            "excludePlugins": "",
        }
        ui.handle({"method": "winc/initialize", "params": {"locale": "zh-CN", "settings": settings}})
        return ui, transport

    def open_page(self, ui):
        ui.handle({"method": "winc/pageOpened", "params": {"page": "sync", "tab": 7}})

    def click(self, ui, click_id, item=None):
        params = {"page": "sync", "tab": 7, "id": click_id}
        if item is not None:
            params["item"] = item
        ui.handle({"method": "winc/click", "params": params})

    def test_initialize_sets_status_and_secrets(self):
        dev = self.device("A")
        ui, transport = self.make_ui(dev)
        self.assertEqual(transport.requests[0], ("winc/getSecret", {"key": "password"}))
        self.assertEqual(transport.requests[1], ("winc/getSecret", {"key": "passphrase"}))
        status = [p for m, p in transport.notifications if m == "winc/setStatus"]
        self.assertEqual(status[-1]["id"], "sync")
        self.assertIn("WebDAV", status[-1]["text"])
        # Clicking the status item opens the page.
        ui.handle({"method": "winc/statusClicked", "params": {"id": "sync"}})
        self.assertIn(("winc/showPage", {"page": "sync", "focus": True}), transport.requests)

    def test_unconfigured_page_shows_warning(self):
        transport = FakeTransport({"password": None, "passphrase": None})
        ui = Ui(transport, None)
        ui.handle({"method": "winc/initialize", "params": {"locale": "zh-CN", "settings": {}}})
        self.open_page(ui)
        self.assertEqual(transport.renders()[-1][0]["type"], "heading")
        joined = " ".join(texts(transport.last_nodes()))
        self.assertIn("尚未配置", joined)
        # An unconfigured plugin never registers a status item, and the action buttons are disabled.
        status = [p for m, p in transport.notifications if m == "winc/setStatus"]
        self.assertTrue(all(p.get("text") is None for p in status))
        self.assertTrue(find_button(transport.last_nodes(), "sync").get("disabled"))
        self.assertTrue(find_button(transport.last_nodes(), "check").get("disabled"))

    def test_sync_check_history_restore_flow(self):
        a = self.device("A")
        a.write_config(None, raw=BASE_CONFIG)
        a.add_plugin("acme.alpha", plugin_files("1.0.0", "alpha-1\n"))
        first = a.engine().sync()
        ui, transport = self.make_ui(a)
        self.open_page(ui)
        # pageOpened: title, initial render, automatic check.
        titles = [p for m, p in transport.notifications if m == "winc/setTitle"]
        self.assertEqual(titles, [{"page": "sync", "tab": 7, "title": "WebDAV 同步"}])
        self.assertIn("没有未同步的更改", " ".join(texts(transport.last_nodes())))
        # Change something locally and check the preview.
        cfg = a.config()
        cfg["editor"]["fontSize"] = 21
        a.write_config(cfg)
        self.click(ui, "check")
        nodes = transport.last_nodes()
        tree = next(n for n in walk(nodes) if n.get("type") == "tree" and n.get("id") == "changes")
        self.assertEqual(tree["items"][0]["text"].split("  —  ")[0], "editor/fontSize")
        self.assertIn("仅本地修改", tree["items"][0]["text"])
        self.assertIn("21", tree["items"][0]["detail"])
        # Click the change item to select it and re-render.
        self.click(ui, "changes", tree["items"][0]["id"])
        self.assertTrue(any(m == "winc/render" for m, _ in transport.notifications))
        # Sync now.
        self.click(ui, "sync")
        self.assertIn("同步完成", " ".join(texts(transport.last_nodes())))
        self.assertEqual(self.remote().get_latest().data["device"], "A")
        status = [p for m, p in transport.notifications if m == "winc/setStatus"][-1]
        self.assertIn("✓", status["text"])

        # History: list, select, restore with confirmation.
        self.click(ui, "history")
        nodes = transport.last_nodes()
        history_tree = next(n for n in walk(nodes) if n.get("type") == "tree" and n.get("id") == "history-list")
        names = [item["id"] for item in history_tree["items"]]
        self.assertIn(first.snapshot, names)
        self.assertIsNotNone(find_button(nodes, "history"))  # button still there
        # Winc drops nodes whose id repeats an earlier clickable node, so all ids must be unique.
        node_ids = [n["id"] for n in walk(nodes) if n.get("type") in ("button", "tree", "link") and n.get("id")]
        self.assertEqual(len(node_ids), len(set(node_ids)))
        self.click(ui, "history-list", first.snapshot)
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "restore"))
        self.click(ui, "restore")
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "restore-confirm"))
        self.assertIn("确认恢复", " ".join(texts(nodes)))
        self.click(ui, "restore-confirm")
        nodes = transport.last_nodes()
        self.assertIn("已恢复快照", " ".join(texts(nodes)))
        self.assertEqual(a.config()["editor"]["fontSize"], 14)

        # Force upload needs a confirmation step.
        self.click(ui, "upload")
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "upload-confirm"))
        self.click(ui, "upload-cancel")
        self.assertIsNone(find_button(transport.last_nodes(), "upload-confirm"))

        # Test connection button.
        self.click(ui, "test")
        self.assertIn("连接成功", " ".join(texts(transport.last_nodes())))

    def test_pull_latest_ui_requires_confirmation(self):
        a = self.device("A")
        a.write_config({"theme": "remote-theme"})
        a.engine().sync()
        b = self.device("B")
        b.engine().sync()
        cfg_b = b.config()
        cfg_b["theme"] = "local-theme"
        b.write_config(cfg_b)
        ui, transport = self.make_ui(b)
        self.open_page(ui)
        self.click(ui, "pull")
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "pull-confirm"))
        self.assertEqual(b.config()["theme"], "local-theme")
        self.click(ui, "pull-cancel")
        self.assertIsNone(find_button(transport.last_nodes(), "pull-confirm"))
        self.click(ui, "pull")
        self.click(ui, "pull-confirm")
        nodes = transport.last_nodes()
        self.assertIn("已拉取远端最新快照", " ".join(texts(nodes)))
        self.assertEqual(b.config()["theme"], "remote-theme")
        status = [p for m, p in transport.notifications if m == "winc/setStatus"][-1]
        self.assertIn("✓", status["text"])

    def test_conflict_ui_decisions(self):
        a = self.device("A")
        a.write_config({"theme": "paper", "editor": {"fontSize": 14}})
        a.engine().sync()
        b = self.device("B")
        b.engine().sync()
        cfg_b = b.config()
        cfg_b["theme"] = "dark"
        b.write_config(cfg_b)
        b.engine().sync()
        cfg_a = a.config()
        cfg_a["theme"] = "light"
        a.write_config(cfg_a)

        ui, transport = self.make_ui(a)
        self.open_page(ui)  # auto check finds the conflict
        nodes = transport.last_nodes()
        self.assertIn("冲突", " ".join(texts(nodes)))
        self.assertIsNotNone(find_button(nodes, "dec-0-l"))
        self.assertIsNotNone(find_button(nodes, "dec-0-r"))
        self.click(ui, "dec-0-r")  # choose remote -> check clears conflict -> auto sync
        nodes = transport.last_nodes()
        self.assertEqual(a.config()["theme"], "dark")
        joined = " ".join(texts(nodes))
        self.assertTrue("已从远端更新" in joined or "同步完成" in joined, joined)
        # Local now equals the remote, so no new snapshot was uploaded.
        self.assertEqual(len(self.snapshot_names()), 2)

    def test_conflict_ui_undo_before_all_decided(self):
        a = self.device("A")
        a.write_config({"theme": "paper", "editor": {"fontSize": 14}})
        a.engine().sync()
        b = self.device("B")
        b.engine().sync()
        cfg_b = b.config()
        cfg_b["theme"] = "dark"
        cfg_b["editor"]["fontSize"] = 20
        b.write_config(cfg_b)
        b.engine().sync()
        cfg_a = a.config()
        cfg_a["theme"] = "light"
        cfg_a["editor"]["fontSize"] = 30
        a.write_config(cfg_a)

        ui, transport = self.make_ui(a)
        self.open_page(ui)
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "dec-0-l"))
        self.assertIsNotNone(find_button(nodes, "dec-1-l"))
        self.click(ui, "dec-0-l")
        nodes = transport.last_nodes()
        # First conflict is decided (keep local), second is still open, nothing synced yet.
        self.assertIsNotNone(find_button(nodes, "undo-0"))
        self.assertIsNotNone(find_button(nodes, "dec-1-r"))
        self.assertEqual(a.config()["theme"], "light")
        self.click(ui, "undo-0")
        nodes = transport.last_nodes()
        self.assertIsNotNone(find_button(nodes, "dec-0-r"))
        self.assertEqual(a.config()["theme"], "light")
        # Decide both.
        self.click(ui, "dec-0-l")
        self.click(ui, "dec-1-r")
        self.assertEqual(a.config()["theme"], "light")
        self.assertEqual(a.config()["editor"]["fontSize"], 20)

    def test_settings_change_refreshes_status(self):
        dev = self.device("A")
        ui, transport = self.make_ui(dev)
        # Winc wraps the new settings map in {"settings": ...}.
        ui.handle({"method": "winc/settingsChanged", "params": {"settings": {}}})
        status = [p for m, p in transport.notifications if m == "winc/setStatus"][-1]
        self.assertEqual(status, {"id": "sync", "text": None})
        # Reconfiguring through settings brings the status item back.
        ui.handle(
            {
                "method": "winc/settingsChanged",
                "params": {"settings": {"url": dev.url, "folder": "", "username": "admin", "deviceName": "A"}},
            }
        )
        status = [p for m, p in transport.notifications if m == "winc/setStatus"][-1]
        self.assertEqual(status["id"], "sync")
        self.assertIn("WebDAV", status["text"])

    def test_exit_stops_the_loop(self):
        dev = self.device("A")
        ui, _transport = self.make_ui(dev)
        self.assertFalse(ui.exit_event.is_set())
        ui.handle({"method": "winc/exit", "params": {}})
        self.assertTrue(ui.exit_event.is_set())


if __name__ == "__main__":
    unittest.main()
