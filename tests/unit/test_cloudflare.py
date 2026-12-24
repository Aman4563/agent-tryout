"""`tryout secrets cloudflare`, with a stand-in Keychain and a stand-in Cloudflare.

The fixture ``apart`` is always on: no test here can reach the real Keychain or the network.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import ssl
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, TextIO

import httpx
import pytest
from typer.testing import CliRunner, Result

from tests.unit.ptys import terminal as pty_terminal
from tests.unit.test_keychain import FakeSecurity
from tests.unit.tokens import FAKE_CF_ACCOUNT, FAKE_CF_OLD_TOKEN, fake_cf_token
from tryout import cli
from tryout.secrets import cloudflare, keychain, terminal
from tryout.secrets.cloudflare import Credential
from tryout.secrets.redact import Redactor, harvest_account_ids, scan_tree, secret_values

ACCOUNT = FAKE_CF_ACCOUNT
OTHER_ACCOUNT = FAKE_CF_ACCOUNT[::-1]
TOKEN = fake_cf_token()
ACCOUNT_TOKEN = fake_cf_token("cfat_")
NAME = "cloudflare-workers-ai"
MODELS, USER, OWN, ACCOUNTS = (
    "/client/v4/accounts/<id>/ai/models/search",
    "/client/v4/user/tokens/verify",
    "/client/v4/accounts/<id>/tokens/verify",
    "/client/v4/accounts",
)


class FakeCloudflare:
    """The four addresses the check may ask, answering in Cloudflare's documented envelope for
    one token. The error codes are invented, so nothing may depend on them, and the error texts
    quote both values, so none may be shown."""

    def __init__(self) -> None:
        self.token = TOKEN
        self.owner = "user"  # or "account": an account can have tokens of its own
        self.status = "active"
        self.account = ACCOUNT
        self.workers_ai = True
        self.lists_accounts = False
        self.asked: list[str] = []
        self.meanwhile: Callable[[], None] = lambda: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.meanwhile()
        assert (request.method, request.url.scheme) == ("GET", "https")
        assert request.url.host == "api.cloudflare.com"
        found = re.match("/client/v4/accounts/([^/]+)", request.url.path)
        account = found[1] if found else "no account"
        path = request.url.path.replace(account, "<id>")
        self.asked.append(path)
        bearer = request.headers["authorization"].removeprefix("Bearer ")
        known = bearer == self.token
        active = known and self.status == "active"
        if path == MODELS and active and account == self.account and self.workers_ai:
            return self.yes([{"name": "a-model"}])
        if path == USER and known and self.owner == "user":
            return self.yes({"id": "1", "status": self.status})
        if path == OWN and known and self.owner == "account" and account == self.account:
            return self.yes({"id": "1", "status": self.status})
        if path == ACCOUNTS and active:
            return self.yes([{"id": self.account}] if self.lists_accounts else [])
        return self.no(403, f"no {bearer} on {account}")

    @staticmethod
    def yes(result: object) -> httpx.Response:
        body = {"result": result, "success": True, "errors": [], "messages": []}
        return httpx.Response(200, json=body)

    @staticmethod
    def no(status: int, text: str) -> httpx.Response:
        errors = [{"code": 12345, "message": text}]
        body = {"result": None, "success": False, "errors": errors, "messages": []}
        return httpx.Response(status, json=body)


@pytest.fixture(autouse=True)
def apart(monkeypatch: pytest.MonkeyPatch) -> FakeSecurity:
    """A stand-in Keychain on a stand-in Mac, and no way out to the network."""
    security = FakeSecurity()
    monkeypatch.setattr(keychain, "SECURITY", "/nonexistent/security")
    monkeypatch.setattr(keychain.subprocess, "run", security)
    monkeypatch.setattr(sys, "platform", "darwin")

    def no_network(token: str) -> httpx.Client:
        raise AssertionError("a test reached for the network")

    monkeypatch.setattr(cloudflare, "_client", no_network)
    return security


REAL_CLIENT = cloudflare._client
Handler = Callable[[httpx.Request], httpx.Response]


def serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    """The command's own client, with its own settings, whose requests go to ``handler``."""
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(cloudflare, "_client", lambda token: REAL_CLIENT(token, transport))


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeCloudflare:
    fake = FakeCloudflare()
    serve(monkeypatch, fake)
    return fake


