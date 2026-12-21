import secrets
import subprocess
import time

import pytest

from tryout.sandbox import docker
from tryout.sandbox.egress import egress_image, read_proxy_log

pytestmark = pytest.mark.docker

CLIENT = """
import http.client
conn = http.client.HTTPSConnection("egress", 3128, timeout=20)
conn.set_tunnel("github.com", 443)
try:
    conn.request("GET", "/")
except OSError as exc:
    print("TUNNEL-FAILED", exc)
else:
    print("TUNNEL-OPEN", conn.getresponse().status)
"""


def test_egress_image_builds_and_refuses_unlisted() -> None:
    image = egress_image()
    assert image.startswith("tryout/egress:")
    tag = "test-" + secrets.token_hex(4)
    net, proxy = f"tryout-int-{tag}", f"egress-{tag}"
    docker.run(["network", "create", "--internal", "--label", f"tryout.run={tag}", net])
    try:
        docker.run(
            [
                "run", "-d", "--name", proxy, "--label", f"tryout.run={tag}",
                "--network", net, "--network-alias", "egress",
                "-e", "TRYOUT_ALLOW=example.com", "-e", "TRYOUT_EGRESS_MODE=enforce",
                image,
            ]
        )  # fmt: skip
        for _ in range(50):
            if b"listening" in docker.run(["logs", proxy]).stderr:
                break
            time.sleep(0.1)
        out = docker.run(
            [
                "run", "--rm", "--label", f"tryout.run={tag}", "--network", net,
                "--entrypoint", "python", image, "-c", CLIENT,
            ],
            timeout=60,
        )  # fmt: skip
        assert b"TUNNEL-FAILED" in out.stdout and b"403" in out.stdout, out.stdout
        log = read_proxy_log(docker.run(["logs", proxy]).stdout.decode())
        assert ("github.com", 443, "deny") in {(e.host, e.port, e.decision) for e in log}
    finally:
        subprocess.run(["docker", "rm", "-f", proxy], capture_output=True)
        subprocess.run(["docker", "network", "rm", net], capture_output=True)
