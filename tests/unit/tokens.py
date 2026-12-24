"""Token-shaped test values, built at runtime so nothing token-shaped is ever committed."""

from __future__ import annotations

import json

FAKE_OAUTH = "sk-ant-" + "oat01-" + "Q" * 48

# Synthetic account identifiers, never a real account's: an address on the reserved .test
# domain and made-up UUIDs.
FAKE_EMAIL = "owner@example.test"
FAKE_ACCOUNT_UUID = "5f0c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b"
FAKE_ORG_UUID = "9e8d7c6b-5a49-4382-a716-f5e4d3c2b1a0"


def fake_jwt() -> str:
    return "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0In0" + "." + "s" * 24


def fake_bearer_value() -> str:
    return "abc." + "Z" * 30


# A Cloudflare account ID is 32 hexadecimal characters; an API token is a prefix, 40 characters
# and a checksum, or just 40 characters if it is an older one.
FAKE_CF_ACCOUNT = "c1" + "9f3a" * 7 + "7e"
FAKE_CF_OLD_TOKEN = "Ab3dE" * 8


def fake_cf_token(prefix: str = "cfut_") -> str:
    return prefix + "Xy7_Q" * 8 + "0f1e2d3c"


def fake_account_blob() -> bytes:
    """A credential file shaped like a CLI's OAuth store, holding synthetic values only."""
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": FAKE_OAUTH,
                "scopes": ["user:inference"],
                "subscriptionType": "max",
            },
            "oauthAccount": {
                "emailAddress": FAKE_EMAIL,
                "accountUuid": FAKE_ACCOUNT_UUID,
                "organizationUuid": FAKE_ORG_UUID,
                "organizationRole": "admin",
            },
        }
    ).encode()
