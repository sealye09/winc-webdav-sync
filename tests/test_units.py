import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webdav_sync import PLUGIN_ID, crypto, exclude, jsonc, util
from webdav_sync.merge import merge_configs, merge_plugins
from webdav_sync.state import SyncLock


class JsoncTests(unittest.TestCase):
    def test_comments_and_trailing_commas(self):
        text = """{
  // line comment
  "a": 1, /* block */
  "b": "http://x//y /* not a comment */",
  "c": [1, 2, ],
  "d": {"e": true,},
}
"""
        self.assertEqual(
            jsonc.loads(text),
            {"a": 1, "b": "http://x//y /* not a comment */", "c": [1, 2], "d": {"e": True}},
        )

    def test_empty_and_bytes(self):
        self.assertEqual(jsonc.loads(b""), {})
        self.assertEqual(jsonc.loads(b'\xef\xbb\xbf{"a":1}'), {"a": 1})

    def test_dumps_roundtrip(self):
        value = {"k": "中文", "n": [1, 2.5, None]}
        self.assertEqual(jsonc.loads(jsonc.dumps(value)), value)
        self.assertTrue(jsonc.dumps(value).endswith("\n"))

    def test_canonical_hash_independent_of_order(self):
        self.assertEqual(jsonc.canonical_hash({"a": 1, "b": 2}), jsonc.canonical_hash({"b": 2, "a": 1}))
        self.assertNotEqual(jsonc.canonical_hash({"a": 1}), jsonc.canonical_hash({"a": True}))


class ExcludeTests(unittest.TestCase):
    def test_parse_patterns(self):
        self.assertEqual(exclude.parse_patterns("# c\n\n ai/apiKey \n\nplugins/dev\n"), ["ai/apiKey", "plugins/dev"])

    def test_pattern_matching(self):
        self.assertTrue(exclude.pattern_matches("ai/apiKey", ("ai", "apiKey")))
        self.assertFalse(exclude.pattern_matches("ai/apiKey", ("ai",)))
        self.assertTrue(exclude.pattern_matches("remote/env", ("remote", "env", "PATH")))
        self.assertTrue(
            exclude.pattern_matches("plugins/settings/seal.webdav-sync", ("plugins", "settings", "seal.webdav-sync"))
        )
        self.assertTrue(
            exclude.pattern_matches(
                "plugins/settings/seal.webdav-sync", ("plugins", "settings", "seal.webdav-sync", "url")
            )
        )
        self.assertTrue(exclude.pattern_matches("plugins/dev", ("plugins", "dev", "x")))
        self.assertTrue(exclude.pattern_matches("plugins.*", ("plugins", "seal.webdav-sync")))
        self.assertTrue(exclude.pattern_matches("plugins/*", ("plugins", "x")))
        self.assertTrue(exclude.pattern_matches("network/**", ("network", "proxy", "https")))
        self.assertTrue(exclude.pattern_matches("network.proxy", ("network", "proxy")))
        self.assertFalse(exclude.pattern_matches("plugins/dev", ("plugins", "devtools")))
        self.assertFalse(exclude.pattern_matches("terminal/shell", ("terminal", "shells")))

    def test_filter_and_apply(self):
        local = {
            "theme": "paper",
            "ai": {"apiKey": "secret", "model": "m"},
            "editor": {"fontSize": 14, "tabSize": 2},
            "remote": {"env": {"A": "1"}, "hosts": [{"h": 1}], "other": True},
            "only": {"excluded": 1, "kept": 2},
        }
        patterns = exclude.parse_patterns("ai/apiKey\nremote/env\nremote/hosts\nonly/excluded")
        filtered = exclude.filter_config(local, patterns)
        self.assertEqual(
            filtered,
            {
                "theme": "paper",
                "ai": {"model": "m"},
                "editor": {"fontSize": 14, "tabSize": 2},
                "remote": {"other": True},
                "only": {"kept": 2},
            },
        )
        merged = {"theme": "dark", "editor": {"fontSize": 16}, "new": {"x": 1}}
        applied = exclude.apply_filtered(local, merged, patterns)
        self.assertEqual(applied["theme"], "dark")
        self.assertEqual(applied["editor"], {"fontSize": 16})
        self.assertEqual(applied["new"], {"x": 1})
        self.assertEqual(applied["ai"], {"apiKey": "secret"})
        self.assertEqual(applied["remote"], {"env": {"A": "1"}, "hosts": [{"h": 1}]})
        self.assertEqual(applied["only"], {"excluded": 1})
        self.assertNotIn("kept", applied["only"])
        self.assertEqual(exclude.filter_config(applied, patterns), merged)
        # Key order of the local file is kept where keys still exist.
        self.assertEqual(list(applied.keys())[:2], ["theme", "ai"])

    def test_plugin_excluded(self):
        self.assertTrue(exclude.plugin_excluded("acme.beta", ["acme.beta*"]))
        self.assertTrue(exclude.plugin_excluded("acme.beta", ["acme.*"]))
        self.assertFalse(exclude.plugin_excluded("acme.alpha", ["acme.beta"]))


