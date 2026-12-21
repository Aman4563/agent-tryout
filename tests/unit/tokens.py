"""Token-shaped test values, built at runtime so nothing token-shaped is ever committed."""

from __future__ import annotations

FAKE_OAUTH = "sk-ant-" + "oat01-" + "Q" * 48


def fake_jwt() -> str:
    return "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0In0" + "." + "s" * 24


def fake_bearer_value() -> str:
    return "abc." + "Z" * 30