def shows_nothing(text: str, *values: str) -> None:
    """Neither value, nor any other one given, is in ``text`` in any form the redactor knows."""
    tokens = [v.encode() for v in (TOKEN, ACCOUNT_TOKEN, *values)]
    ids = [ACCOUNT.encode(), OTHER_ACCOUNT.encode()]
    found = {kind for kind, _, _ in Redactor(tokens, ids=ids).matches(text)}
    assert not found, text


def stored(security: FakeSecurity) -> dict[str, str] | None:
    if NAME not in security.items:
        return None
    assert list(security.items) == [NAME], "one credential, not one per value"
    value: dict[str, str] = json.loads(base64.b64decode(security.items[NAME]))
    return value


# --- The form of the two values ---


def test_values_in_the_right_form_are_taken() -> None:
    assert cloudflare.account_id(ACCOUNT) == ACCOUNT
    assert cloudflare.account_id(ACCOUNT.upper()) == ACCOUNT
    longer = fake_cf_token() + "Z_-" * 20  # the length of the checksum is not documented
    for token in (TOKEN, ACCOUNT_TOKEN, FAKE_CF_OLD_TOKEN, longer, "A-_9" * 10):
        assert cloudflare.api_token(token) == token


@pytest.mark.parametrize(
    ("value", "says"),
    [
        (TOKEN, "looks like an API token"),
        (ACCOUNT_TOKEN, "looks like an API token"),
        (FAKE_CF_OLD_TOKEN, "looks like an API token"),
        (ACCOUNT[:-1], "this has 31"),
        (ACCOUNT + "0", "this has 33"),
        (ACCOUNT[:-1] + "g", "other characters"),
        (ACCOUNT[:15] + " " + ACCOUNT[16:], "other characters"),
    ],
)
def test_a_wrong_account_id_is_explained(value: str, says: str) -> None:
    with pytest.raises(cloudflare.FormError, match=says) as caught:
        cloudflare.account_id(value)
    shows_nothing(str(caught.value), value)


@pytest.mark.parametrize(
    ("value", "says"),
    [
        (ACCOUNT, "is an Account ID"),
        (ACCOUNT.upper(), "is an Account ID"),
        ("cfk_" + TOKEN[5:], "Global API Key"),
        (ACCOUNT + "abcde", "Global API Key"),
        (TOKEN[:40], "this has 40"),
        ("cfoat_" + TOKEN[5:], "not in the form"),
        ("Bearer " + TOKEN, "not in the form"),
        (TOKEN + "!", "not in the form"),
        (TOKEN + "x" * 500, "not in the form"),
        (TOKEN + TOKEN, "not in the form"),
        (TOKEN + ACCOUNT_TOKEN, "not in the form"),
        (ACCOUNT_TOKEN + ACCOUNT_TOKEN, "not in the form"),
    ],
)
def test_a_wrong_token_is_explained(value: str, says: str) -> None:
    with pytest.raises(cloudflare.FormError, match=says) as caught:
        cloudflare.api_token(value)
    shows_nothing(str(caught.value), value)


def test_a_credential_never_prints_its_values() -> None:
    credential = Credential(ACCOUNT, TOKEN)
    shows_nothing(f"{credential} {credential!r}")


# --- The check with Cloudflare ---


def test_the_check_is_one_free_question(server: FakeCloudflare) -> None:
    outcome = cloudflare.check(Credential(ACCOUNT, TOKEN))
    assert (outcome.kind, outcome.may_store) == ("works", "yes")
    assert server.asked == [MODELS], "a list of models, which uses none of the daily allowance"


