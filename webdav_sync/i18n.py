"""Tiny localization helper: every user-visible string is written inline as (Chinese, English)."""

_current = "zh"


def set_locale(tag):
    global _current
    _current = "en" if (tag or "").lower().startswith("en") else "zh"


def locale():
    return _current


def msg(zh, en):
    return zh if _current == "zh" else en