class MergeTests(unittest.TestCase):
    def test_clean_two_way_merge(self):
        base = {"a": 1, "b": {"x": 1, "y": 2}, "c": 3}
        local = {"a": 1, "b": {"x": 10, "y": 2}, "c": 3}
        remote = {"a": 2, "b": {"x": 1, "y": 2}, "d": 4}
        merged, conflicts, changes = merge_configs(base, local, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"a": 2, "b": {"x": 10, "y": 2}, "d": 4})
        keys = {(c["key"], c["origin"]) for c in changes}
        self.assertEqual(
            keys,
            {("config:a", "remote"), ("config:b/x", "local"), ("config:c", "remote"), ("config:d", "remote")},
        )
        # "c" was deleted remotely (unchanged locally) -> the deletion wins.
        self.assertNotIn("c", merged)

    def test_local_delete_vs_remote_unchanged(self):
        base = {"a": {"x": 1}, "b": 2}
        local = {"b": 2}
        remote = {"a": {"x": 1}, "b": 2}
        merged, conflicts, _ = merge_configs(base, local, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"b": 2})

    def test_delete_vs_modify_conflicts(self):
        base = {"a": {"x": 1}, "b": 2}
        local = {"b": 2}
        remote = {"a": {"x": 5}, "b": 2}
        merged, conflicts, _ = merge_configs(base, local, remote)
        # The deletion is detected per key: a/x was deleted locally and modified remotely.
        self.assertEqual([c["key"] for c in conflicts], ["config:a/x"])
        self.assertFalse(conflicts[0]["localPresent"])
        self.assertEqual(conflicts[0]["remote"], 5)
        # a stays (conflict key kept locally as a placeholder); the untouched key is removed.
        self.assertEqual(merged, {"b": 2})

    def test_both_added_dicts_merge_keys(self):
        merged, conflicts, _ = merge_configs({}, {"a": {"x": 1}}, {"a": {"y": 2}})
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"a": {"x": 1, "y": 2}})

    def test_type_change_conflict(self):
        merged, conflicts, _ = merge_configs({"a": 1}, {"a": {"x": 1}}, {"a": 2})
        self.assertEqual([c["key"] for c in conflicts], ["config:a"])
        self.assertEqual(merged, {"a": {"x": 1}})

    def test_conflict_policies(self):
        base = {"theme": "paper"}
        local = {"theme": "light"}
        remote = {"theme": "dark"}
        merged, conflicts, changes = merge_configs(base, local, remote, "ask", None)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["key"], "config:theme")
        self.assertEqual(changes[0]["decision"], None)
        merged, conflicts, _ = merge_configs(base, local, remote, "local", None)
        self.assertEqual((merged, conflicts), ({"theme": "light"}, []))
        merged, conflicts, _ = merge_configs(base, local, remote, "remote", None)
        self.assertEqual((merged, conflicts), ({"theme": "dark"}, []))
        merged, conflicts, changes = merge_configs(base, local, remote, "ask", {"config:theme": "remote"})
        self.assertEqual((merged, conflicts), ({"theme": "dark"}, []))
        self.assertEqual(changes[0]["decision"], "remote")

    def test_true_and_number_are_different(self):
        _merged, conflicts, _ = merge_configs({"a": 0}, {"a": 1}, {"a": True})
        self.assertEqual(len(conflicts), 1)

    def test_remote_delete_only(self):
        base = {"a": 1, "b": 2}
        local = {"a": 1, "b": 2}
        remote = {"b": 2}
        merged, conflicts, changes = merge_configs(base, local, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"b": 2})
        self.assertEqual(changes[0]["key"], "config:a")
        self.assertFalse(changes[0]["mergedPresent"])

    def test_plugins_merge(self):
        def state(version, digest):
            return {"version": version, "files": {"main.py": digest}}

        base = {
            "a": state("1.0", "h1"),
            "b": state("1.0", "h2"),
            "c": state("1.0", "h3"),
            "z": state("1.0", "h9"),
        }
        local = {
            "a": state("1.0", "h1"),
            "b": state("1.0", "h2b"),
            "c": state("1.0", "h3"),
            "d": state("1.0", "h4"),
            "z": state("1.0", "h9b"),
        }
        remote = {
            "a": state("2.0", "h1new"),
            "b": state("1.0", "h2"),
            "e": state("1.0", "h5"),
        }
        merged, conflicts, changes = merge_plugins(base, local, remote)
        # z: modified locally while deleted remotely -> conflict; everything else merges cleanly.
        self.assertEqual([c["key"] for c in conflicts], ["plugin:z"])
        self.assertEqual(sorted(merged), ["a", "b", "d", "e", "z"])
        self.assertEqual(merged["a"]["version"], "2.0")
        self.assertEqual(merged["b"]["files"], {"main.py": "h2b"})
        self.assertNotIn("c", merged)
        origins = {c["path"][0]: c["origin"] for c in changes}
        self.assertEqual(
            origins, {"a": "remote", "b": "local", "c": "remote", "d": "local", "e": "remote", "z": "conflict"}
        )
        merged, conflicts, _ = merge_plugins(base, local, remote, decisions={"plugin:z": "remote"})
        self.assertEqual(conflicts, [])
        self.assertNotIn("z", merged)
        merged, conflicts, _ = merge_plugins(base, local, remote, decisions={"plugin:z": "local"})
        self.assertEqual(conflicts, [])
        self.assertEqual(merged["z"]["files"], {"main.py": "h9b"})

    def test_plugin_conflict_and_decisions(self):
        base = {"a": {"version": "1.0", "files": {"f": "1"}}}
        local = {"a": {"version": "1.0", "files": {"f": "2"}}}
        remote = {"a": {"version": "1.0", "files": {"f": "3"}}}
        merged, conflicts, _ = merge_plugins(base, local, remote)
        self.assertEqual([c["key"] for c in conflicts], ["plugin:a"])
        merged, conflicts, _ = merge_plugins(base, local, remote, decisions={"plugin:a": "remote"})
        self.assertEqual((merged, conflicts), ({"a": remote["a"]}, []))
        merged, conflicts, _ = merge_plugins(base, local, {}, "ask", None)
        self.assertEqual([c["key"] for c in conflicts], ["plugin:a"])


