"""How much of the disk a run takes while its agent works.

The workspace is a Docker volume, which has no limit of its own, and it is the only place on a disk
that an agent can write to. So a container beside the agent's looks at it, every half minute and at
once if the computer's own disk fills quickly. It runs for as long as the agent does and is asked
through its stdin, so a look starts nothing, takes milliseconds and still works on a full disk. It
is a root that may read every file and change none, without a network, and it knows no secret.

First it asks the file system, which knows how much it holds. Only if that has grown by so much
that the workspace may be over a cap are the files counted, and no further than to the cap.

A look that fails or hangs decides nothing, and the agent's time limit does not wait for it.
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import subprocess
import threading
import time

from tryout import config
from tryout.sandbox import docker

_GLANCE_S = 1.0  # between two looks at the computer's own disk, which cost nothing
_ANSWER_S = 20.0
_END_S = 10.0
# For each line on stdin, one line: the bytes and the files on the workspace's disk, and those of
# the workspace if the disk holds more than the line says. A file with several names counts once.
_LOOK = r"""
max_bytes=$1 max_entries=$2
while read -r may_use may_have; do
    set -- $(df -B1 --output=used,iused . | tail -n 1)
    if [ "$1" -gt "$may_use" ] || [ "$2" -gt "$may_have" ]; then
        set -- "$@" $(find . -xdev -printf '%i %n %b\n' |
            awk -v bytes="$max_bytes" -v entries="$max_entries" '
                $2 > 1 && seen[$1]++ { next }
                { used += $3 * 512; if (++have > entries || used > bytes) exit }
                END { printf "%.0f %d", used, have }')
    fi
    echo "$@"
done
"""


class Watch:
    """Looks at one workspace from ``start`` to ``stop``. ``over`` is set once it is over a cap, and
    ``full`` once the computer's own disk is, whoever has filled it."""

    def __init__(self, volume: str, image: str, label: list[str]) -> None:
        self.over, self.full = threading.Event(), threading.Event()
        self.held: tuple[int, int] | None = None  # bytes and entries, when last counted
        self._argv = [
            "docker", "run", "--rm", "-i", "--log-driver", "none", *label, *docker.READS_ALL,
            "-v", f"{volume}:/workspace:ro", "-w", "/workspace", "--entrypoint", "/bin/sh", image,
            "-c", _LOOK, "_", str(config.MAX_WORKSPACE_BYTES), str(config.MAX_WORKSPACE_ENTRIES),
        ]  # fmt: skip
        self._box: subprocess.Popen[bytes] | None = None
        self._may = (0, 0)  # what the disk can hold before the files have to be counted
        self._ending = threading.Event()
        self._count_at_the_end = False
        self._thread = threading.Thread(target=self._work, name="disk watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, *, count: bool = False) -> None:
        """``count``: once more, whatever the file system says, before it ends. That is done too if
        the computer's disk has filled since the last look: it may be the agent's last act."""
        self._count_at_the_end = count
        self._ending.set()
        self._thread.join(timeout=2 * _ANSWER_S + 2 * _END_S)

    def _work(self) -> None:
        free, next_look = self._free(), 0.0
        try:
            while not self._ending.wait(_GLANCE_S):
                now_free = self._free()
                filled = free - now_free > config.MAX_WORKSPACE_BYTES
                if filled or time.monotonic() >= next_look:
                    self._look()
                    free, next_look = now_free, time.monotonic() + config.DISK_LOOK_S
            if self._count_at_the_end or free - self._free() > config.MAX_WORKSPACE_BYTES:
                self._may = (0, 0)
                self._look()
        finally:
            self._close()

    def _free(self) -> int:
        """The free space of the computer's own disk. Docker Desktop keeps its disk there, as a file
        that grows with what is in it."""
        try:
            free = shutil.disk_usage(config.CACHE).free
        except OSError:
            return 0
        if free < config.FULL_DISK_BYTES:
            self.full.set()
        return free

    def no_room(self) -> bool:
        """Whether the computer's own disk is full by now. The thread may be waiting for an answer
        of Docker for a long while, so whoever has to know at once asks here."""
        self._free()
        return self.full.is_set()

    def _look(self) -> None:
        said = self._ask()
        if said is None or len(said) == 2:
            return
        used, files, size, entries = said
        self.held = size, entries
        if size > config.MAX_WORKSPACE_BYTES or entries > config.MAX_WORKSPACE_ENTRIES:
            self.over.set()
        self._may = (
            used + config.MAX_WORKSPACE_BYTES - size,
            files + config.MAX_WORKSPACE_ENTRIES - entries,
        )

    def _ask(self) -> list[int] | None:
        """The container's answer. Without one, the next question goes to a new container."""
        try:
            if self._box is None:
                self._box = subprocess.Popen(
                    self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
                )  # fmt: skip
            ask, answer = self._box.stdin, self._box.stdout
            assert ask is not None and answer is not None
            ask.write(b"%d %d\n" % self._may)
            line, until = b"", time.monotonic() + _ANSWER_S
            while not line.endswith(b"\n"):
                left = max(until - time.monotonic(), 0)
                if not select.select([answer], [], [], left)[0]:
                    raise TimeoutError
                piece = os.read(answer.fileno(), 4096)
                if not piece:
                    raise EOFError
                line += piece
            said = [int(number) for number in line.split()]
            if len(said) not in (2, 4):
                raise ValueError
        except (OSError, EOFError, ValueError):
            self._close()
            return None
        return said

    def _close(self) -> None:
        """The container ends with its stdin and is removed then. One that doesn't end goes with
        all else of its run, by its label."""
        box, self._box = self._box, None
        if box is None:
            return
        assert box.stdin is not None and box.stdout is not None
        with contextlib.suppress(OSError):
            box.stdin.close()
        try:
            box.wait(timeout=_END_S)
        except subprocess.TimeoutExpired:
            box.kill()
            box.wait()
        box.stdout.close()
