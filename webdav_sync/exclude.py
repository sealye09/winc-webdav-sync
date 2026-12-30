"""Config key exclusion patterns and filtering of user settings.

Patterns are key paths. Segments are separated by "/" (recommended, unambiguous for plugin ids
that contain dots) or "." when no "/" is present. "*" matches any single segment (fnmatch),
and a trailing "**" matches the rest of the path. A pattern matches the node it names and
everything below it.
"""

import copy
import fnmatch

from . import PLUGIN_ID

# Patterns excluded by default: secrets and machine-specific values.
DEFAULT_EXCLUDE_KEYS = [
    "ai/apiKey",
    "network/proxy",
    "remote/hosts",
    "remote/env",
    "remote/gitIdentity",
    "terminal/shell",
    "terminal/shells",
    "lsp/commands",
    "format/commands",
    "format/fixCommands",
    "plugins/dev",
    "plugins/settings/" + PLUGIN_ID,
]

MISSING = object()


def parse_patterns(text):
    """Split a multiline setting into pattern strings, ignoring empty lines and comments."""
    patterns = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _components(pattern):
    if "/" in pattern:
        return [part for part in pattern.split("/") if part != ""]
    return pattern.split(".")


def _match(comps, path):
    if not comps:
        # The pattern ends here: it matches this node and its whole subtree.
        return True
    if not path:
        return False
    head, rest = comps[0], comps[1:]
    if head == "**":
        return True
    if not rest:
        # Last component: match the remaining path up to any depth joined by dots, so keys
        # containing dots work and the pattern covers the subtree below the named key.
        return any(fnmatch.fnmatchcase(".".join(path[:end]), head) for end in range(1, len(path) + 1))
    if (head == "*" or head == path[0]) and _match(rest, path[1:]):
        return True
    # A component may span several segments when it names a key that itself contains dots.
    for end in range(2, len(path) + 1):
        if fnmatch.fnmatchcase(".".join(path[:end]), head) and _match(rest, path[end:]):
            return True
    return False


def pattern_matches(pattern, path):
    return _match(_components(pattern), tuple(path))


def matches_any(patterns, path):
    return any(pattern_matches(pattern, path) for pattern in patterns)


def filter_config(config, patterns):
    """Return a copy of config with excluded subtrees removed.

    A section whose entries were all excluded is dropped as a whole instead of leaving an
    empty object behind.
    """

    def walk(node, path):
        result = {}
        for key, value in node.items():
            child = (*path, key)
            if matches_any(patterns, child):
                continue
            if isinstance(value, dict):
                sub = walk(value, child)
                if sub is not None:
                    result[key] = sub
            else:
                result[key] = copy.deepcopy(value)
        if node and not result:
            return None
        return result

    return walk(config if isinstance(config, dict) else {}, ()) or {}


def apply_filtered(local_full, merged_filtered, patterns):
    """Put the merged (filtered) config back into the full local config.

    Excluded subtrees keep their local values. Everything else is taken from merged_filtered;
    keys absent there are removed. Key order of the local file is kept where possible.
    """

    def apply(local, merged, path):
        out = {}
        keys = list(local.keys()) + [key for key in merged if key not in local]
        for key in keys:
            child = (*path, key)
            if matches_any(patterns, child):
                if key in local:
                    out[key] = copy.deepcopy(local[key])
                continue
            local_value = local.get(key, MISSING)
            merged_value = merged.get(key, MISSING)
            if isinstance(local_value, dict) and isinstance(merged_value, dict):
                sub = apply(local_value, merged_value, child)
                if sub or not merged_value:
                    out[key] = sub
            elif isinstance(local_value, dict) and merged_value is MISSING:
                sub = apply(local_value, {}, child)
                if sub:
                    out[key] = sub
            elif isinstance(merged_value, dict) and local_value is MISSING:
                sub = apply({}, merged_value, child)
                if sub or not merged_value:
                    out[key] = sub
            elif merged_value is not MISSING:
                out[key] = copy.deepcopy(merged_value)
        return out

    merged = merged_filtered if isinstance(merged_filtered, dict) else {}
    return apply(local_full if isinstance(local_full, dict) else {}, merged, ())


def plugin_excluded(plugin_id, exclude_patterns):
    """Whether a plugin id matches one of the excludePlugins patterns."""
    return any(fnmatch.fnmatchcase(plugin_id, pattern) for pattern in exclude_patterns or [])
