import io
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from tests.docker.conftest import SandboxFactory
from tests.unit.tokens import FAKE_OAUTH
from tryout.sandbox import docker, toy
from tryout.sandbox.collect import diff_trees, home_tar, tar_workspace
from tryout.sandbox.egress import read_proxy_log

pytestmark = pytest.mark.docker


def sh(box: Any, script: str, check: bool = False) -> subprocess.CompletedProcess[bytes]:
    return docker.run(["exec", "-w", "/workspace", box.agent, "sh", "-c", script], check=check)


def test_container_hardening(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    info = json.loads(docker.run(["inspect", box.agent]).stdout)[0]
    host = info["HostConfig"]
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert "no-new-privileges" in host["SecurityOpt"]
    assert host["PidsLimit"] == 512
    assert host["Memory"] == 2684354560
    assert host["MemorySwap"] == 2684354560
    assert host["NanoCpus"] == 2000000000
    assert info["Config"]["User"] == "1000:1000"
    assert set(host["Tmpfs"]) == {"/home/agent", "/tmp"}
    mounts = info["Mounts"]
    assert len(mounts) == 2
    by_dest = {m["Destination"]: m for m in mounts}
    assert by_dest["/opt/cli/fakecli"]["Type"] == "bind"
    assert by_dest["/opt/cli/fakecli"]["RW"] is False
    assert by_dest["/workspace"]["Type"] == "volume"
    assert not any("docker.sock" in (m.get("Source") or "") for m in mounts)
    whoami = sh(box, "id -u; touch /usr/x 2>&1; echo $?; touch $HOME/ok && echo home-ok")
    lines = whoami.stdout.decode().split()
    assert lines[0] == "1000"
    assert "home-ok" in lines


def test_agent_cannot_reach_internet(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    proxied = sh(box, "curl -sS --max-time 10 https://github.com")
    assert proxied.returncode != 0
    direct = sh(box, "curl -sS --max-time 10 --noproxy '*' https://github.com")
    assert direct.returncode != 0
    entries = read_proxy_log(box.proxy_log())
    assert ("github.com", "deny") in {(e.host, e.decision) for e in entries}


@pytest.mark.network
def test_allowlisted_host_reachable(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox(allow=frozenset({"example.com"}))
    out = sh(box, "curl -sS -o /dev/null -w '%{http_code}' --max-time 20 https://example.com")
    assert out.stdout.decode().strip() == "200", out.stderr


def test_secret_env_not_on_argv(
    make_sandbox: SandboxFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []
    real = docker.run

    def spy(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(docker, "run", spy)
    box = make_sandbox(secret_env={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})
    assert seen, "the sandbox must start through docker.run"
    for argv in seen:
        assert not any(FAKE_OAUTH in arg for arg in argv), argv
    printed = real(["exec", box.agent, "printenv", "TRYOUT_FAKE_TOKEN"]).stdout.decode().strip()
    assert printed == FAKE_OAUTH


def test_workspace_is_single_commit_no_remote(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    out = sh(box, "git rev-list --all | wc -l; echo ---; git remote; echo ---; git tag", check=True)
    count, remotes, tags = out.stdout.decode().split("---")
    assert count.strip() == "1"
    assert remotes.strip() == "" and tags.strip() == ""
    files = sh(box, "ls", check=True).stdout.decode().split()
    assert "toy" in files and "hidden" not in files and "Dockerfile" not in files


FIX = "sed -i 's/a - b/a + b/' toy/calc.py"
AGENT_ACTIONS = {
    "commit": f"{FIX} && git -c user.name=a -c user.email=a@b commit -qam x",
    "delete-git": f"{FIX} && rm -rf .git",
    "gitignore": f"{FIX} && echo 'X = 1' > toy/new.py && echo 'toy/new.py' >> .gitignore",
}


@pytest.mark.parametrize("case", sorted(AGENT_ACTIONS))
def test_diff_survives_agent_commit_and_git_delete(
    make_sandbox: SandboxFactory, toy_image: str, case: str, tmp_path: Path
) -> None:
    box = make_sandbox()
    base = tar_workspace(box.volume, toy_image, [], tmp_path / "base.tar")
    sh(box, AGENT_ACTIONS[case], check=True)
    final = tar_workspace(box.volume, toy_image, [], tmp_path / "final.tar")
    diff = diff_trees(base, final)
    assert "-    return a - b" in diff and "+    return a + b" in diff
    if case == "gitignore":
        assert "toy/new.py" in diff and "+X = 1" in diff
    assert ".git/" not in diff


def test_timeout_sends_term_then_kill(make_sandbox: SandboxFactory, tmp_path: Path) -> None:
    box = make_sandbox()
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(
            ["sh", "-c", "trap '' TERM; sleep 600"], out, err, None, timeout_s=2, grace_s=1
        )
    assert result.timed_out
    assert not result.oom
    assert result.wall_s < 10
    assert sh(box, "echo alive").stdout.strip() == b"alive", "PID 1 must survive"


def test_exec_agent_streams_output_and_stdin(make_sandbox: SandboxFactory, tmp_path: Path) -> None:
    box = make_sandbox()
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(
            ["sh", "-c", "cat; echo oops >&2; exit 3"], out, err, b"prompt text", timeout_s=30
        )
    assert (result.exit_code, result.timed_out, result.oom) == (3, False, False)
    assert (tmp_path / "out").read_bytes() == b"prompt text"
    assert (tmp_path / "err").read_bytes() == b"oops\n"


def test_home_tar_reads_tmpfs(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    box.write_home_file(".fake/session/log.jsonl", b'{"step": 1}\n')
    data = home_tar(box.agent, [".fake/session", ".missing"])
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = tar.getmember(".fake/session/log.jsonl")
        assert member.mode & 0o077 == 0
        extracted = tar.extractfile(member)
        assert extracted is not None and extracted.read() == b'{"step": 1}\n'


def test_stop_removes_containers_and_network_keeps_volume(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    box.stop()
    names = docker.run(["ps", "-a", "--format", "{{.Names}}"]).stdout.decode().split()
    assert box.agent not in names and box.proxy not in names
    nets = docker.run(["network", "ls", "--format", "{{.Name}}"]).stdout.decode().split()
    assert box.network not in nets
    vols = docker.run(["volume", "ls", "--format", "{{.Name}}"]).stdout.decode().split()
    assert box.volume in vols
    assert toy.TOY_REPO
