from pathlib import Path

import pytest

from tests.unit.tokens import FAKE_OAUTH
from tryout import spike
from tryout.sandbox.collect import UnsafeTreeError
from tryout.spike import SpikeError


def test_redact_and_scan_error_names_no_secret(tmp_path: Path) -> None:
    staging = tmp_path / "spike-run"
    staging.mkdir()
    (staging / f"cred-{FAKE_OAUTH}.txt").write_text(f"token {FAKE_OAUTH}\n")
    (staging / "native.ndjson").write_text('{"text": "' + FAKE_OAUTH + '"}\n')
    with pytest.raises(SpikeError) as caught:
        spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    message = str(caught.value)
    assert "name:" in message and FAKE_OAUTH not in message and FAKE_OAUTH[:24] not in message
    assert not staging.exists(), "the unredacted output is deleted"


def test_redact_and_scan_passes_clean_output(tmp_path: Path) -> None:
    staging = tmp_path / "spike-run"
    staging.mkdir()
    (staging / "native.ndjson").write_text('{"text": "' + FAKE_OAUTH + '"}\n')
    spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    assert FAKE_OAUTH not in (staging / "native.ndjson").read_text()


def test_failure_message_is_redacted() -> None:
    error = spike._redacted_failure(
        UnsafeTreeError(f"member path escapes the tree: '../{FAKE_OAUTH}'"), [FAKE_OAUTH.encode()]
    )
    assert isinstance(error, SpikeError)
    assert "UnsafeTreeError" in str(error) and FAKE_OAUTH not in str(error)
