"""The Cloudflare Account ID and API token for Workers AI: their form, the check, the storage.

The check asks for the list of models on the account. That runs no model, so it uses none of the
daily allowance, and it is documented to need the permission that running a model needs. (One
permission more opens the list and not the models, "Workers AI Metadata Read"; the dashboard's
list of permissions does not have it.) Cloudflare's answer is read by these rules:

- It works: HTTP 200 and ``"success": true``.
- It is refused: HTTP 400, 401, 403 or 404 with Cloudflare's JSON envelope. Then the token is
  checked by itself, at the address for its kind, and if it is right the accounts it may list
  are asked for. An account that is on that list has the wrong permissions, one that is missing
  from it is the wrong account. A token for Workers AI alone may list none: then both are named.
- It is not checked: no connection, any other status, or an answer without the envelope.

No error message says which value is wrong in a documented way, so none is read. The numbers in
Cloudflare's answers are shown, its texts never: they can quote a request.
"""

from __future__ import annotations

import json
import logging
import re
import ssl
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from tryout.secrets import keychain

NAME = "cloudflare-workers-ai"
API = "https://api.cloudflare.com/client/v4"
_TIMEOUT_S = 15.0
_ACCOUNTS_PAGE = 50  # the most accounts one answer can list

_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
# https://developers.cloudflare.com/fundamentals/api/get-started/token-formats/: a prefix, 40
# characters and a checksum of a length it does not give; before 2026 just 40 characters. So 40
# characters with a prefix are a newer token that was not copied whole.
_TOKEN = re.compile(
    r"cf(?:ut|at)_(?!.*cf(?:ut|at)_)[A-Za-z0-9_-]{40,200}|(?!cf(?:ut|at|k|oat)_)[A-Za-z0-9_-]{40}"
)
_GLOBAL_KEY = re.compile(r"cfk_.*|[0-9a-f]{37,45}")
_USER_TOKEN, _ACCOUNT_TOKEN = "cfut_", "cfat_"


class FormError(ValueError):
    """A value is not in the right form. Says what is wrong with it and never quotes it."""


@dataclass(frozen=True)
class Credential:
    account_id: str = field(repr=False)
    api_token: str = field(repr=False)


def account_id(value: str) -> str:
    """The Account ID in ``value``, or FormError."""
    if _ACCOUNT_ID.fullmatch(value.lower()):
        return value.lower()
    if _TOKEN.fullmatch(value) or _GLOBAL_KEY.fullmatch(value):
        raise FormError("This looks like an API token. The Account ID comes first, then the token.")
    wrong = f"this has {len(value)}" if len(value) != 32 else "this has other characters in it"
    raise FormError(f"An Account ID is 32 characters, digits and the letters a to f; {wrong}.")


def api_token(value: str) -> str:
    """The API token in ``value``, or FormError."""
    if _ACCOUNT_ID.fullmatch(value.lower()):
        raise FormError("This is an Account ID. The API token goes here.")
    if _GLOBAL_KEY.fullmatch(value):
        raise FormError(
            "This is the Global API Key, which opens the whole account. "
            "Create an API token for Workers AI and enter that."
        )
    if not _TOKEN.fullmatch(value):
        raise FormError(
            "This is not in the form of an API token, which starts with cfut_ or cfat_ and is "
            f"longer than 45 characters, or has exactly 40 if it is an old one; this has "
            f"{len(value)}."
        )
    return value


Kind = Literal[
    "works",
    "wrong_token",
    "inactive_token",
    "wrong_account",
    "no_permission",
    "token_or_account",
    "account_or_permission",
    "refused",
    "no_connection",
    "no_answer",
]
_PERMISSIONS = "Workers AI - Read and Workers AI - Edit"
_MESSAGES: dict[Kind, str] = {
    "works": "Cloudflare accepts the token for Workers AI on this account.",
    "wrong_token": "The token is wrong: Cloudflare does not know it. Copy it again, or create a "
    "new one if the page no longer shows it.",
    "inactive_token": "The token no longer works: it has expired or was switched off. Create a "
    "new one.",
    "wrong_account": "The Account ID is wrong: the token is right, but not for this account. Copy "
    "the Account ID from the page where the token was made.",
    "no_permission": "A permission is missing: the token and the Account ID are right, but the "
    f"token may not use Workers AI. Create one with the permissions {_PERMISSIONS}.",
    "token_or_account": "The token or the Account ID is wrong: Cloudflare does not know this token "
    "on this account. Copy both again.",
    "account_or_permission": "The token is right, but not for Workers AI on this account, and "
    "Cloudflare does not say why. Either the Account ID is another one (a Zone ID looks the "
    f"same): copy it again. Or the token lacks the permissions {_PERMISSIONS}: create a new one.",
    "refused": "Cloudflare refuses these values, and the reason could not be found out. Copy both "
    "again.",
    "no_connection": "No connection to Cloudflare, so the values are not checked.",
    "no_answer": "Cloudflare gave no clear answer, so the values are not checked.",
}


