"""The hardened agent container, its per-run egress proxy and its per-run relay.

Each run gets its own ``internal`` network. The agent container's peers are the egress
container (alias ``egress``), which is also on ``bridge`` and allows CONNECT to the hosts on the
run's list only, and, if the model is reached through one, the relay (alias ``relay``), which
alone gets the credential for the model. Secret env values reach a container as bare ``-e NAME``
with the value in the docker CLI's own environment, never on an argv.

Agent processes are signalled from a separate container that joins the agent's process
namespace, never by a command run in the agent's own: a process the agent leaves behind can
stop (SIGSTOP) every process of its user, and can use up the process limit, so such a command
may freeze or fail to start. PID 1 runs as a user of its own: that kill never reaches it, so the
agent must not be able to write its memory and live on in it.
"""

from __future__ import annotations

import contextlib
import errno
import json
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from tryout import config
from tryout.sandbox import collect, disk, docker
from tryout.sandbox.egress import egress_image
from tryout.sandbox.relay import LISTEN_PORT, relay_image
from tryout.schema import TokenLimits
from tryout.secrets.cloudflare import Credential

HOME = "/home/agent"
WORKSPACE = "/workspace"
PROXY_URL = "http://egress:3128"
RELAY_URL = f"http://relay:{LISTEN_PORT}/v1"
NO_PROXY = "localhost,127.0.0.1,::1"
_CA_FILE = "/relay-ca.pem"
# All containers on the internal network run with IPv6 off in their network namespace (the
# internal network has no IPv6 either; this holds even if a Docker version gave it some).
NO_IPV6 = ["--sysctl", "net.ipv6.conf.all.disable_ipv6=1"]
HARDENING = [
    "--user",
    "65534:65534",  # PID 1 only; the agent runs as docker.EXEC_AS_AGENT's user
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
# The relay holds the key, so it says itself that it is not root, whatever its image says. Its
# memory has room for the largest request it takes, read into objects.
RELAY_LIMITS = [
    "--user",
    "65534:65534",
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "128",
    "--memory",
    "256m",
    "--cpus",
    "0.5",
]
_READY_TIMEOUT_S = 15.0
# The relay ends by itself this long after the run's time limit, should nobody have stopped it.
RELAY_OUTLASTS_S = 300
_KILL_WAIT_S = 10.0
_PUMP_CHUNK = 1 << 16
_POLL_S = 0.2
# Run as root with CAP_KILL only, sharing the agent's process namespace, where kill -1 reaches
# every process but PID 1 (sleep) and this shell. After a KILL it prints "stopped" only once no
# other process is left alive: kill's own status says nothing (it fails when there is nothing to
# kill). A zombie is dead: PID 1 never reaps the agent's.
_SIGNAL_SCRIPT = r"""
tries=0
while :; do
    kill -"$1" -1 2>/dev/null
    [ "$1" = KILL ] || { echo signalled; exit 0; }
    left=0
    for status in /proc/[0-9]*/status; do
        pid=${status#/proc/}
        pid=${pid%/status}
        [ "$pid" = 1 ] || [ "$pid" = $$ ] && continue
        state=
        while read -r key value _; do
            [ "$key" = State: ] && { state=$value; break; }
        done 2>/dev/null <"$status"
        case $state in "" | Z | X) ;; *) left=1 ;; esac
    done
    [ $left = 0 ] && { echo stopped; exit 0; }
    tries=$((tries + 1))
    [ $tries -lt 50 ] || exit 3
    sleep 0.1
done
"""


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    timed_out: bool
    oom: bool
    wall_s: float
    # What went over its cap, so that the agent was killed: an output, or all it had on the disk.
    capped: Literal["stdout", "stderr", "workspace"] | None = None
    unwritten: bool = False  # its output could not be saved here, so it was killed
    # This computer's disk was, at some time while the agent worked: its commands may have failed
    # for that, however it ended.
    disk_full: bool = False


@dataclass(frozen=True)
class RelaySetup:
    """What the relay of a run needs."""

    credential: Credential
    model: str  # the provider's name of the one model that is allowed
    limits: TokenLimits
    time_limit_s: int  # of the run
    # For tests, which put a scripted model in the provider's place, with its own certificate.
    uplink: str = "bridge"
    ca_file: Path | None = None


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
    mounts: dict[str, Path] = field(default_factory=dict)  # more read-only files, by their place
    relay: RelaySetup | None = None  # None: the agent reaches its model through the proxy
    # True once a cleanup could not confirm that every agent process was stopped.
    leftovers: bool = field(default=False, init=False)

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
    def relay_name(self) -> str:
        return f"relay-{self.run_id}"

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
        self._wait_until_listening(self.proxy)
        no_proxy = NO_PROXY
        if self.relay is not None:
            self._start_relay(self.relay)
            no_proxy += ",relay"
        env_args: list[str] = []
        proxy_env = {
            "HOME": HOME,
            "HTTPS_PROXY": PROXY_URL,
            "HTTP_PROXY": PROXY_URL,
            "https_proxy": PROXY_URL,
            "http_proxy": PROXY_URL,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }
        for key, value in {**self.env, **proxy_env}.items():
            env_args += ["-e", f"{key}={value}"]
        for name in self.secret_env:
            env_args += ["-e", name]  # the value travels in the docker CLI's environment
        mounts = ["-v", f"{self.volume}:{WORKSPACE}"]
        if self.cli_path is not None:
            mounts += ["-v", f"{self.cli_path.resolve()}:{self.cli_mount}:ro"]
        for place, file in self.mounts.items():
            mounts += ["-v", f"{file.resolve()}:{place}:ro"]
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
                "/",
                self.image,
                "sleep",
                "infinity",
            ],
            env_extra=self.secret_env or None,
        )

    def _start_relay(self, setup: RelaySetup) -> None:
        """It starts on the run's own network and listens on the address it has there. Only then
        is it connected to the outside, where nothing can reach it."""
        secret = {
            "TRYOUT_RELAY_ACCOUNT_ID": setup.credential.account_id,
            "TRYOUT_RELAY_API_TOKEN": setup.credential.api_token,
        }
        limits = setup.limits
        budget = f"{limits.budget_input},{limits.budget_output},{limits.output}"
        options = ["-e", f"TRYOUT_RELAY_MODEL={setup.model}", "-e", f"TRYOUT_RELAY_LIMITS={budget}"]
        options += ["-e", f"TRYOUT_RELAY_LASTS_S={setup.time_limit_s + RELAY_OUTLASTS_S}"]
        for name in secret:
            options += ["-e", name]  # the value travels in the docker CLI's environment
        if setup.ca_file is not None:
            options += ["-v", f"{setup.ca_file.resolve()}:{_CA_FILE}:ro"]
            options += ["-e", f"SSL_CERT_FILE={_CA_FILE}"]
        docker.run(
            [
                "run",
                "-d",
                "--name",
                self.relay_name,
                *self._label,
                *RELAY_LIMITS,
                *NO_IPV6,
                "--network",
                self.network,
                "--network-alias",
                "relay",
                *options,
                relay_image(),
            ],
            env_extra=secret,
        )
        docker.run(["network", "connect", setup.uplink, self.relay_name])
        self._wait_until_listening(self.relay_name)

    def _refuse_network_gateway(self) -> None:
        """Fail closed if the internal network gives the host an address: on a Linux engine a
        gateway address reaches host services (sshd, the docker API)."""
        info = json.loads(docker.run(["network", "inspect", self.network]).stdout)
        configs = (info[0].get("IPAM") or {}).get("Config") or []
        if any(config_.get("Gateway") for config_ in configs):
            raise RuntimeError(
                f"internal network {self.network} has a gateway address; refusing to start"
            )

    def _wait_until_listening(self, name: str) -> None:
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while time.monotonic() < deadline:
            logs = docker.run(["logs", name], check=False)
            if b"listening" in logs.stderr:
                return
            time.sleep(0.1)
        raise RuntimeError(f"{name} did not start")

    def write_home_file(self, rel: str, data: bytes) -> None:
        path = PurePosixPath(rel)
        if not rel or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"HOME file must be relative and stay inside HOME: {rel!r}")
        script = 'umask 077; mkdir -p "$(dirname "$HOME/$1")"; cat > "$HOME/$1"'
        argv = [*docker.EXEC_AS_AGENT, "-i", self.agent, "sh", "-c", script, "_", str(path)]
        docker.run(argv, input=data)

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
        says which stream. The same goes for a workspace over its cap (see ``disk``). If a file
        cannot be written, as on a full disk, the agent is killed too, and ``unwritten`` says so.
        But if its workspace is over the cap then, the agent filled the disk itself, and that
        alone is told. It is killed also once the computer's disk is full, whoever filled it.
        On timeout: SIGTERM to every process but PID 1, ``grace_s`` seconds, then
        SIGKILL. After any exit, processes the agent left behind are killed
        (``kill_leftovers``); a cleanup that fails or stalls is recorded, never raised.
        ``wall_s`` leaves that last cleanup out.
        """
        command = ["docker", *docker.EXEC_AS_AGENT]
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
        unwritten, no_room = threading.Event(), threading.Event()
        watch = disk.Watch(self.volume, self.image, self._label)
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
                if room > 0 and not unwritten.is_set():
                    try:
                        collect.write_all(sink, chunk[:room])
                    except OSError as error:
                        if error.errno in (errno.ENOSPC, errno.EDQUOT):
                            no_room.set()
                        unwritten.set()
                    written += min(len(chunk), room)
                if len(chunk) > room and not over_cap.is_set():
                    capped.append(name)
                    over_cap.set()
                # Past the cap or a failed write, keep draining so the docker client never blocks.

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
        watch.start()
        try:
            try:
                while proc.poll() is None:
                    # A full disk ends it too: a deleted file that is still open is in no count
                    # of the workspace, and could go on to take all that is left.
                    stop = over_cap.is_set() or unwritten.is_set()
                    if stop or watch.over.is_set() or watch.full.is_set():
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
            finally:  # the docker client ends here, also if the run is stopped
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            wall_s = time.monotonic() - started
            self.kill_leftovers()
            for thread in pumps:
                thread.join(timeout=10)
            if feeder is not None:
                feeder.join(timeout=5)
        finally:  # or it would look on for as long as this program runs
            watch.stop(count=unwritten.is_set())
        code = proc.returncode
        cap = "workspace" if watch.over.is_set() else capped[0] if capped else None
        lost = unwritten.is_set() and cap is None
        return ExecResult(
            exit_code=code,
            timed_out=timed_out,
            # Also 137 if we ended it for a full disk.
            oom=code == 137 and not (timed_out or lost or watch.full.is_set()) and cap is None,
            wall_s=wall_s,
            capped=cap,
            unwritten=lost,
            disk_full=no_room.is_set() or watch.full.is_set(),
        )

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes], wait_s: float) -> bool:
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            return False
        return True

    def kill_leftovers(self) -> bool:
        """Kill every process in the agent container but PID 1. False, and ``leftovers`` set
        for good, if that could not be confirmed."""
        stopped = self._signal_all("KILL")
        self.leftovers = self.leftovers or not stopped
        return stopped

    def _signal_all(self, signal: Literal["TERM", "KILL"]) -> bool:
        """Signal every process in the agent container but PID 1, from outside it. True once
        the signal is sent and, for KILL, no process is left alive; never raises for a docker
        call that fails or stalls."""
        try:
            done = docker.run(
                [
                    "run",
                    "--rm",
                    *self._label,
                    "--pid",
                    f"container:{self.agent}",
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    "0:0",
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "KILL",
                    "--security-opt",
                    "no-new-privileges",
                    "--entrypoint",
                    "/bin/sh",
                    egress_image(),
                    "-c",
                    _SIGNAL_SCRIPT,
                    "_",
                    signal,
                ],
                check=False,
            )
        except (subprocess.SubprocessError, OSError):
            return False
        expected = b"stopped" if signal == "KILL" else b"signalled"
        return done.returncode == 0 and done.stdout.strip() == expected

    def save_proxy_log(self, dest: Path) -> collect.OutputCapped | None:
        """Stream the proxy's JSON lines to ``dest``, at most ``config.MAX_PROXY_LOG_BYTES``.
        Returns the cap that was passed, if any (the log's own, or the one on the proxy's
        stderr): the first part of the log is kept either way. Raises CollectError if the log
        could not be read."""
        return self._save_log(self.proxy, dest)

    def save_relay_log(self, dest: Path) -> collect.OutputCapped | None:
        """The same for the relay's log, whose length is limited by the relay itself."""
        return self._save_log(self.relay_name, dest)

    @staticmethod
    def _save_log(name: str, dest: Path) -> collect.OutputCapped | None:
        try:
            collect.stream_to_file(
                ["docker", "logs", name],
                dest,
                max_bytes=config.MAX_PROXY_LOG_BYTES,
                timeout_s=config.DOCKER_TIMEOUT_S,
                keep_partial=True,
            )
        except collect.OutputCapped as capped:
            return capped
        return None

    def proxy_log(self) -> str:
        """The proxy log as text (capped like ``save_proxy_log``)."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "proxy.jsonl"
            self.save_proxy_log(dest)
            return dest.read_text("utf-8", "replace")

    def remove_agent(self) -> bool:
        """Remove the agent container, so nothing can reach the proxy or the workspace any
        more. False if that failed; a docker call that fails or stalls is not raised."""
        try:
            return docker.run(["rm", "-f", self.agent], check=False).returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    def stop_proxy(self) -> bool:
        """Stop the egress container, which makes it log the connections still open; its log
        stays readable. False if it did not exit by itself (killed, or out of memory earlier),
        so its log may lack some; a docker call that fails or stalls is not raised."""
        return self._stop_by_itself(self.proxy)

    def stop_relay(self) -> bool:
        """The same for the relay, whose last line then says that its log is whole."""
        return self._stop_by_itself(self.relay_name)

    @staticmethod
    def _stop_by_itself(name: str) -> bool:
        try:
            stopped = docker.run(["stop", "-t", "10", name], check=False)
            code = docker.run(["wait", name], check=False)
            return stopped.returncode == code.returncode == 0 and code.stdout.strip() == b"0"
        except (subprocess.SubprocessError, OSError):
            return False

    def stop(self) -> None:
        """Remove the run's containers and its network; keep the volume. A docker call that
        fails or stalls is not raised."""
        relay = [self.relay_name] if self.relay is not None else []
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            docker.run(["rm", "-f", self.agent, self.proxy, *relay], check=False)
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            docker.network_rm(self.network)
