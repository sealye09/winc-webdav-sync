"""JSON with comments (JSONC) reading and plain JSON writing for Winc config files."""

import json

from .util import sha256_bytes


def strip_jsonc(text):
    """Remove // and /* */ comments and trailing commas, leaving string contents alone."""
    out = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == '"':
            out.append(ch)
            i += 1
            while i < length:
                c = text[i]
                out.append(c)
                i += 1
                if c == "\\" and i < length:
                    out.append(text[i])
                    i += 1
                elif c == '"':
                    break
            continue
        if ch == "/" and i + 1 < length and text[i + 1] == "/":
            i += 2
            while i < length and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(length, i + 2)
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)

    result = []
    i = 0
    length = len(cleaned)
    while i < length:
        ch = cleaned[i]
        if ch == '"':
            result.append(ch)
            i += 1
            while i < length:
                c = cleaned[i]
                result.append(c)
                i += 1
                if c == "\\" and i < length:
                    result.append(cleaned[i])
                    i += 1
                elif c == '"':
                    break
            continue
        if ch == ",":
            j = i + 1
            while j < length and cleaned[j] in " \t\r\n":
                j += 1
            if j < length and cleaned[j] in "}]":
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def loads(text):
    """Parse JSONC text (str or UTF-8 bytes) into a dict."""
    if isinstance(text, bytes):
        text = text.decode("utf-8-sig")
    text = text.lstrip("\ufeff")
    if not text.strip():
        return {}
    value = json.loads(strip_jsonc(text), strict=False)
    if not isinstance(value, dict):
        raise ValueError("top-level JSON value is not an object")
    return value


def dumps(value):
    """Serialize a value as readable UTF-8 JSON text with a trailing newline."""
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def canonical(value):
    """Deterministic compact JSON used for hashing and snapshot contents."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_hash(value):
    return sha256_bytes(canonical(value).encode("utf-8"))