@dataclass(frozen=True)
class Outcome:
    """What the check found. ``may_store``: refused values are never kept, and unchecked ones
    only if the owner says so. ``detail`` holds the numbers in Cloudflare's answers."""

    kind: Kind
    detail: str

    @property
    def message(self) -> str:
        return _MESSAGES[self.kind]

    @property
    def may_store(self) -> Literal["yes", "no", "ask"]:
        if self.kind == "works":
            return "yes"
        return "ask" if self.kind in ("no_connection", "no_answer") else "no"


@dataclass(frozen=True)
class _Reply:
    status: int  # 0: no answer came
    body: dict[str, Any] | None  # Cloudflare's envelope, None for anything else

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.body is not None and self.body["success"] is True

    @property
    def refused(self) -> bool:
        return self.status in (400, 401, 403, 404) and self.body is not None

    @property
    def result(self) -> Any:
        return self.body.get("result") if self.ok and self.body else None


def _client(token: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """TLS 1.3 with normal certificate checks, no redirect followed, and nothing taken from
    outside: no proxy, certificate file or stored login that the environment names."""
    context = httpx.create_ssl_context(trust_env=False)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    # SSLKEYLOGFILE, which trust_env does not cover. The stubs do not allow the None.
    context.keylog_filename = None  # type: ignore[assignment]
    return httpx.Client(
        base_url=API,
        headers={"Authorization": f"Bearer {token}"},
        timeout=_TIMEOUT_S,
        verify=context,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


class _Questions:
    """Asks Cloudflare, and keeps the numbers of every answer."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        self.numbers: list[str] = []

    def get(self, what: str, path: str, **params: int) -> _Reply:
        try:
            response = self._client.get(path, params=params)
        except httpx.HTTPError as exc:  # its text can hold the address
            self.numbers.append(f"{what}: {type(exc).__name__}")
            return _Reply(0, None)
        try:
            body = response.json()
        except (ValueError, RecursionError):
            body = None
        known = isinstance(body, dict) and isinstance(body.get("success"), bool)
        envelope: dict[str, Any] | None = body if known else None
        errors = envelope.get("errors") if envelope else None
        codes = [
            str(error["code"])
            for error in (errors if isinstance(errors, list) else [])[:3]
            if isinstance(error, dict) and type(error.get("code")) is int
        ]
        code = f" code {', '.join(codes)}" if codes else ""
        self.numbers.append(f"{what}: HTTP {response.status_code}{code}")
        return _Reply(response.status_code, envelope)


def _why(credential: Credential, ask: _Questions) -> Kind:
    """Why Cloudflare refused the list of models: see the top of this file."""
    account, token = credential.account_id, credential.api_token
    if not token.startswith(_ACCOUNT_TOKEN):
        reply = ask.get("token", "/user/tokens/verify")
        if reply.ok:
            if (kind := _activity(reply)) != "works":
                return kind
            found = ask.get("accounts", "/accounts", per_page=_ACCOUNTS_PAGE).result
            listed = found if isinstance(found, list) else []
            ids = [a["id"] for a in listed if isinstance(a, dict) and isinstance(a.get("id"), str)]
            if account in ids:
                return "no_permission"
            return "wrong_account" if 0 < len(ids) < _ACCOUNTS_PAGE else "account_or_permission"
        if not reply.refused:
            return "refused"
        if token.startswith(_USER_TOKEN):
            return "wrong_token"
    reply = ask.get("account's token", f"/accounts/{account}/tokens/verify")
    if reply.ok:
        kind = _activity(reply)
        return "no_permission" if kind == "works" else kind
    return "token_or_account" if reply.refused else "refused"


def _activity(reply: _Reply) -> Kind:
    status = reply.result.get("status") if isinstance(reply.result, dict) else None
    if status == "active":
        return "works"
    return "inactive_token" if status in ("disabled", "expired") else "refused"


def check(credential: Credential) -> Outcome:
    """Whether the token works for Workers AI on the account, and if not, why."""
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # the HTTP library logs addresses: one holds the Account ID
    try:
        with _client(credential.api_token) as client:
            ask = _Questions(client)
            path = f"/accounts/{credential.account_id}/ai/models/search"
            models = ask.get("models", path, per_page=1)
            kind: Kind
            if models.ok:
                kind = "works"
            elif models.refused:
                kind = _why(credential, ask)
            else:
                kind = "no_answer" if models.status else "no_connection"
            return Outcome(kind, "; ".join(ask.numbers))
    finally:
        logging.disable(before)


def store(credential: Credential) -> None:
    """Keep both values as one credential, in place of an older one."""
    values = {"account_id": credential.account_id, "api_token": credential.api_token}
    keychain.put(NAME, json.dumps(values).encode())


def load() -> Credential:
    """The stored values. KeyError if there are none, KeychainError if one is not there."""
    blob = keychain.get(NAME)
    try:
        values = json.loads(blob)
        return Credential(account_id(values["account_id"]), api_token(values["api_token"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise keychain.KeychainError(f"{NAME} does not hold both values") from None