Setup = dict[str, object]
REFUSALS: dict[str, tuple[Setup, str, str, str, list[str], tuple[str, ...]]] = {
    # name: (server, account given, token given, kind, addresses asked, words shown)
    "wrong token": ({}, ACCOUNT, TOKEN[::-1][:-5].join(["cfut_", ""]),
                    "wrong_token", [MODELS, USER], ("token is wrong",)),
    "expired token": ({"status": "expired"}, ACCOUNT, TOKEN,
                      "inactive_token", [MODELS, USER], ("expired",)),
    "wrong account": ({}, OTHER_ACCOUNT, TOKEN, "account_or_permission",
                      [MODELS, USER, ACCOUNTS], ("Account ID", "Workers AI - Read")),
    "wrong account, and the token may list accounts": (
        {"lists_accounts": True}, OTHER_ACCOUNT, TOKEN,
        "wrong_account", [MODELS, USER, ACCOUNTS], ("Account ID is wrong",)),
    "no permission": ({"workers_ai": False}, ACCOUNT, TOKEN, "account_or_permission",
                      [MODELS, USER, ACCOUNTS], ("Account ID", "Workers AI - Read")),
    "no permission, and the token may list accounts": (
        {"workers_ai": False, "lists_accounts": True}, ACCOUNT, TOKEN,
        "no_permission", [MODELS, USER, ACCOUNTS], ("permission is missing",)),
    "wrong account token": ({}, ACCOUNT, ACCOUNT_TOKEN, "token_or_account",
                            [MODELS, OWN], ("token or the Account ID is wrong",)),
    "account token on another account": (
        {"owner": "account", "token": ACCOUNT_TOKEN}, OTHER_ACCOUNT, ACCOUNT_TOKEN,
        "token_or_account", [MODELS, OWN], ("token or the Account ID is wrong",)),
    "account token without the permission": (
        {"owner": "account", "token": ACCOUNT_TOKEN, "workers_ai": False}, ACCOUNT, ACCOUNT_TOKEN,
        "no_permission", [MODELS, OWN], ("permission is missing",)),
    "expired account token": (
        {"owner": "account", "token": ACCOUNT_TOKEN, "status": "disabled"}, ACCOUNT, ACCOUNT_TOKEN,
        "inactive_token", [MODELS, OWN], ("expired",)),
    "older token, not known": ({}, ACCOUNT, FAKE_CF_OLD_TOKEN, "token_or_account",
                               [MODELS, USER, OWN], ("token or the Account ID is wrong",)),
    "older account token without the permission": (
        {"owner": "account", "token": FAKE_CF_OLD_TOKEN, "workers_ai": False},
        ACCOUNT, FAKE_CF_OLD_TOKEN, "no_permission",
        [MODELS, USER, OWN], ("permission is missing",)),
}  # fmt: skip


@pytest.mark.parametrize("name", REFUSALS)
def test_a_refusal_says_what_is_wrong(server: FakeCloudflare, name: str) -> None:
    setup, account, token, kind, asked, words = REFUSALS[name]
    for key, value in setup.items():
        setattr(server, key, value)
    outcome = cloudflare.check(Credential(account, token))
    assert (outcome.kind, outcome.may_store) == (kind, "no")
    assert server.asked == asked
    for word in words:
        assert word in outcome.message
    assert "HTTP 403 code 12345" in outcome.detail, "numbers only, to look up what happened"
    shows_nothing(outcome.message + outcome.detail, account, token)


