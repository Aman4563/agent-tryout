"""The hardened agent container and its per-run egress proxy.

Each run gets its own ``internal`` network. The agent container's only peer is the egress
container (alias ``egress``), which is also on ``bridge`` and allows CONNECT to the agent's
model hosts only. Secret env values reach the container as bare ``-e NAME`` with the value
in the docker CLI's own environment, never on an argv.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from tryout import config
from tryout.sandbox import collect, docker
from tryout.sandbox.egress import egress_image

HOME = "/home/agent"
WORKSPACE = "/workspace"
PROXY_URL = "http://egress:3128"
NO_PROXY = "localhost,127.0.0.1,::1"
# Both containers on the internal network run with IPv6 off in their network namespace (the
# internal network has no IPv6 either; this holds even if a Docker version gave it some).
NO_IPV6 = ["--sysctl", "net.ipv6.conf.all.disable_ipv6=1"]
HARDENING = [
    "--user",
    "1000:1000",
    "--read-only",
    "--tmpfs",
    f"{HOME}:rw,exec,nosuid,nodev,size=512m,uid=1000,gid=1000,mode=0700",
    "--tmpfs",
    "/tmp:rw,exec,nosuid,nodev,size=1g,mode=1777",  # noqa: S108 (a tmpfs inside the container)
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "512",
    "--memory",
    "2.5g",
    "--memory-swap",
    "2.5g",
    "--cpus",
    "2",
]
EGRESS_LIMITS = [
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "128",
    "--memory",
    "128m",
    "--cpus",
    "0.5",
]
_READY_TIMEOUT_S = 15.0
_KILL_WAIT_S = 10.0
_PUMP_CHUNK = 1 << 16
_POLL_S = 0.2


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    timed_out: bool
    oom: bool
    wall_s: float
    capped: Literal["stdout", "stderr"] | None = None  # output went over its cap: killed


@dataclass
class AgentSandbox:
    run_id: str
    image: str
    cli_path: Path | None  # None = no CLI mount (profile check)
    cli_mount: str
    volume: str
    allow: frozenset[str]
    egress_mode: Literal["enforce", "log-only"]
    egress: Literal["connect", "sni"]
    env: dict[str, str]
    secret_env: dict[str, str]

    @property
    def network(self) -> str:
        return f"tryout-int-{self.run_id}"

    @property
    def agent(self) -> str:
        return f"agent-{self.run_id}"

    @property
    def proxy(self) -> str:
        return f"egress-{self.run_id}"

    @property
    def _label(self) -> list[str]:
        return ["--label", f"tryout.run={self.run_id}"]

    def start(self) -> None:
        if self.egress != "connect":
            raise NotImplementedError("SNI passthrough egress is not built yet")
        try:
            self._start()
        except BaseException:
            # A half-started sandbox must not outlive the failure: the agent container's
            # Config.Env holds the secret values.
            self.stop()
            raise

    def _start(self) -> None:
        labels = {"tryout.run": self.run_id}
        docker.network_create_internal(self.network, labels=labels)
        self._refuse_network_gateway()
        docker.run(
            [
                "run",
                "-d",
                "--name",
                self.proxy,
                *self._label,
                *EGRESS_LIMITS,
                *NO_IPV6,
                "--network",
                "bridge",
                "-e",
                f"TRYOUT_ALLOW={','.join(sorted(self.allow))}",
                "-e",
                f"TRYOUT_EGRESS_MODE={self.egress_mode}",
                egress_image(),
            ]
        )
        docker.run(["network", "connect", "--alias", "egress", self.network, self.proxy])
        self._wait_for_proxy()
        env_args: list[str] = []
        proxy_env = {
            "HOME": HOME,
            "HTTPS_PROXY": PROXY_URL,
            "HTTP_PROXY": PROXY_URL,
            "https_proxy": PROXY_URL,
            "http_proxy": PROXY_URL,
            "NO_PROXY": NO_PROXY,
            "no_proxy": NO_PROXY,
        }
        for key, value in {**self.env, **proxy_env}.items():
            env_args += ["-e", f"{key}={value}"]
        for name in self.secret_env:
            env_args += ["-e", name]  # the value travels in the docker CLI's environment
        mounts = ["-v", f"{self.volume}:{WORKSPACE}"]
        if self.cli_path is not None:
            mounts += ["-v", f"{self.cli_path.resolve()}:{self.cli_mount}:ro"]
        docker.run(
            [
                "run",
                "-d",
                "--name",
                self.agent,
                *self._label,
                *HARDENING,
                *NO_IPV6,
                "--network",
                self.network,
                *env_args,
                *mounts,
                "-w",
                WORKSPACE,
                self.image,
                "sleep",
                "infinity",
            ],
            env_extra=self.secret_env or None,
        )

    def _refuse_network_gateway(self) -> None:
        """Fail closed if the internal network gives the host an address: on a Linux engine a
        gateway address reaches host services (sshd, the docker API)."""
        info = json.loads(docker.run(["network", "inspect", self.network]).stdout)
        configs = (info[0].get("IPAM") or {}).get("Config") or []
        if any(config_.get("Gateway") for config_ in configs):
            raise RuntimeError(
                f"internal network {self.network} has a gateway address; refusing to start"
            )

    def _wait_for_proxy(self) -> None:
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while time.monotonic() < deadline:
            logs = docker.run(["logs", self.proxy], check=False)
            if b"listening" in logs.stderr:
                return
            time.sleep(0.1)
        raise RuntimeError(f"egress proxy {self.proxy} did not start")

    def write_home_file(self, rel: str, data: bytes) -> None:
        path = PurePosixPath(rel)
        if not rel or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"HOME file must be relative and stay inside HOME: {rel!r}")
        script = 'umask 077; mkdir -p "$(dirname "$HOME/$1")"; cat > "$HOME/$1"'
        docker.run(["exec", "-i", self.agent, "sh", "-c", script, "_", str(path)], input=data)

    def exec_agent(
        self,
        argv: list[str],
        stdout: BinaryIO,
        stderr: BinaryIO,
        stdin: bytes | None,
        timeout_s: int,
        grace_s: int = 30,
    ) -> ExecResult:
        """Run ``argv`` in the agent container, streaming output to the given files.

        Each stream is capped (``config.MAX_AGENT_STDOUT_BYTES`` / ``..._STDERR_BYTES``):
        over its cap the file is cut there, every agent process is killed and ``capped``
        says which stream. On timeout: SIGTERM to every process but PID 1, ``grace_s``
        seconds, then SIGKILL. After any exit, processes the agent left behind are killed.
        """
        command = ["docker", "exec"]
        if stdin is not None:
            command.append("-i")
        command += ["-w", WORKSPACE, self.agent, *argv]
        started = time.monotonic()
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        over_cap = threading.Event()
        capped: list[Literal["stdout", "stderr"]] = []
        assert proc.stdout is not None and proc.stderr is not None
        streams = (
            (proc.stdout, stdout, config.MAX_AGENT_STDOUT_BYTES, "stdout"),
            (proc.stderr, stderr, config.MAX_AGENT_STDERR_BYTES, "stderr"),
        )

        def pump(
            source: BinaryIO, sink: BinaryIO, cap: int, name: Literal["stdout", "stderr"]
        ) -> None:
            written = 0
            while chunk := source.read1(_PUMP_CHUNK):  # type: ignore[attr-defined]
                room = cap - written
                if room > 0:
                    sink.write(chunk[:room])
                    written += min(len(chunk), room)
                if len(chunk) > room and not over_cap.is_set():
                    capped.append(name)
                    over_cap.set()
                # Past the cap, keep draining so the docker client never blocks.

        pumps = [threading.Thread(target=pump, args=stream, daemon=True) for stream in streams]
        for thread in pumps:
            thread.start()
        feeder: threading.Thread | None = None
        if stdin is not None and proc.stdin is not None:
            pipe = proc.stdin

            def feed() -> None:
                with contextlib.suppress(OSError):
                    pipe.write(stdin)
                with contextlib.suppress(OSError):
                    pipe.close()

            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()
        timed_out = False
        deadline = started + timeout_s
        while proc.poll() is None:
            if over_cap.is_set():
                # Killing the docker client would leave the agent running in the container.
                self._signal_all("KILL")
                self._reap(proc, _KILL_WAIT_S)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                self._signal_all("TERM")
                if not self._reap(proc, grace_s):
                    self._signal_all("KILL")
                    self._reap(proc, _KILL_WAIT_S)
                break
            time.sleep(_POLL_S)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        self._signal_all("KILL")  # whatever the agent left running in the background
        for thread in pumps:
            thread.join(timeout=10)
        if feeder is not None:
            feeder.join(timeout=5)
        code = proc.returncode
        cap = capped[0] if capped else None
        return ExecResult(
            exit_code=code,
            timed_out=timed_out,
            oom=code == 137 and not timed_out and cap is None,
            wall_s=time.monotonic() - started,
            capped=cap,
        )

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes], wait_s: float) -> bool:
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            return False
        return True

    def _signal_all(self, signal: str) -> None:
        # kill -1 reaches every process the agent user owns except PID 1 (sleep) and itself.
        docker.run(["exec", self.agent, "sh", "-c", f"kill -{signal} -1"], check=False)

    def save_proxy_log(self, dest: Path) -> bool:
        """Stream the proxy's JSON lines to ``dest``, at most ``config.MAX_PROXY_LOG_BYTES``.
        Returns True if the log went over the cap; its first part is kept either way."""
        try:
            collect.stream_to_file(
                ["docker", "logs", self.proxy],
                dest,
                max_bytes=config.MAX_PROXY_LOG_BYTES,
                timeout_s=config.DOCKER_TIMEOUT_S,
                keep_partial=True,
            )
        except collect.OutputCapped:
            return True
        return False

    def proxy_log(self) -> str:
        """The proxy log as text (capped like ``save_proxy_log``)."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "proxy.jsonl"
            self.save_proxy_log(dest)
            return dest.read_text("utf-8", "replace")

    def stop(self) -> None:
        """Remove the agent and egress containers and the network; keep the volume."""
        docker.run(["rm", "-f", self.agent, self.proxy], check=False)
        docker.network_rm(self.network)