class CryptoTests(unittest.TestCase):
    def test_chacha20_block_rfc8439(self):
        key = bytes(range(32))
        nonce = bytes.fromhex("000000090000004a00000000")
        block = crypto.chacha20_block(key, 1, nonce)
        expected = bytes.fromhex(
            "10f1e7e4d13b5915500fdd1fa32071c4c7d1f4c733c06803"
            "0422aa9ac3d46c4ed2826446079faa0914c2d705d98b02a2"
            "b5129cd1de164eb9cbd083e8a2503c4e"
        )
        self.assertEqual(block, expected)

    def test_chacha20_xor_rfc8439(self):
        key = bytes(range(32))
        nonce = bytes.fromhex("000000000000004a00000000")
        plaintext = b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it."
        expected = bytes.fromhex(
            "6e2e359a2568f98041ba0728dd0d6981"
            "e97e7aec1d4360c20a27afccfd9fae0b"
            "f91b65c5524733ab8f593dabcd62b357"
            "1639d624e65152ab8f530c359f0861d8"
            "07ca0dbf500d6a6156a38e088a22b65e"
            "52bc514d16ccf806818ce91ab7793736"
            "5af90bbf74a35be6b40b8eedf2785e42"
            "874d"
        )
        self.assertEqual(crypto.chacha20_xor(key, nonce, plaintext, 1), expected)

    def test_poly1305_rfc8439(self):
        key = bytes.fromhex("85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b")
        tag = crypto.poly1305(key, b"Cryptographic Forum Research Group")
        self.assertEqual(tag.hex(), "a8061dc1305136c6c22b8baf0c0127a9")

    def test_aead_rfc8439(self):
        key = bytes.fromhex("808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f")
        nonce = bytes.fromhex("070000004041424344454647")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        plaintext = b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it."
        sealed = crypto.aead_encrypt(key, nonce, plaintext, aad)
        expected_ct = bytes.fromhex(
            "d31a8d34648e60db7b86afbc53ef7ec2"
            "a4aded51296e08fea9e2b5a736ee62d6"
            "3dbea45e8ca9671282fafb69da92728b"
            "1a71de0a9e060b2905d6a5b67ecd3b36"
            "92ddbd7f2d778b8c9803aee328091b58"
            "fab324e4fad675945585808b4831d7bc"
            "3ff4def08e4b7a9de576d26586cec64b"
            "6116"
        )
        expected_tag = bytes.fromhex("1ae10b594f09e26a7e902ecbd0600691")
        self.assertEqual(sealed, expected_ct + expected_tag)
        self.assertEqual(crypto.aead_decrypt(key, nonce, sealed, aad), plaintext)
        tampered = bytearray(sealed)
        tampered[0] ^= 1
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(key, nonce, bytes(tampered), aad)
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(key, nonce, sealed, aad + b"x")

    def test_blob_roundtrip(self):
        data = b"hello snapshot" * 100
        blob = crypto.encrypt_blob("pass phrase", data, b"aad")
        self.assertTrue(blob.startswith(b"WDS1"))
        self.assertNotIn(b"hello snapshot", blob)
        self.assertEqual(crypto.decrypt_blob("pass phrase", blob, b"aad"), data)
        with self.assertRaises(crypto.CryptoError):
            crypto.decrypt_blob("wrong", blob, b"aad")
        with self.assertRaises(crypto.CryptoError):
            crypto.decrypt_blob("pass phrase", blob, b"other")
        with self.assertRaises(crypto.CryptoError):
            crypto.decrypt_blob("pass phrase", b"WDS1short", b"aad")

    def test_random_nonce_per_encryption(self):
        a = crypto.encrypt_blob("p", b"same")
        b = crypto.encrypt_blob("p", b"same")
        self.assertNotEqual(a, b)
        self.assertEqual(crypto.decrypt_blob("p", a), b"same")


