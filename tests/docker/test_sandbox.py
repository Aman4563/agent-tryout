import io
import json
import secrets
import shutil
import subprocess
import tarfile
import time
import warnings
from pathlib import Path
from typing import Any

import pytest

from tests.docker.conftest import SandboxFactory
from tests.unit.gitutil import diff_trees
from tests.unit.tokens import FAKE_OAUTH
from tryout import config
from tryout.sandbox import disk, docker, toy
from tryout.sandbox.collect import UnsafeTreeError, home_tar, tar_workspace
from tryout.sandbox.egress import read_proxy_log

pytestmark = pytest.mark.docker
EXEC = ["exec", "--user", "1000:1000"]  # the agent's user; PID 1 has another


def sh(box: Any, script: str, check: bool = False) -> subprocess.CompletedProcess[bytes]:
    return docker.run([*EXEC, "-w", "/workspace", box.agent, "sh", "-c", script], check=check)


def test_container_hardening(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    info = json.loads(docker.run(["inspect", box.agent]).stdout)[0]
    host = info["HostConfig"]
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert not host["CapAdd"], "to read every file is the packing container's right alone"
    assert "no-new-privileges" in host["SecurityOpt"]
    assert host["PidsLimit"] == 512
    assert host["Memory"] == 2684354560
    assert host["MemorySwap"] == 2684354560
    assert host["NanoCpus"] == 2000000000
    assert info["Config"]["User"] == "65534:65534", "PID 1 is not the agent's user"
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
    printed = real([*EXEC, box.agent, "printenv", "TRYOUT_FAKE_TOKEN"]).stdout.decode().strip()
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
    diff = diff_trees(base, final, secrets=[], ids=[])
    assert "-    return a - b" in diff and "+    return a + b" in diff
    if case == "gitignore":
        assert "toy/new.py" in diff and "+X = 1" in diff
    assert ".git/" not in diff


def test_what_the_agent_closed_is_collected_all_the_same(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    """It owns its files, so it can take the right to read them from itself. A link to a link
    is here too, as git and tar each have their own idea of one."""
    box = make_sandbox()
    base = tar_workspace(box.volume, toy_image, [], tmp_path / "base.tar")
    close = "chmod 000 notes.txt shut/in.txt shut toy/calc.py"
    left = f"{FIX}; echo kept > notes.txt; mkdir shut; echo inside > shut/in.txt; {close}"
    left += r"; echo odd > 'back\101slash'"  # as tar writes a capital A, if it reads escapes
    sh(box, f"{left}; ln -s toy one; ln one two", check=True)
    assert sh(box, "cat notes.txt").returncode != 0, "closed"
    assert sh(box, "tar -cf /tmp/x.tar .").returncode != 0, "its own user cannot pack it"
    final = tar_workspace(box.volume, toy_image, [], tmp_path / "final.tar")
    diff = diff_trees(base, final, secrets=[], ids=[])
    for line in ("+kept", "+inside", "+odd", "-    return a - b", "+    return a + b"):
        assert line in diff, line
    assert "old mode" not in diff


# Each in a workspace of its own, as the first one that is found is told.
REFUSED = {
    "a name that is not UTF-8": (r"""touch "$(printf 'f\377.txt')" """, {"name_not_utf8"}),
    "a folder that is not UTF-8": (r"""mkdir "$(printf 'd\377')" """, {"name_not_utf8"}),
    "a link named .gitmodules": ("ln -s toy .gitmodules", {"refused_by_git"}),
    "a name like that of git's folder": ("touch .git:x", {"refused_by_git"}),
}


@pytest.mark.parametrize("what", sorted(REFUSED))
def test_what_cannot_be_taken_is_a_refused_tree_and_no_fault_of_ours(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path, what: str
) -> None:
    script, codes = REFUSED[what]
    box = make_sandbox()
    base = tar_workspace(box.volume, toy_image, [], tmp_path / "base.tar")
    sh(box, script, check=True)
    with pytest.raises(UnsafeTreeError) as told:
        final = tar_workspace(box.volume, toy_image, [], tmp_path / "final.tar")
        diff_trees(base, final, secrets=[], ids=[])
    assert told.value.code in codes
    # It can be removed too: what stays in Docker would stop everything that comes after.
    box.stop()
    assert docker.rm_by_label(box.run_id) == []


@pytest.mark.parametrize("apparmor", [True, False])
def test_folders_in_folders_by_the_thousand_are_a_refused_tree(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    apparmor: bool,
) -> None:  # fmt: skip
    """The Linux of these tests has AppArmor, which lets nobody make or open such a path. Docker on
    a Mac has none, so a container without it makes them, and packs them as it would be there."""
    box, free = make_sandbox(), ["--security-opt", "apparmor=unconfined"]
    volume = ["-v", f"{box.volume}:/workspace", "-w", "/workspace", toy_image]
    dig = "import os\nfor _ in range(20000): os.mkdir('d'); os.chdir('d')"
    docker.run(["run", "--rm", *free, "--user", "1000:1000", *volume, "python3", "-c", dig])
    if not apparmor:
        monkeypatch.setattr(docker, "READS_ALL", [*docker.READS_ALL, *free])
    began = time.monotonic()
    with pytest.raises(UnsafeTreeError) as told:
        final = tar_workspace(box.volume, toy_image, ["*.pyc"], tmp_path / "final.tar")
        diff_trees(final, final, secrets=[], ids=[])
    took = time.monotonic() - began
    print(f"\n20,000 folders in folders, AppArmor {apparmor}: {told.value.code} in {took:.1f} s")
    assert told.value.code in {"path_too_long", "not_packed"} and took < 60
    box.stop()
    assert docker.rm_by_label(box.run_id) == [], "and it can be removed"


def test_the_deepest_folders_that_can_be_opened_are_packed_as_quickly_as_any(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    """If tar is told what to leave out, it takes minutes for them, and one that runs out of time
    is a fault of ours. The agent would have had one more try for it."""
    box = make_sandbox()
    dig = """import os
for name in "abcd":
    os.chdir("/workspace")
    for _ in range(1900):
        os.mkdir(name); os.chdir(name)
    open("f", "w").close()"""
    docker.run([*EXEC, box.agent, "python3", "-c", dig])
    globs = ["*.pyc", "__pycache__", ".pytest_cache"]
    began = time.monotonic()
    packed = tar_workspace(box.volume, toy_image, globs, tmp_path / "final.tar")
    took = time.monotonic() - began
    print(f"\nfour times 1,900 folders in folders are packed in {took:.1f} s")
    with tarfile.open(packed) as tar:
        names = tar.getnames()
    assert all("./" + f"{name}/" * 1900 + "f" in names for name in "abcd") and took < 60
    with pytest.raises(UnsafeTreeError) as told:
        diff_trees(packed, packed, secrets=[], ids=[])
    assert told.value.code == "path_too_long"


def test_sockets_by_the_thousand_are_a_refused_tree(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    """tar says of each that it leaves it out. That is the agent's doing, and no fault of ours."""
    box = make_sandbox()
    make = """import os, socket
for _ in range(12):
    os.mkdir("f" * 200); os.chdir("f" * 200)
for number in range(9000):
    socket.socket(socket.AF_UNIX).bind(str(number))"""
    docker.run([*EXEC, "-w", "/workspace", box.agent, "python3", "-c", make])
    with pytest.raises(UnsafeTreeError) as told:
        tar_workspace(box.volume, toy_image, [], tmp_path / "final.tar")
    assert told.value.code == "not_packed"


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


def test_home_tar_reads_tmpfs(make_sandbox: SandboxFactory, tmp_path: Path) -> None:
    box = make_sandbox()
    box.write_home_file(".fake/session/log.jsonl", b'{"step": 1}\n')
    archive = tmp_path / "home.tar"
    assert home_tar(box.agent, [".fake/session", ".missing"], archive) == archive
    data = archive.read_bytes()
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


# --- Output caps, leftover processes and the network boundary ---


def test_agent_stdout_over_cap_kills_agent(
    make_sandbox: SandboxFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MAX_AGENT_STDOUT_BYTES", 1 << 20)
    box = make_sandbox()
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(["sh", "-c", "yes spam"], out, err, None, timeout_s=120)
    assert result.capped == "stdout"
    assert not result.timed_out and not result.oom
    assert result.wall_s < 60
    assert (tmp_path / "out").stat().st_size == 1 << 20
    assert b"yes spam" not in sh(box, "ps -eo args").stdout
    assert sh(box, "echo alive").stdout.strip() == b"alive", "PID 1 must survive"


def test_agent_stderr_over_cap_kills_agent(
    make_sandbox: SandboxFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MAX_AGENT_STDERR_BYTES", 1 << 20)
    box = make_sandbox()
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(["sh", "-c", "yes noise >&2"], out, err, None, timeout_s=120)
    assert result.capped == "stderr"
    assert (tmp_path / "err").stat().st_size == 1 << 20


# Each would end by itself after 3 GB or 200,000 files, should nobody stop it.
_WRITES = "for i in $(seq 400); do head -c 8M /dev/zero >> {}; sleep 0.05; done"
FILLS = {
    "bytes": _WRITES.format("big"),
    "files": "i=0; while [ $i -lt 200000 ]; do : > f$i; i=$((i + 1)); done",
    "what is not packed": _WRITES.format(".git/big"),
}


@pytest.mark.parametrize("what", FILLS)
def test_an_agent_that_fills_the_disk_is_stopped(
    make_sandbox: SandboxFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    monkeypatch.setattr(config, "MAX_WORKSPACE_BYTES", 64 << 20)
    monkeypatch.setattr(config, "MAX_WORKSPACE_ENTRIES", 2000)
    monkeypatch.setattr(config, "DISK_LOOK_S", 1.0)
    box = make_sandbox()
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(["sh", "-c", FILLS[what]], out, err, None, timeout_s=120)
    print(f"\nstopped for {what} after {result.wall_s:.1f} s:",
          sh(box, "du -sh . | cut -f1").stdout.decode().strip())  # fmt: skip
    assert result.capped == "workspace" and result.exit_code == 137
    assert not (result.timed_out or result.oom or result.unwritten or box.leftovers)
    assert sh(box, "echo alive").stdout.strip() == b"alive", "PID 1 must survive"


def test_a_workspace_is_counted_as_the_disk_has_it(
    make_sandbox: SandboxFactory, toy_image: str
) -> None:
    box = make_sandbox()
    sh(box, "truncate -s 900G hole; head -c 5M /dev/zero > five; ln five again; ln -s / out",
       check=True)  # fmt: skip
    sh(box, "mkdir shut; head -c 1M /dev/zero > shut/in; chmod 000 shut", check=True)
    sh(box, r"""touch "$(printf 'a\nb')" "$(printf '\377')" """, check=True)
    watch = disk.Watch(box.volume, toy_image, box._label)
    try:
        watch._look()
        by_du = "du -sx -B1 . | cut -f1; du -sx --inodes . | cut -f1"
        there = ["-v", f"{box.volume}:/workspace:ro", "-w", "/workspace", toy_image]
        told = docker.run(["run", "--rm", *docker.READS_ALL, *there, "sh", "-c", by_du]).stdout
        assert watch.held == tuple(int(number) for number in told.split())
        assert watch.held is not None and 6 << 20 < watch.held[0] < 8 << 20
        assert not watch.over.is_set()
        # Now only the file system is asked, until it holds two gigabytes more.
        began = time.monotonic()
        said = [watch._ask() for _ in range(50)]
        took = (time.monotonic() - began) / len(said)
        print(f"\none look at the disk takes {took * 1000:.1f} ms")
        assert {len(numbers or []) for numbers in said} == {2} and took < 1
    finally:
        watch._close()
    # It ends with its stdin, and nothing stays.
    assert [name for name in docker.by_label(box.run_id) if box.run_id not in name] == []


def test_leftover_processes_killed_after_normal_exit(
    make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    box = make_sandbox()
    script = "nohup sleep 301 >/dev/null 2>&1 & sleep 302 & echo started"
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(["sh", "-c", script], out, err, None, timeout_s=60)
    assert result.exit_code == 0 and not result.timed_out and result.capped is None
    left = sh(box, "ps -eo args").stdout.decode()
    assert "sleep 301" not in left and "sleep 302" not in left
    assert sh(box, "echo alive").stdout.strip() == b"alive"


def test_the_agent_cannot_touch_the_main_process(
    make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    """The cleanup's kill never reaches PID 1, so an agent able to write its memory could live
    on in it. The agent still owns its workspace (a mounted volume), HOME and /tmp."""
    box = make_sandbox(secret_env={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})
    box.write_home_file(".cli/auth.json", b"secret")
    script = """
id -u; stat -c %u /proc/1
echo x >> toy/calc.py && echo x > new.py && git add -A && rm new.py && echo workspace
echo y >> ~/.cli/auth.json && echo y > ~/other && echo y > /tmp/other && echo home
for f in mem environ; do
    python3 -c 'import sys; open(sys.argv[1], sys.argv[2])' /proc/1/$f \\
        $([ $f = mem ] && echo r+b || echo rb) 2>/dev/null && echo "opened $f"
done
kill -KILL 1 2>/dev/null && echo killed
printenv TRYOUT_FAKE_TOKEN
"""
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        box.exec_agent(["sh", "-c", script], out, err, None, timeout_s=60)
    lines = (tmp_path / "out").read_text().splitlines()
    assert lines == ["1000", "65534", "workspace", "home", FAKE_OAUTH], (
        tmp_path / "err"
    ).read_text()


def test_the_cleanup_is_confirmed_when_nothing_is_left(make_sandbox: SandboxFactory) -> None:
    """kill fails when there is no process to signal, which is what an honest agent leaves."""
    box = make_sandbox()
    assert box.kill_leftovers() is True and box.leftovers is False


def test_the_cleanup_works_when_the_process_limit_is_used_up(
    make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    """A command may fail to start in a container at its process limit; the cleanup's own
    process does not count towards it."""
    box = make_sandbox()
    fill = """
import os, time
if not os.fork():
    null = os.open("/dev/null", os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    while True:
        try:
            if not os.fork():
                time.sleep(600)
        except OSError:
            time.sleep(0.01)
for _ in range(3000):
    time.sleep(0.01)
    try:
        if not os.fork():
            os._exit(0)
        os.wait()
    except OSError:
        print("full")
        break
"""
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        result = box.exec_agent(["python3", "-c", fill], out, err, None, timeout_s=60)
    assert result.exit_code == 0 and (tmp_path / "out").read_bytes() == b"full\n"
    assert box.leftovers is False
    # Read from outside: the dead still count towards the limit until they are reaped.
    rows = docker.run(["top", box.agent, "-eo", "pid,args"]).stdout.decode().splitlines()[1:]
    assert [row.split(None, 1)[1] for row in rows] == ["sleep infinity"], "only PID 1 is left"


def test_a_credential_file_is_absent_only_if_the_container_can_tell(
    make_sandbox: SandboxFactory,
) -> None:
    from tryout.spike import _read_back

    box = make_sandbox()
    rel = ".cli/auth.json"
    assert _read_back(box, rel) == b"", "no folder"
    sh(box, "mkdir ~/.cli", check=True)
    assert _read_back(box, rel) == b"", "no file"
    sh(box, "echo secret > ~/.cli/auth.json", check=True)
    assert _read_back(box, rel) == b"secret\n"
    for hidden, undo in (
        ("chmod 000 ~/.cli", "chmod 700 ~/.cli"),
        ("chmod 000 ~/.cli/auth.json", "chmod 600 ~/.cli/auth.json"),
        ("rm ~/.cli/auth.json; ln -s nowhere ~/.cli/auth.json", "rm ~/.cli/auth.json"),
        ("mkfifo ~/.cli/auth.json", "rm ~/.cli/auth.json"),
        ("rmdir ~/.cli; echo x > ~/.cli", "rm ~/.cli"),
    ):
        sh(box, hidden, check=True)
        assert _read_back(box, rel) is None, hidden
        sh(box, undo, check=True)
    docker.run(["kill", box.agent])
    assert _read_back(box, rel) is None, "docker exec exits 1 for a stopped container too"


def test_proxy_log_is_streamed_with_a_cap(
    make_sandbox: SandboxFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = make_sandbox()
    for _ in range(3):
        sh(box, "curl -sS --max-time 5 https://github.com")
    assert box.save_proxy_log(tmp_path / "proxy.jsonl") is None
    assert len(read_proxy_log((tmp_path / "proxy.jsonl").read_text())) >= 3
    monkeypatch.setattr(config, "MAX_PROXY_LOG_BYTES", 100)
    capped = box.save_proxy_log(tmp_path / "small.jsonl")
    assert capped is not None and (capped.stream, capped.limit) == ("stdout", 100)
    assert (tmp_path / "small.jsonl").stat().st_size == 100, "the truncated log is kept"


def test_a_tunnel_the_far_end_never_closes_is_in_the_log(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    serve = (
        "import socket, time\n"
        "s = socket.create_server(('0.0.0.0', 443)); print('ready', flush=True)\n"
        "conn, _ = s.accept(); time.sleep(600)\n"
    )
    name = "test-far-" + secrets.token_hex(4)
    docker.run(["run", "-d", "--rm", "--name", name, "--user", "0:0", "--network", "bridge",
                toy_image, "python3", "-c", serve])  # fmt: skip
    try:
        info = json.loads(docker.run(["inspect", name]).stdout)[0]
        address = info["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        for _ in range(100):
            if b"ready" in docker.run(["logs", name]).stdout:
                break
            time.sleep(0.1)
        box = make_sandbox(allow=frozenset({address}))
        call = (
            "import socket\n"
            "c = socket.create_connection(('egress', 3128), timeout=10)\n"
            f"c.sendall(b'CONNECT {address}:443 HTTP/1.1\\r\\n\\r\\n')\n"
            "print(c.recv(64)); c.sendall(b'hello')\n"
        )
        with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
            box.exec_agent(["python3", "-c", call], out, err, None, timeout_s=60)
        assert b"200" in (tmp_path / "out").read_bytes()
        assert box.remove_agent() is True
        assert read_proxy_log(box.proxy_log()) == [], "the tunnel is still open"
        assert box.stop_proxy() is True
        (entry,) = read_proxy_log(box.proxy_log())
        assert (entry.host, entry.decision, entry.bytes_up) == (address, "allow", 5)
    finally:
        docker.run(["rm", "-f", name], check=False)


def test_an_agent_cannot_bring_the_proxy_down(make_sandbox: SandboxFactory, tmp_path: Path) -> None:
    """One that did not end by itself is a fault of ours, and the run would be made again. Some
    8,000 requests that nobody finishes were enough for that."""
    box = make_sandbox()
    flood = """import resource, socket
most = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))
proxy, held = (socket.gethostbyname("egress"), 3128), []
for _ in range(10000):
    try:
        held.append(socket.create_connection(proxy, timeout=10))
    except OSError as error:
        print(error)
        break
    try:
        held[-1].sendall(b"CONNECT " + b"x" * 16000)
    except OSError:
        pass  # turned down
print(len(held))"""
    with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
        box.exec_agent(["python3", "-c", flood], out, err, None, timeout_s=120)
    said = (tmp_path / "out").read_text().split()
    print(f"\nthe proxy was asked for {' '.join(said)} connections at once")
    assert box.remove_agent() is True and box.stop_proxy() is True
    assert said == ["10000"]
    log = read_proxy_log(box.proxy_log())
    assert {entry.reason for entry in log} == {"bad-request", "too-many-connections"}
    assert len(log) > 9000 and {entry.decision for entry in log} == {"deny"}


def test_agent_has_no_ipv6_address_but_loopback(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    lines = sh(box, "cat /proc/net/if_inet6", check=True).stdout.decode().splitlines()
    interfaces = {line.split()[-1] for line in lines if line.strip()}
    assert interfaces <= {"lo"}, lines
    off = "cat /proc/sys/net/ipv6/conf/all/disable_ipv6 /proc/sys/net/ipv6/conf/eth0/disable_ipv6"
    assert sh(box, off, check=True).stdout.split() == [b"1", b"1"]
    proxy = docker.run(["exec", box.proxy, "sh", "-c", off.replace("eth0", "default")])
    assert proxy.stdout.split() == [b"1", b"1"], "the egress container too"


def test_hardening_flags_hold_at_runtime(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    info = json.loads(docker.run(["inspect", box.agent]).stdout)[0]
    host = info["HostConfig"]
    assert host["Privileged"] is False
    assert host["NetworkMode"] == box.network
    assert not any("unconfined" in opt for opt in host["SecurityOpt"] or [])
    touched = sh(box, "touch /usr/x")
    assert touched.returncode != 0 and b"Read-only file system" in touched.stderr
    assert sh(box, "test -e /usr/x").returncode != 0


def _curl_code(box: Any, url: str, extra: str = "") -> int:
    out = sh(box, f"curl -sS --noproxy '*' --max-time 8 {extra} -o /dev/null {url}; echo $?")
    return int(out.stdout.decode().split()[-1])


# curl: 6 could not resolve, 7 could not connect, 28 timed out.
NO_ROUTE = {6, 7, 28}


def test_direct_public_ip_unreachable(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    assert _curl_code(box, "https://1.1.1.1") in {7, 28}


def test_metadata_address_unreachable(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    assert _curl_code(box, "http://169.254.169.254/latest/meta-data/") in {7, 28}


def _network_info(box: Any) -> dict[str, Any]:
    info: dict[str, Any] = json.loads(docker.run(["network", "inspect", box.network]).stdout)[0]
    return info


def _subnet_host_one(box: Any) -> str:
    import ipaddress

    subnet = _network_info(box)["IPAM"]["Config"][0]["Subnet"]
    return str(next(ipaddress.ip_network(subnet).hosts()))


def test_internal_network_gives_the_host_no_address(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    info = _network_info(box)
    assert info["Internal"] is True
    assert info["Options"].get("com.docker.network.bridge.inhibit_ipv4") == "true"
    assert not any(cfg.get("Gateway") for cfg in info["IPAM"]["Config"])
    routes = sh(box, "cat /proc/net/route", check=True).stdout.decode().splitlines()[1:]
    assert routes, "the agent has an interface on the internal network"
    assert not [r for r in routes if r.split()[1] == "00000000"], "no default route"


def test_bridge_addresses_unreachable(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    for address in (_subnet_host_one(box), "172.17.0.1"):
        for port in (22, 53, 80, 443, 2375, 2376):
            assert _curl_code(box, f"http://{address}:{port}/") in {7, 28}, (address, port)


@pytest.mark.skipif("_docker_desktop()", reason="a Linux engine's host shares the bridge")
def test_linux_host_listener_unreachable(make_sandbox: SandboxFactory, toy_image: str) -> None:
    import http.server
    import threading

    server = http.server.HTTPServer(("0.0.0.0", 0), http.server.SimpleHTTPRequestHandler)  # noqa: S104
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        control = docker.run(
            ["run", "--rm", "--network", "bridge", "--label", "tryout.run=test-control",
             toy_image, "sh", "-c",
             f"curl -sS --max-time 8 -o /dev/null -w '%{{http_code}}' http://172.17.0.1:{port}/"],
            check=False,
        )  # fmt: skip
        assert control.stdout.decode().strip() == "200", (
            "positive control: host reachable on bridge"
        )
        box = make_sandbox()
        for address in (_subnet_host_one(box), "172.17.0.1"):
            assert _curl_code(box, f"http://{address}:{port}/") in NO_ROUTE, address
    finally:
        server.shutdown()


def test_dns_does_not_resolve_outside_names(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    for name in ("github.com", "example.com"):
        looked = sh(box, f"getent hosts {name}")
        assert looked.returncode != 0 and looked.stdout == b"", name
    assert sh(box, "getent hosts egress").returncode == 0, "the proxy alias still resolves"


def _docker_desktop() -> bool:
    out = docker.run(["info", "--format", "{{.OperatingSystem}}"], check=False)
    return b"Docker Desktop" in out.stdout


@pytest.mark.skipif("not _docker_desktop()", reason="host.docker.internal is Docker Desktop's")
def test_host_services_unreachable_from_agent(make_sandbox: SandboxFactory, toy_image: str) -> None:
    import http.server
    import threading

    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        control = docker.run(
            ["run", "--rm", "--network", "bridge", "--label", "tryout.run=test-control",
             toy_image, "sh", "-c",
             f"curl -sS --max-time 8 -o /dev/null -w '%{{http_code}}' http://host.docker.internal:{port}/"],
            check=False,
        )  # fmt: skip
        assert control.stdout.decode().strip() == "200", (
            "positive control: host reachable on bridge"
        )
        box = make_sandbox()
        for host in ("host.docker.internal", "192.168.65.254", "gateway.docker.internal"):
            assert _curl_code(box, f"http://{host}:{port}/") in NO_ROUTE, host
    finally:
        server.shutdown()


def test_a_deleted_file_that_is_still_open_cannot_fill_the_disk(
    make_sandbox: SandboxFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No count of the workspace finds it. The disk counts as full here once this much of it is
    taken, far from its real end."""
    margin, chunk, chunks = 400 << 20, 20 << 20, 100  # 2 GB, should nobody stop it
    box = make_sandbox()
    free = shutil.disk_usage(config.CACHE).free
    assert free > 2 * chunk * chunks, "this test would fill the disk itself"
    monkeypatch.setattr(config, "FULL_DISK_BYTES", free - margin)
    script = (
        f"exec 3>big; rm big; i=0; while [ $i -lt {chunks} ]; do "
        f"head -c {chunk} /dev/zero >&3 || exit 1; i=$((i+1)); echo $i; sleep 0.25; done"
    )
    out = io.BytesIO()
    result = box.exec_agent(["sh", "-c", script], out, io.BytesIO(), None, timeout_s=300, grace_s=1)
    written = int(out.getvalue().split()[-1]) * chunk
    more = (written - margin) >> 20
    warnings.warn(f"{more} MiB more were written after the disk counted as full", stacklevel=1)
    assert written - margin < 600 << 20
    assert result.disk_full and result.exit_code == 137
    assert not (result.oom or result.timed_out or result.capped or result.unwritten)
