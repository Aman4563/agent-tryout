"""The scripted model in the provider's place, for tests with containers.

It answers under the provider's name and port, on a network that has no way out. So a test can't
reach the real one, whatever goes wrong. Its certificate is made for the one test.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.e2e.model import scripted_model
from tests.e2e.model.scripted_model import MODEL, Step
from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout.agents.opencode import LIMITS
from tryout.sandbox import docker, relay
from tryout.sandbox.container import RelaySetup
from tryout.schema import TokenLimits
from tryout.secrets.cloudflare import Credential

CREDENTIAL = Credential(FAKE_CF_ACCOUNT, fake_cf_token())


def certificate(folder: Path, name: str = relay.HOST) -> tuple[Path, Path]:
    """A certificate for ``name`` that vouches for itself, and its key."""
    folder.mkdir(parents=True, exist_ok=True)
    cert, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-nodes", "-days", "2", "-subj", "/CN=scripted",
            "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-addext", f"subjectAltName=DNS:{name}", "-keyout", str(key), "-out", str(cert),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )  # fmt: skip
    key.chmod(0o644)  # the model runs as another user
    return cert, key


@dataclass
class Provider:
    tag: str
    network: str
    trusted: Path  # the certificate that the relay is told to trust
    record: Path = field(repr=False)

    @property
    def container(self) -> str:
        return f"model-{self.tag}"

    def relay(self, limits: TokenLimits = LIMITS["small"]) -> RelaySetup:
        return RelaySetup(
            CREDENTIAL, MODEL, limits, 1800, uplink=self.network, ca_file=self.trusted
        )

    def requests(self) -> list[dict[str, Any]]:
        """What the model was asked, with the path and the headers."""
        text = self.record.read_text(encoding="utf-8") if self.record.exists() else ""
        return [json.loads(line) for line in text.splitlines()]


@contextmanager
def provider(folder: Path, steps: list[Step], *, name: str = relay.HOST) -> Iterator[Provider]:
    """A scripted model with a certificate for ``name``, reached as the provider is."""
    tag = "test-" + secrets.token_hex(4)
    folder.mkdir(parents=True, exist_ok=True)
    cert, key = certificate(folder / "tls", name)
    script = folder / "script.json"
    script.write_text(json.dumps(steps), encoding="utf-8")
    out = folder / "asked"
    out.mkdir()
    out.chmod(0o777)  # the model runs as another user
    made = Provider(tag, f"tryout-up-{tag}", cert, out / "requests.jsonl")
    labels = {"tryout.run": tag}
    try:
        docker.network_create_internal(made.network, labels=labels)
        docker.run(
            [
                "run", "-d", "--name", made.container, "--label", f"tryout.run={tag}",
                "--network", made.network, "--network-alias", relay.HOST,
                "--read-only", "--cap-drop", "ALL", "--memory", "128m",
                "-v", f"{Path(scripted_model.__file__).resolve()}:/model.py:ro",
                "-v", f"{script.resolve()}:/script.json:ro",
                "-v", f"{cert.resolve()}:/cert.pem:ro", "-v", f"{key.resolve()}:/key.pem:ro",
                "-v", f"{out.resolve()}:/asked",
                "--entrypoint", "python", relay.relay_image(), "/model.py", "/script.json",
                "--cert", "/cert.pem", "--key", "/key.pem", "--record", "/asked/requests.jsonl",
            ]
        )  # fmt: skip
        deadline = time.monotonic() + 30
        while b"listening" not in docker.run(["logs", made.container]).stderr:
            assert time.monotonic() < deadline, docker.run(["logs", made.container]).stderr
            time.sleep(0.1)
        yield made
        said = docker.run(["logs", made.container]).stderr
        assert b"Traceback" not in said, said.decode("utf-8", "replace")[-2000:]
    finally:
        docker.rm_by_label(tag)
