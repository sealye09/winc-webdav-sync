"""Three-way merge of the filtered Winc settings and the plugin set.

Config values are merged key by key, plugin folders are merged as a whole per plugin id.
A side that is identical to the base did not change and takes the other side; changes on both
sides become a conflict that is resolved by the conflict policy ("local"/"remote") or by an
explicit decision from the user (conflict policy "ask").
"""

import copy

from . import jsonc
from .exclude import MISSING


def same(a, b):
    if a is MISSING or b is MISSING:
        return a is b
    return jsonc.canonical(a) == jsonc.canonical(b)


def _change(kind, path, origin, base, local, remote, merged, key=None, decision=None):
    return {
        "kind": kind,
        "key": key or (kind + ":" + "/".join(path if isinstance(path, tuple) else (path,))),
        "path": list(path) if isinstance(path, tuple) else [path],
        "origin": origin,
        "decision": decision,
        "base": None if base is MISSING else copy.deepcopy(base),
        "basePresent": base is not MISSING,
        "local": None if local is MISSING else copy.deepcopy(local),
        "localPresent": local is not MISSING,
        "remote": None if remote is MISSING else copy.deepcopy(remote),
        "remotePresent": remote is not MISSING,
        "merged": None if merged is MISSING else copy.deepcopy(merged),
        "mergedPresent": merged is not MISSING,
    }


class _Context:
    def __init__(self, kind, policy, decisions):
        self.kind = kind
        self.policy = policy if policy in ("local", "remote") else None
        self.decisions = decisions or {}
        self.changes = []
        self.conflicts = []

    def decide(self, key):
        decision = self.decisions.get(key)
        if decision in ("local", "remote"):
            return decision
        return self.policy

    def record(self, path, origin, base, local, remote, merged, decision=None):
        change = _change(self.kind, path, origin, base, local, remote, merged, decision=decision)
        self.changes.append(change)
        if origin == "conflict" and decision is None:
            change["decision"] = None
            self.conflicts.append(change)
        return change


def _container(value):
    return value is MISSING or isinstance(value, dict)


def _merge_dicts(base, local, remote, path, ctx):
    base_dict = {} if base is MISSING else base
    local_dict = {} if local is MISSING else local
    remote_dict = {} if remote is MISSING else remote
    out = {}
    keys = list(local_dict.keys())
    for key in remote_dict:
        if key not in local_dict and key not in out:
            keys.append(key)
    for key in base_dict:
        if key not in local_dict and key not in remote_dict:
            keys.append(key)
    for key in keys:
        value = _merge_value(
            base_dict.get(key, MISSING),
            local_dict.get(key, MISSING),
            remote_dict.get(key, MISSING),
            (*path, key),
            ctx,
        )
        if value is not MISSING:
            out[key] = value
    return out


def _merge_value(base, local, remote, path, ctx):
    # Objects are merged key by key whenever no side replaced the object with a scalar.
    if (
        _container(base)
        and _container(local)
        and _container(remote)
        and (isinstance(local, dict) or isinstance(remote, dict))
    ):
        merged = _merge_dicts(base, local, remote, path, ctx)
        if merged:
            return merged
        # The merged object is empty: it stays only when a side really has (or is left with)
        # an explicit empty object, otherwise the key is removed.
        if local is MISSING and remote is MISSING:
            return MISSING
        if local is MISSING:
            return {} if remote == {} else MISSING
        if remote is MISSING:
            return {} if local == {} else MISSING
        return {}
    if same(local, remote):
        if not same(local, base):
            # Both sides changed the value to the same thing.
            ctx.record(path, "both", base, local, remote, local)
        return local
    if same(local, base):
        ctx.record(path, "remote", base, local, remote, remote)
        return remote
    if same(remote, base):
        ctx.record(path, "local", base, local, remote, local)
        return local
    key = "config:" + "/".join(path)
    decision = ctx.decide(key)
    if decision == "local":
        ctx.record(path, "conflict", base, local, remote, local, decision="local")
        return local
    if decision == "remote":
        ctx.record(path, "conflict", base, local, remote, remote, decision="remote")
        return remote
    ctx.record(path, "conflict", base, local, remote, local, decision=None)
    return local


def merge_configs(base, local, remote, policy="ask", decisions=None):
    """Merge filtered config dicts. Returns (merged, conflicts, changes)."""
    ctx = _Context("config", policy, decisions)
    result = _merge_value(
        base if isinstance(base, dict) else MISSING,
        local if isinstance(local, dict) else MISSING,
        remote if isinstance(remote, dict) else MISSING,
        (),
        ctx,
    )
    merged = result if isinstance(result, dict) else {}
    return merged, ctx.conflicts, ctx.changes


def merge_plugins(base, local, remote, policy="ask", decisions=None):
    """Merge plugin manifests ({id: {"version", "files"}}). Returns (merged, conflicts, changes)."""
    ctx = _Context("plugin", policy, decisions)
    base = base or {}
    local = local or {}
    remote = remote or {}
    merged = {}
    for plugin_id in sorted(set(base) | set(local) | set(remote)):
        b = base.get(plugin_id, MISSING)
        loc = local.get(plugin_id, MISSING)
        rem = remote.get(plugin_id, MISSING)
        if same(loc, rem):
            if not same(loc, b):
                # Both sides changed the plugin to the same state.
                ctx.record(plugin_id, "both", b, loc, rem, loc)
            if loc is not MISSING:
                merged[plugin_id] = copy.deepcopy(loc)
            continue
        if same(loc, b):
            ctx.record(plugin_id, "remote", b, loc, rem, rem)
            if rem is not MISSING:
                merged[plugin_id] = copy.deepcopy(rem)
            continue
        if same(rem, b):
            ctx.record(plugin_id, "local", b, loc, rem, loc)
            if loc is not MISSING:
                merged[plugin_id] = copy.deepcopy(loc)
            continue
        key = "plugin:" + plugin_id
        decision = ctx.decide(key)
        if decision == "local":
            ctx.record(plugin_id, "conflict", b, loc, rem, loc, decision="local")
            if loc is not MISSING:
                merged[plugin_id] = copy.deepcopy(loc)
            continue
        if decision == "remote":
            ctx.record(plugin_id, "conflict", b, loc, rem, rem, decision="remote")
            if rem is not MISSING:
                merged[plugin_id] = copy.deepcopy(rem)
            continue
        ctx.record(plugin_id, "conflict", b, loc, rem, loc, decision=None)
        if loc is not MISSING:
            merged[plugin_id] = copy.deepcopy(loc)
    return merged, ctx.conflicts, ctx.changes


def conflict_keys(conflicts):
    return {c["key"] for c in conflicts}


def plugin_actions(local_plugins, merged_plugins):
    """List (plugin_id, action, version) describing what applying merged_plugins will do locally."""
    actions = []
    for plugin_id in sorted(set(local_plugins or {}) | set(merged_plugins or {})):
        current = (local_plugins or {}).get(plugin_id)
        target = (merged_plugins or {}).get(plugin_id)
        if same(current if current is not None else MISSING, target if target is not None else MISSING):
            continue
        if target is None:
            actions.append((plugin_id, "remove", None))
        elif current is None:
            actions.append((plugin_id, "install", (target or {}).get("version")))
        else:
            actions.append((plugin_id, "update", (target or {}).get("version")))
    return actions
