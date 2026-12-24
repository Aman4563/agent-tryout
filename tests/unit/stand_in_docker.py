"""A docker CLI that keeps its containers, networks and volumes as files, for tests that run the
harness as a program of its own. ``STAND_IN_STATE`` names the folder."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

NO_GATEWAY = [{"IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]}}]


def main(args: list[str]) -> None:
    state = Path(os.environ["STAND_IN_STATE"])
    label = next((a.split("=", 1)[1] for a in args if a.startswith(("tryout.run=", "label="))), "")
    label = label.removeprefix("tryout.run=")

    def make(kind: str, name: str) -> None:
        (state / f"{kind} {name}").write_text(label)

    def remove(kind: str, names: list[str]) -> None:
        for name in names:
            (state / f"{kind} {name}").unlink(missing_ok=True)

    def listed(kind: str) -> None:
        for path in state.glob(f"{kind} *"):
            if path.read_text() == label:
                print(path.name.split(" ", 1)[1])

    match args:
        case ["network", "create", *_, name]:
            make("network", name)
        case ["network", "inspect", _]:
            print(json.dumps(NO_GATEWAY))
        case ["network", "ls", *_]:
            listed("network")
        case ["network", "rm", *names]:
            remove("network", names)
        case ["volume", "create", *_, name]:
            make("volume", name)
        case ["volume", "ls", *_]:
            listed("volume")
        case ["volume", "rm", "-f", *names]:
            remove("volume", names)
        case ["run", "-d", "--name", name, *_]:
            make("container", name)
        case ["ps", *_]:
            listed("container")
        case ["rm", "-f", *names]:
            # The real client ends on Ctrl-C even if it was started with that signal ignored.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            (state / "removing").touch()
            time.sleep(float(os.environ.get("STAND_IN_RM_S", "0")))
            remove("container", names)
        case ["logs", _]:
            print("listening", file=sys.stderr)
        case ["wait", _]:
            print(0)
        case ["exec", *rest] if "/workspace" in rest:  # the agent, which runs on and on
            for each in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
                signal.signal(each, signal.SIG_IGN)
            (state / "agent.pid").write_text(str(os.getpid()))
            time.sleep(60)
        case ["exec", *rest] if "-i" in rest:
            sys.stdin.buffer.read()
        case _:
            pass


if __name__ == "__main__":
    main(sys.argv[1:])
