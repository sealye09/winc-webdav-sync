#!/usr/bin/env python3
"""Bump the project version everywhere it is recorded.

Usage:
    uv run python scripts/bump_version.py patch|minor|major|X.Y.Z [--note TEXT ...]
    uv run python scripts/bump_version.py --check

Recorded in:
    webdav_sync/__init__.py   VERSION = "X.Y.Z"   (source of truth for the current version)
    plugin.json               top-level "version"
    pyproject.toml            [project] version
    uv.lock                   version of the winc-webdav-sync package (refreshed with `uv lock`)
    CHANGELOG.md              "## X.Y.Z" section (inserted only when missing)
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

INIT_FILE = "webdav_sync/__init__.py"
MANIFEST_FILE = "plugin.json"
PYPROJECT_FILE = "pyproject.toml"
LOCK_FILE = "uv.lock"
CHANGELOG_FILE = "CHANGELOG.md"

INIT_VERSION_RE = re.compile(r'(?m)^(VERSION = ")([^"]+)(")')
MANIFEST_VERSION_RE = re.compile(r'(?m)^(  "version": ")([^"]+)(")')
PYPROJECT_VERSION_RE = re.compile(r'(?m)^(version = ")([^"]+)(")')
LOCK_VERSION_RE = re.compile(r'(?m)^(name = "winc-webdav-sync"\nversion = ")([^"]+)(")')
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

VERSION_TARGETS = (
    (INIT_FILE, INIT_VERSION_RE),
    (MANIFEST_FILE, MANIFEST_VERSION_RE),
    (PYPROJECT_FILE, PYPROJECT_VERSION_RE),
)


def parse_version(text: str) -> tuple[int, int, int]:
    match = SEMVER_RE.match(text.strip())
    if not match:
        raise ValueError("invalid version %r: expected X.Y.Z" % (text,))
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def format_version(parts: tuple[int, int, int]) -> str:
    return "%d.%d.%d" % parts


def next_version(current: str, spec: str) -> str:
    """Resolve patch/minor/major or an explicit X.Y.Z against the current version."""
    major, minor, patch = parse_version(current)
    if spec == "patch":
        candidate = (major, minor, patch + 1)
    elif spec == "minor":
        candidate = (major, minor + 1, 0)
    elif spec == "major":
        candidate = (major + 1, 0, 0)
    else:
        candidate = parse_version(spec)
    if candidate <= (major, minor, patch):
        raise ValueError("new version %s must be greater than current %s" % (format_version(candidate), current))
    return format_version(candidate)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, text: str) -> None:
    # newline="" keeps the existing LF line endings on every platform.
    path.write_text(text, encoding="utf-8", newline="")


def _read_match(path: Path, pattern: re.Pattern[str]) -> str | None:
    if not path.is_file():
        return None
    match = pattern.search(_read(path))
    return match.group(2) if match else None


def _replace(path: Path, pattern: re.Pattern[str], new_version: str) -> bool:
    text = _read(path)
    replaced, count = pattern.subn(lambda match: match.group(1) + new_version + match.group(3), text, count=1)
    if count == 0:
        raise ValueError("cannot find the version in %s" % path.name)
    if replaced == text:
        return False
    _write(path, replaced)
    return True


def read_current(root: Path = ROOT) -> str:
    value = _read_match(root / INIT_FILE, INIT_VERSION_RE)
    if value is None:
        raise ValueError("cannot find VERSION in %s" % INIT_FILE)
    return value


def _changelog_has(root: Path, version: str) -> bool:
    path = root / CHANGELOG_FILE
    if not path.is_file():
        return False
    return re.search(r"(?m)^## %s[ \t]*$" % re.escape(version), _read(path)) is not None


def update_changelog(root: Path, new_version: str, notes: Sequence[str] = ()) -> bool:
    """Insert a "## new_version" section after the title unless it already exists."""
    path = root / CHANGELOG_FILE
    if _changelog_has(root, new_version):
        return False
    text = _read(path) if path.is_file() else "# Changelog\n"
    bullets = ["- %s" % note for note in notes] or ["- TODO: describe this release."]
    block = "## %s\n\n%s\n" % (new_version, "\n".join(bullets))
    header = re.search(r"(?m)^# Changelog[ \t]*\n", text)
    if header:
        after = text[header.end() :].lstrip("\n")
        updated = text[: header.end()] + "\n" + block + ("\n" + after if after else "")
    else:
        updated = block + "\n" + text
    _write(path, updated)
    return True


def update_lock(root: Path, new_version: str, use_uv: bool = True) -> bool:
    """Refresh the project's own version in uv.lock, using `uv lock` when available."""
    path = root / LOCK_FILE
    if not path.is_file():
        return False
    before = _read(path)
    uv = shutil.which("uv") if use_uv else None
    if uv:
        subprocess.run([uv, "lock"], cwd=root, capture_output=True, text=True, check=False)
        if _read_match(path, LOCK_VERSION_RE) == new_version:
            return _read(path) != before
    return _replace(path, LOCK_VERSION_RE, new_version)