class LockTests(unittest.TestCase):
    def test_lock_is_exclusive_and_released(self):
        from webdav_sync import SyncError

        with tempfile.TemporaryDirectory() as tmp:
            first = SyncLock(tmp)
            first.acquire()
            self.assertTrue(os.path.exists(os.path.join(tmp, ".lock")))
            second = SyncLock(tmp)
            with self.assertRaises(SyncError):
                second.acquire(wait_seconds=0.3)
            first.release()
            second.acquire(wait_seconds=1)
            second.release()

    def test_stale_lock_of_dead_pid_is_broken(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".lock"), "w") as handle:
                json.dump({"pid": 999999, "time": 0}, handle)
            lock = SyncLock(tmp)
            lock.acquire(wait_seconds=1)
            lock.release()


class StateDirTests(unittest.TestCase):
    def test_default_state_dir_follows_plugin_id(self):
        self.assertEqual(util.STATE_DIR_NAME, PLUGIN_ID)
        self.assertEqual(util.STATE_DIR_NAME, "seal.webdav-sync")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WDS_STATE_DIR", None)
            path = util.default_state_dir()
        self.assertEqual(os.path.basename(path), "seal.webdav-sync")

    def test_state_dir_override_wins(self):
        with mock.patch.dict(os.environ, {"WDS_STATE_DIR": os.path.join("some", "dir")}):
            self.assertEqual(util.default_state_dir(), os.path.abspath(os.path.join("some", "dir")))


if __name__ == "__main__":
    unittest.main()
