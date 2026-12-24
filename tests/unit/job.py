"""A stand-in for the owner's shell. It runs the two hidden questions as a job of their own on the
terminal it is given, so that a key can stop the job as it would under a real shell. It prints each
answer's lines, then how the job ended and whether the terminal's mode is as it was. It reads the
mode itself: once it exits, the terminal is taken away. Touches no Keychain and no network."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import termios

from tryout.secrets.terminal import hidden

QUIET = 1.0  # seconds; long enough for a test to press a key while the rest of a paste is read


def _job() -> None:
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.setpgid(0, 0)
    os.tcsetpgrp(0, os.getpid())  # in front, as a shell puts the command it runs
    signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    with hidden(0, quiet=QUIET) as ask:
        for question in ("Account ID: ", "API token: "):
            print(json.dumps(ask(question)), flush=True)


def main() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    before = termios.tcgetattr(0)
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            _job()
            code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, os.WUNTRACED)
    if os.WIFSTOPPED(status):
        print(json.dumps({"stopped by": signal.Signals(os.WSTOPSIG(status)).name}), flush=True)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    else:
        put_back = termios.tcgetattr(0) == before
        ended = os.waitstatus_to_exitcode(status)
        print(json.dumps({"ended": ended, "mode put back": put_back}), flush=True)


if __name__ == "__main__":
    main()