@pytest.mark.parametrize(
    "accounts",
    [
        [{"id": f"{n:032x}"} for n in range(50)],  # a full page: there may be more
        [],
        ["text"],
        {"id": OTHER_ACCOUNT},
        7,
        None,
        [{"name": "an account"}],
        [{"id": None}],
        [{"id": 7}],
    ],
)
def test_an_account_list_that_proves_nothing_is_not_read_as_proof(
    server: FakeCloudflare, monkeypatch: pytest.MonkeyPatch, accounts: object
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == ACCOUNTS:
            return server.yes(accounts)
        return server(request)

    serve(monkeypatch, answer)
    outcome = cloudflare.check(Credential(OTHER_ACCOUNT, TOKEN))
    assert outcome.kind == "account_or_permission"


def _raises(error: type[httpx.HTTPError]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        text = f"{request.url} {request.headers['authorization']}"
        raise error(text) from ssl.SSLCertVerificationError(text)

    return handler


def _answers(status: int, **body: Any) -> Handler:
    return lambda request: httpx.Response(status, **body)


PAGE = f"<html>blocked: {ACCOUNT} {TOKEN}</html>"
NO_CONNECTION: dict[str, Handler] = {
    "no connection or a wrong certificate": _raises(httpx.ConnectError),
    "no answer in time": _raises(httpx.ConnectTimeout),
    "an answer that stops": _raises(httpx.ReadTimeout),
    "nonsense instead of HTTP": _raises(httpx.RemoteProtocolError),
}
NO_ANSWER: dict[str, Handler] = {
    "busy": _answers(429, json={"success": False, "errors": [{"code": 971}]}),
    "out of order": _answers(503, text=PAGE),
    "out of order, in the envelope": _answers(500, json={"success": False, "errors": []}),
    "a page that blocks": _answers(403, text=PAGE),
    "another JSON": _answers(403, json={"message": PAGE}),
    "a list": _answers(403, json=[PAGE]),
    "somewhere else": _answers(302, headers={"location": f"http://elsewhere.test/{TOKEN}"}),
    "a sign-in page": _answers(200, text=PAGE),
    "not a success": _answers(200, json={"success": False, "errors": []}),
    "nearly a success": _answers(200, json={"success": "true", "errors": []}),
}


@pytest.mark.parametrize("name", [*NO_CONNECTION, *NO_ANSWER])
def test_no_clear_answer_is_not_a_refusal(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    calls: list[str] = []
    handler = {**NO_CONNECTION, **NO_ANSWER}[name]

    def counted(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return handler(request)

    serve(monkeypatch, counted)
    outcome = cloudflare.check(Credential(ACCOUNT, TOKEN))
    kind = "no_connection" if name in NO_CONNECTION else "no_answer"
    assert (outcome.kind, outcome.may_store) == (kind, "ask")
    assert len(calls) == 1, "no redirect followed, nothing asked twice"
    shows_nothing(outcome.message + outcome.detail)


@pytest.mark.parametrize("handler", [*NO_CONNECTION.values(), _answers(503, text=PAGE)])
def test_a_refusal_stays_one_if_the_reason_cannot_be_asked(
    server: FakeCloudflare, monkeypatch: pytest.MonkeyPatch, handler: Handler
) -> None:
    server.workers_ai = False
    first = [server]
    serve(monkeypatch, lambda request: (first.pop() if first else handler)(request))
    outcome = cloudflare.check(Credential(ACCOUNT, TOKEN))
    assert (outcome.kind, outcome.may_store) == ("refused", "no")
    shows_nothing(outcome.message + outcome.detail)


def test_the_connection_is_a_careful_one(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.test:3128")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca.pem")
    with REAL_CLIENT(TOKEN) as client:
        assert str(client.base_url) == "https://api.cloudflare.com/client/v4/"
        assert client.headers["authorization"] == f"Bearer {TOKEN}"
        assert client.follow_redirects is False
        assert client.trust_env is False and not client._mounts, "no proxy from outside"
        assert client.timeout.connect and client.timeout.read and client.timeout.read <= 30
        context = client._transport._pool._ssl_context  # type: ignore[attr-defined]
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context.minimum_version == ssl.TLSVersion.TLSv1_3


def test_no_file_gets_the_secrets_of_the_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # With recorded traffic, those secrets would reveal the token.
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys"))
    with REAL_CLIENT(TOKEN) as client:
        context = client._transport._pool._ssl_context  # type: ignore[attr-defined]
        assert context.keylog_filename is None


def test_the_check_leaves_nothing_in_a_log(
    server: FakeCloudflare, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cloudflare.check(Credential(ACCOUNT, TOKEN))
    assert caplog.records == [], "the HTTP library logs addresses, and one holds the Account ID"
    logging.getLogger("elsewhere").info("logging works again")
    assert len(caplog.records) == 1


# --- The stored credential ---


def test_both_values_are_stored_as_one_and_read_back(apart: FakeSecurity) -> None:
    cloudflare.store(Credential(ACCOUNT, TOKEN))
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}
    assert cloudflare.load() == Credential(ACCOUNT, TOKEN)
    for argv in apart.calls:
        shows_nothing(" ".join(argv))


def test_nothing_stored_is_a_key_error() -> None:
    with pytest.raises(KeyError):
        cloudflare.load()


@pytest.mark.parametrize(
    "blob",
    [
        TOKEN.encode(),
        b"[]",
        json.dumps({"api_token": TOKEN}).encode(),
        json.dumps({"account_id": ACCOUNT}).encode(),
        json.dumps({"account_id": TOKEN, "api_token": ACCOUNT}).encode(),
        json.dumps({"account_id": ACCOUNT, "api_token": 5}).encode(),
    ],
)
def test_half_a_credential_is_not_one(blob: bytes) -> None:
    keychain.put(NAME, blob)
    with pytest.raises(keychain.KeychainError, match="does not hold both") as caught:
        cloudflare.load()
    assert caught.value.__suppress_context__, "the cause could quote a value"
    shows_nothing(str(caught.value))
    result = CliRunner().invoke(cli.app, ["secrets", "check"])
    assert f"{NAME} incomplete" in result.output
    shows_nothing(result.output)


def test_secrets_check_says_whether_both_are_there() -> None:
    assert f"{NAME} missing" in CliRunner().invoke(cli.app, ["secrets", "check"]).output
    cloudflare.store(Credential(ACCOUNT, TOKEN))
    result = CliRunner().invoke(cli.app, ["secrets", "check"])
    assert f"{NAME} present" in result.output.splitlines()
    shows_nothing(result.output)


# --- The command ---


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Result]:
    """The command on a terminal where the given answers are typed, each one a paste."""

    def invoke(*answers: str) -> Result:
        queue = list(answers)

        @contextmanager
        def hidden(fd: int) -> Iterator[terminal.Ask]:
            def ask(question: str) -> list[str]:
                if not queue:
                    raise EOFError
                return [line.strip() for line in queue.pop(0).splitlines() if line.strip()]

            yield ask

        monkeypatch.setattr(cli, "_own_terminal", lambda: 0)
        monkeypatch.setattr(terminal, "hidden", hidden)
        result = CliRunner().invoke(cli.app, ["secrets", "cloudflare"])
        assert not queue, "not every answer was asked for"
        shows_nothing(result.output, *(a.strip() for a in answers if len(a.strip()) > 7))
        return result

    return invoke


def test_both_values_are_asked_for_checked_and_stored(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    result = run(f"  {ACCOUNT}\n", f"\n{TOKEN} \r\n")
    assert result.exit_code == 0, result.output
    assert f"stored {NAME}" in result.output
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}
    assert len(server.asked) == 1


def test_swapped_values_are_named_and_asked_for_again(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    result = run(TOKEN, ACCOUNT, ACCOUNT, TOKEN)
    assert "looks like an API token" in result.output
    assert "is an Account ID" in result.output
    assert result.exit_code == 0
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}


def test_an_empty_answer_and_two_values_at_once_are_asked_for_again(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    result = run("\n", f"{ACCOUNT}\n{TOKEN}\n", ACCOUNT, TOKEN)
    assert "Nothing was entered" in result.output
    assert "more than one line" in result.output
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}


def test_three_wrong_answers_end_it(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    result = run("abc", "abc", "abc")
    assert result.exit_code == 1
    assert "Nothing was stored" in result.output
    assert stored(apart) is None and server.asked == []


@pytest.mark.parametrize("name", REFUSALS)
def test_refused_values_are_not_stored_and_the_old_ones_stay(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity, name: str
) -> None:
    setup, account, token, *_ = REFUSALS[name]
    for key, value in setup.items():
        setattr(server, key, value)
    result = run(account, token)
    assert result.exit_code == 1 and "Nothing was stored" in result.output
    assert stored(apart) is None
    old = {"account_id": OTHER_ACCOUNT, "api_token": ACCOUNT_TOKEN}
    cloudflare.store(Credential(**old))
    result = run(account, token)
    assert result.exit_code == 1 and "stored before stay" in result.output
    assert stored(apart) == old


def test_new_values_replace_the_old_ones(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    cloudflare.store(Credential(OTHER_ACCOUNT, ACCOUNT_TOKEN))
    result = run(ACCOUNT, TOKEN)
    assert result.exit_code == 0 and "stored already" in result.output
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}


@pytest.mark.parametrize("handler", [NO_CONNECTION["no answer in time"], NO_ANSWER["busy"]])
@pytest.mark.parametrize(
    ("reply", "kept"), [("yes", True), (" YES ", True), ("", False), ("no", False), ("ye", False)]
)
def test_unchecked_values_are_stored_only_on_a_yes(
    run: Callable[..., Result],
    apart: FakeSecurity,
    monkeypatch: pytest.MonkeyPatch,
    handler: Handler,
    reply: str,
    kept: bool,
) -> None:
    serve(monkeypatch, handler)
    result = run(ACCOUNT, TOKEN, reply)
    assert "not checked" in result.output
    assert result.exit_code == (0 if kept else 1)
    assert (stored(apart) is not None) is kept
    assert ("Nothing was stored" in result.output) is not kept


def test_the_end_of_input_stores_nothing(
    run: Callable[..., Result], server: FakeCloudflare, apart: FakeSecurity
) -> None:
    result = run(ACCOUNT)
    assert result.exit_code == 1 and "Nothing was stored" in result.output
    assert stored(apart) is None


def test_a_keychain_that_refuses_is_reported(
    run: Callable[..., Result], server: FakeCloudflare, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuses(name: str, data: bytes) -> None:
        raise keychain.KeychainError(f"could not store {name} in the Keychain")

    monkeypatch.setattr(keychain, "put", refuses)
    result = run(ACCOUNT, TOKEN)
    assert result.exit_code == 1 and f"could not store {NAME}" in result.output


@pytest.mark.parametrize("step", ["check", "store", "api_token"])
@pytest.mark.parametrize("error", [LookupError, ValueError])
def test_an_unexpected_error_shows_its_kind_and_not_its_text(
    run: Callable[..., Result],
    server: FakeCloudflare,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    error: type[Exception],
) -> None:
    def breaks(value: object) -> None:
        raise error(f"{ACCOUNT} {TOKEN}")

    monkeypatch.setattr(cloudflare, step, breaks)
    result = run(ACCOUNT, TOKEN)
    assert result.exit_code == 1 and error.__name__ in result.output
    assert isinstance(result.exception, SystemExit), "no traceback"


def test_tracebacks_never_show_the_values_of_variables() -> None:
    assert cli.app.pretty_exceptions_show_locals is False


@contextmanager
def _piped(values: str) -> Iterator[TextIO]:
    reader, writer = os.pipe()
    os.write(writer, values.encode())
    os.close(writer)
    with open(reader) as pipe:
        yield pipe


@contextmanager
def _saved(values: str) -> Iterator[TextIO]:
    with TemporaryFile("w+") as file:
        file.write(values)
        file.seek(0)
        yield file


@pytest.mark.parametrize("source", [_piped, _saved, None])
def test_input_that_is_not_a_terminal_is_refused_unread(
    server: FakeCloudflare,
    apart: FakeSecurity,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: Callable[[str], AbstractContextManager[TextIO]] | None,
) -> None:
    values = f"{ACCOUNT}\n{TOKEN}\n"
    with (source or _piped)(values) as given:
        monkeypatch.setattr(sys, "stdin", given if source else None)
        code = cli.app(["secrets", "cloudflare"], standalone_mode=False)
        assert given.read() == values
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and "in your own Terminal" in err
    assert server.asked == [] and apart.calls == []
    shows_nothing(err)


@pytest.mark.parametrize("args", [[TOKEN], ["--token", TOKEN], [f"--token={TOKEN}"], [ACCOUNT]])
def test_values_on_the_command_line_are_refused_and_not_repeated(
    server: FakeCloudflare, apart: FakeSecurity, args: list[str]
) -> None:
    result = CliRunner().invoke(cli.app, ["secrets", "cloudflare", *args])
    assert result.exit_code == 2 and "history" in result.output
    assert server.asked == [] and apart.calls == []
    shows_nothing(result.output)


def test_another_system_is_refused_before_anything_is_asked(
    monkeypatch: pytest.MonkeyPatch, apart: FakeSecurity
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cli, "_own_terminal", lambda: pytest.fail("looked for a terminal"))
    result = CliRunner().invoke(cli.app, ["secrets", "cloudflare"])
    assert result.exit_code == 2 and "macOS Keychain" in result.output
    assert apart.calls == []


def test_the_whole_command_on_a_terminal(
    server: FakeCloudflare, apart: FakeSecurity, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the owner sees, and what the shell gets afterwards: neither holds a value, also when
    pastes come at the wrong moment."""
    with pty_terminal() as term:

        class Screen(io.StringIO):
            def write(self, text: str) -> int:
                if text == "Account ID: ":
                    term.press(f"{ACCOUNT}\n".encode())
                elif text == "API token: ":
                    term.press(f"\n{TOKEN}\n\n".encode())
                return super().write(text)

        class Input:
            def fileno(self) -> int:
                return term.fd

        shown, results = Screen(), io.StringIO()
        monkeypatch.setattr(sys, "stdin", Input())
        monkeypatch.setattr(sys, "stderr", shown)
        monkeypatch.setattr(sys, "stdout", results)
        server.meanwhile = lambda: term.press(f"{TOKEN}\n{TOKEN}".encode())
        before = term.mode()
        code = cli.app(["secrets", "cloudflare"], standalone_mode=False)
        assert code in (0, None), shown.getvalue()
        assert term.mode() == before, "the terminal shows what is typed again"
        assert term.left() == b"", "nothing for the shell to run or remember"
        shows_nothing(shown.getvalue() + results.getvalue() + term.screen().decode())
    assert stored(apart) == {"account_id": ACCOUNT, "api_token": TOKEN}


NOTHING, UNKNOWN, STORED = (
    "Nothing was stored",
    "not known whether the new values were stored",
    "The new values are stored",
)
STOPS = {
    "Ctrl-C at a question": (KeyboardInterrupt, NOTHING),
    "Ctrl-C while the rest of a paste is read": (KeyboardInterrupt, NOTHING),
    "Ctrl-C during the check": (KeyboardInterrupt, NOTHING),
    "Ctrl-C while storing": (KeyboardInterrupt, UNKNOWN),
    "Ctrl-C after storing": (KeyboardInterrupt, STORED),
    "the Keychain is too slow to read back": (subprocess.TimeoutExpired, UNKNOWN),
    "an error after storing": (OSError, STORED),
}


@pytest.mark.parametrize("moment", STOPS)
def test_a_stop_says_what_was_stored_and_the_terminal_is_put_back(
    server: FakeCloudflare, apart: FakeSecurity, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    error, says = STOPS[moment]
    stop = error("security", 60) if error is subprocess.TimeoutExpired else error()

    def stops(*_: object) -> None:
        raise stop

    with pty_terminal() as term:

        class Screen(io.StringIO):
            def write(self, text: str) -> int:
                if text == "Account ID: ":
                    if moment == "Ctrl-C at a question":
                        stops()
                    term.press(f"{ACCOUNT}\n".encode())
                elif text == "API token: ":
                    term.press(f"{TOKEN}\n".encode())
                return super().write(text)

        class Results(io.StringIO):
            def write(self, text: str) -> int:
                if "stored" in text and says == STORED:
                    stops()
                return super().write(text)

        class Input:
            def fileno(self) -> int:
                return term.fd

        shown, results = Screen(), Results()
        monkeypatch.setattr(sys, "stdin", Input())
        monkeypatch.setattr(sys, "stderr", shown)
        monkeypatch.setattr(sys, "stdout", results)
        if moment == "Ctrl-C while the rest of a paste is read":
            real_read = os.read

            def read(fd: int, size: int) -> bytes:
                if fd == term.fd and size == 4096:
                    stops()
                return real_read(fd, size)

            monkeypatch.setattr(os, "read", read)
        if moment == "Ctrl-C during the check":
            server.meanwhile = stops
        if says == UNKNOWN:
            real_put = keychain.put

            def put(name: str, data: bytes) -> None:
                real_put(name, data)
                stops()

            monkeypatch.setattr(keychain, "put", put)
        before = term.mode()
        code = cli.app(["secrets", "cloudflare"], standalone_mode=False)
        monkeypatch.undo()
        assert term.mode() == before
        assert code == (130 if error is KeyboardInterrupt else 1)
        assert says in shown.getvalue()
        shows_nothing(shown.getvalue() + results.getvalue() + term.screen().decode())


def test_ctrl_c_says_that_the_old_values_stay(
    run: Callable[..., Result], server: FakeCloudflare
) -> None:
    cloudflare.store(Credential(OTHER_ACCOUNT, ACCOUNT_TOKEN))

    def interrupt() -> None:
        raise KeyboardInterrupt

    server.meanwhile = interrupt
    result = run(ACCOUNT, TOKEN)
    assert result.exit_code == 130
    assert "Nothing was stored. The values stored before stay." in result.output


# --- Scan and redaction ---


def _places() -> dict[str, str]:
    """Where the two values turn up when requests, headers or errors are written down."""
    address = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/v1/chat/completions"
    header = f"Authorization: Bearer {TOKEN}"
    return {
        "address": address,
        "address in capitals": address.upper(),
        "encoded address": urllib.parse.quote(address, safe=""),
        "dashboard address": f"https://dash.cloudflare.com/{ACCOUNT}/ai/workers-ai",
        "address in an error": json.dumps({"error": f"404 Not Found for url '{address}'"}),
        "header": header,
        "header in a dump": repr([(b"authorization", f"Bearer {TOKEN}".encode())]),
        "header in base64": base64.b64encode(header.encode()).decode(),
        "encoded header": urllib.parse.quote(header, safe=""),
        "token in an address": f"https://x.test/?token={TOKEN}&a=1",
        "token as a user": f"https://key:{TOKEN}@x.test/",
        "stored credential": json.dumps({"account_id": ACCOUNT, "api_token": TOKEN}),
        "account in base64": base64.b64encode(f"x{address}".encode()).decode(),
    }


@pytest.mark.parametrize("place", _places())
def test_known_values_are_redacted_wherever_they_turn_up(place: str) -> None:
    blob = json.dumps({"account_id": ACCOUNT, "api_token": TOKEN}).encode()
    ids = harvest_account_ids([blob], []).ids
    assert ids == [ACCOUNT.encode()]
    redactor = Redactor(secret_values(blob, "cloudflare"), ids=ids)
    text = _places()[place]
    assert redactor.redact_text(text)[1] > 0
    shows_nothing(redactor.redact_text(text)[0])


@pytest.mark.parametrize(
    ("place", "left"),
    [
        (
            "address",
            "https://api.cloudflare.com/client/v4/accounts/[REDACTED:pattern]/ai/v1/chat/completions",
        ),
        ("dashboard address", "https://dash.cloudflare.com/[REDACTED:pattern]/ai/workers-ai"),
        ("encoded address", None),
        ("address in capitals", None),
        ("header", "Authorization: Bearer [REDACTED:pattern]"),
        ("token in an address", "https://x.test/?token=[REDACTED:pattern]&a=1"),
    ],
)
def test_values_nobody_knows_are_found_by_their_form(place: str, left: str | None) -> None:
    out, count = Redactor([]).redact_text(_places()[place])
    assert count > 0 and (left is None or out == left)
    shows_nothing(out)


@pytest.mark.parametrize("prefix", ["cfut_", "cfat_", "cfk_", "cfoat_"])
def test_every_prefixed_key_is_found_by_its_form(prefix: str) -> None:
    key = fake_cf_token(prefix)
    assert Redactor([]).redact_text(f"x={key};") == ("x=[REDACTED:pattern];", 1)


def test_a_scan_without_the_keychain_finds_both_by_their_form(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text(_places()["address"] + "\n")
    (tmp_path / "b.txt").write_text(_places()["token in an address"] + "\n")
    found = {(f.path, f.kind) for f in scan_tree(tmp_path, [])}
    for tool in ("pattern", "gitleaks"):
        assert ("a.txt", f"{tool}:cloudflare-account") in found
        assert ("b.txt", f"{tool}:cloudflare-token") in found


def test_secrets_scan_finds_both_values(tmp_path: Path) -> None:
    cloudflare.store(Credential(ACCOUNT, TOKEN))
    for name, text in _places().items():
        (tmp_path / f"{name}.txt").write_text(text + "\n")
    result = CliRunner().invoke(cli.app, ["secrets", "scan", str(tmp_path)])
    assert result.exit_code == 1
    found = {tuple(line.split(":1:", 1)) for line in result.output.splitlines()}
    for name in _places():
        kind = "account_id" if "address" in name and "token" not in name else "secret"
        kind = "account_id" if name == "account in base64" else kind
        assert (f"{name}.txt", kind) in found, name
    shows_nothing(result.output)
