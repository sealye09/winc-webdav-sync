import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import bump_version


def make_project(root: Path) -> None:
    (root / "webdav_sync").mkdir()
    (root / "webdav_sync" / "__init__.py").write_text(
        'PLUGIN_ID = "x.y"\nVERSION = "0.1.0"\n', encoding="utf-8", newline=""
    )
    (root / "plugin.json").write_text(
        '{\n  "id": "x.y",\n  "version": "0.1.0",\n  "nested": {\n    "version": "9.9.9"\n  }\n}\n',
        encoding="utf-8",
        newline="",
    )
    (root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.0"\n', encoding="utf-8", newline="")
    (root / "uv.lock").write_text(
        '[[package]]\nname = "winc-webdav-sync"\nversion = "0.1.0"\nsource = { virtual = "." }\n\n'
        '[[package]]\nname = "ruff"\nversion = "0.17.8"\n',
        encoding="utf-8",
        newline="",
    )
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## 0.1.0\n\n- First.\n", encoding="utf-8", newline="")


def run_main(argv, root: Path) -> int:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return bump_version.main(argv, root=root)


class VersionScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        make_project(self.root)

    def test_next_version_kinds_and_validation(self):
        self.assertEqual(bump_version.next_version("0.2.1", "patch"), "0.2.2")
        self.assertEqual(bump_version.next_version("0.2.1", "minor"), "0.3.0")
        self.assertEqual(bump_version.next_version("0.2.1", "major"), "1.0.0")
        self.assertEqual(bump_version.next_version("0.2.1", "1.2.3"), "1.2.3")
        for bad in ("0.2.1", "0.2.0", "v1.0.0", "1.2", "next"):
            with self.assertRaises(ValueError):
                bump_version.next_version("0.2.1", bad)

    def test_apply_version_updates_every_file(self):
        changed = bump_version.apply_version(self.root, "0.3.0", notes=["Added X.", "Fixed Y."], use_uv=False)
        self.assertEqual(
            sorted(changed),
            sorted(["webdav_sync/__init__.py", "plugin.json", "pyproject.toml", "uv.lock", "CHANGELOG.md"]),
        )
        self.assertEqual(bump_version.read_current(self.root), "0.3.0")
        manifest = json.loads((self.root / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "0.3.0")
        self.assertEqual(manifest["nested"]["version"], "9.9.9")
        self.assertIn('version = "0.3.0"', (self.root / "pyproject.toml").read_text(encoding="utf-8"))
        lock = (self.root / "uv.lock").read_text(encoding="utf-8")
        self.assertIn('name = "winc-webdav-sync"\nversion = "0.3.0"', lock)
        self.assertIn('name = "ruff"\nversion = "0.17.8"', lock)
        changelog = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertTrue(changelog.startswith("# Changelog\n\n## 0.3.0\n\n- Added X.\n- Fixed Y.\n\n## 0.1.0\n"))
        self.assertEqual(bump_version.check_versions(self.root), [])

    def test_apply_is_idempotent_and_keeps_existing_changelog_section(self):
        bump_version.apply_version(self.root, "0.3.0", notes=["Added X."], use_uv=False)
        before = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertEqual(bump_version.apply_version(self.root, "0.3.0", notes=["Other note."], use_uv=False), [])
        self.assertEqual((self.root / "CHANGELOG.md").read_text(encoding="utf-8"), before)

    def test_changelog_without_notes_gets_todo_bullet(self):
        bump_version.apply_version(self.root, "0.2.0", use_uv=False)
        changelog = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## 0.2.0\n\n- TODO: describe this release.\n", changelog)

    def test_check_reports_mismatched_files(self):
        bump_version.apply_version(self.root, "0.3.0", use_uv=False)
        pyproject = self.root / "pyproject.toml"
        pyproject.write_text(pyproject.read_text(encoding="utf-8").replace('"0.3.0"', '"0.2.9"'), encoding="utf-8")
        problems = bump_version.check_versions(self.root)
        self.assertTrue(any(problem.startswith("pyproject.toml") for problem in problems), problems)

    def test_check_reports_missing_changelog_section(self):
        problems = bump_version.check_versions(self.root, expected="0.3.0")
        self.assertTrue(any("CHANGELOG.md" in problem for problem in problems), problems)

    def test_main_cli_bump_and_check(self):
        self.assertEqual(run_main(["minor", "--no-uv-lock"], self.root), 0)
        self.assertEqual(bump_version.read_current(self.root), "0.2.0")
        self.assertEqual(run_main(["--check"], self.root), 0)
        # The new version must be greater than the current one.
        self.assertEqual(run_main(["0.2.0", "--no-uv-lock"], self.root), 1)
        self.assertEqual(bump_version.read_current(self.root), "0.2.0")
        self.assertEqual(run_main(["--check"], self.root), 0)


if __name__ == "__main__":
    unittest.main()