def apply_version(root: Path, new_version: str, notes: Sequence[str] = (), use_uv: bool = True) -> list[str]:
    """Write new_version to every file that records it. Returns the changed paths relative to root."""
    parse_version(new_version)
    for rel, pattern in VERSION_TARGETS:
        if _read_match(root / rel, pattern) is None:
            raise ValueError("cannot find the version in %s" % rel)

    changed: list[str] = []
    for rel, pattern in VERSION_TARGETS:
        if _replace(root / rel, pattern, new_version):
            changed.append(rel)

    try:
        manifest = json.loads(_read(root / MANIFEST_FILE))
    except (OSError, ValueError) as exc:
        raise ValueError("%s is not valid JSON after updating: %s" % (MANIFEST_FILE, exc)) from exc
    if manifest.get("version") != new_version:
        raise ValueError("%s was not updated correctly" % MANIFEST_FILE)

    if update_lock(root, new_version, use_uv=use_uv):
        changed.append(LOCK_FILE)
    if update_changelog(root, new_version, notes):
        changed.append(CHANGELOG_FILE)
    return changed


def check_versions(root: Path = ROOT, expected: str | None = None) -> list[str]:
    """Return a list of problems; an empty list means every file records the same version."""
    problems: list[str] = []
    versions: dict[str, str] = {}
    for rel, pattern in VERSION_TARGETS:
        value = _read_match(root / rel, pattern)
        if value is None:
            problems.append("%s: version not found" % rel)
        else:
            versions[rel] = value
    if (root / LOCK_FILE).is_file():
        value = _read_match(root / LOCK_FILE, LOCK_VERSION_RE)
        if value is None:
            problems.append("%s: project version not found" % LOCK_FILE)
        else:
            versions[LOCK_FILE] = value

    try:
        manifest = json.loads(_read(root / MANIFEST_FILE))
        if MANIFEST_FILE in versions and manifest.get("version") != versions[MANIFEST_FILE]:
            problems.append(
                "%s: JSON version %r differs from the text value %s"
                % (MANIFEST_FILE, manifest.get("version"), versions[MANIFEST_FILE])
            )
    except (OSError, ValueError) as exc:
        problems.append("%s: invalid JSON (%s)" % (MANIFEST_FILE, exc))

    target: str | None = None
    if expected is not None:
        try:
            parse_version(expected)
        except ValueError as exc:
            problems.append(str(exc))
        else:
            for rel, value in versions.items():
                if value != expected:
                    problems.append("%s: %s (expected %s)" % (rel, value, expected))
            target = expected
    else:
        distinct = sorted(set(versions.values()))
        reference = versions.get(INIT_FILE, distinct[0]) if distinct else None
        if len(distinct) > 1 and reference is not None:
            for rel, value in versions.items():
                if value != reference:
                    problems.append("%s: %s (expected %s)" % (rel, value, reference))
        target = reference

    if target is not None and not _changelog_has(root, target):
        problems.append("%s: no '## %s' section" % (CHANGELOG_FILE, target))
    return problems


def main(argv: Sequence[str] | None = None, root: Path | None = None) -> int:
    project = root or ROOT
    parser = argparse.ArgumentParser(description="Bump the project version in every file that records it.")
    parser.add_argument("version", nargs="?", help="new version: X.Y.Z, patch, minor or major")
    parser.add_argument(
        "--note",
        action="append",
        default=[],
        metavar="TEXT",
        help="CHANGELOG bullet for the new version (repeatable)",
    )
    parser.add_argument(
        "--no-uv-lock",
        action="store_true",
        help="update uv.lock as text instead of running `uv lock`",
    )
    parser.add_argument("--check", action="store_true", help="only verify that all files record the same version")
    args = parser.parse_args(argv)

    if args.check:
        problems = check_versions(project, expected=args.version)
        if problems:
            for problem in problems:
                print("version check: %s" % problem, file=sys.stderr)
            return 1
        print("version %s is consistent in every file" % (args.version or read_current(project)))
        return 0

    if not args.version:
        parser.error("a version (X.Y.Z or patch|minor|major) is required unless --check is given")
    try:
        current = read_current(project)
        new_version = next_version(current, args.version)
        changed = apply_version(project, new_version, notes=args.note, use_uv=not args.no_uv_lock)
    except (OSError, ValueError) as exc:
        print("bump_version: %s" % exc, file=sys.stderr)
        return 1
    print("version %s -> %s" % (current, new_version))
    for rel in changed:
        print("  updated %s" % rel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
