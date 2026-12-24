"""A terminal inside the test's own process: a keyboard, a screen and what the shell gets."""

from __future__ import annotations

import os
import termios
import threading
from collections.abc import Iterator
from contextlib import contextmanager


class Terminal:
    """``fd`` is what a program has as its input. The test holds the other end: ``press`` is
    the keyboard, ``screen`` is what the terminal has shown."""

    def __init__(self) -> None:
        self._keys, self.fd = os.openpty()
        self._seen = bytearray()
        # Read all the time, so a program that shows too much fails a test and never hangs it.
        self._watch = threading.Thread(target=self._read, daemon=True)
        self._watch.start()

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self._keys, 4096)
            except OSError:  # Linux, once the program's end is closed
                return
            if not data:  # macOS, likewise
                return
            self._seen += data

    def press(self, data: bytes) -> None:
        os.write(self._keys, data)

    def shown(self) -> bytes:
        """What the terminal has shown so far."""
        return bytes(self._seen)

    def mode(self) -> list[object]:
        return list(termios.tcgetattr(self.fd))

    def echoes(self) -> bool:
        return bool(termios.tcgetattr(self.fd)[3] & termios.ECHO)

    def left(self) -> bytes:
        """What the next program on this terminal, the shell, would read."""
        mode = termios.tcgetattr(self.fd)
        mode[3] &= ~termios.ICANON
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 0, 2
        termios.tcsetattr(self.fd, termios.TCSANOW, mode)
        data = b""
        while more := os.read(self.fd, 4096):
            data += more
        return data

    def screen(self) -> bytes:
        """Everything shown. Closes the program's end, so nothing can still be on its way."""
        os.close(self.fd)
        self._watch.join(timeout=5)
        assert not self._watch.is_alive(), "the terminal is still open somewhere"
        os.close(self._keys)
        self._keys = self.fd = -1
        return bytes(self._seen)

    def close(self) -> None:
        if self.fd != -1:
            self.screen()


@contextmanager
def terminal() -> Iterator[Terminal]:
    term = Terminal()
    try:
        yield term
    finally:
        term.close()
