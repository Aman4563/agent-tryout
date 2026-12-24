"""Questions on the owner's terminal whose answers never show.

Echo is off from the first question until the command ends, so a value pasted too early or too
late does not show either. An answer is the whole paste, not only its first line, and whatever
was typed but never read is thrown away at the end. Otherwise the shell would read it next, run
it as a command and keep it in its history.
"""

from __future__ import annotations

import os
import sys
import termios
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

QUIET_S = 0.3  # a paste is over when nothing more arrives for this long
MAX_ANSWER = 64 << 10
_LFLAG, _CC = 3, 6  # where termios keeps the local flags and the control characters
_ECHO = termios.ECHO | termios.ECHONL

Ask = Callable[[str], list[str]]


class TerminalError(RuntimeError):
    """The terminal cannot take a hidden answer. Never quotes what was typed."""


def _apply(fd: int, mode: list[Any]) -> None:
    """Set ``mode`` and drop unread input. tcsetattr reports success if it made any one of the
    changes, so the mode is read back: an answer that would show is never asked for."""
    termios.tcsetattr(fd, termios.TCSAFLUSH, mode)
    if termios.tcgetattr(fd)[_LFLAG] & _ECHO:
        raise TerminalError("this terminal cannot hide what is typed")


@contextmanager
def hidden(fd: int, *, quiet: float = QUIET_S) -> Iterator[Ask]:
    """Yields ``ask(question)`` for the terminal ``fd``. It returns the answer's lines, trimmed
    and without the empty ones: more than one means that a paste held several. EOFError if the
    input was ended instead (Ctrl-D). The terminal's own mode is back however this is left."""
    try:
        before = termios.tcgetattr(fd)
    except termios.error:
        raise TerminalError("the input is not a terminal") from None
    # By line, so that Delete and Ctrl-U work; by byte only to take in the rest of a paste,
    # because a last line without a line break cannot be read by line.
    by_line: list[Any] = [*before[:_CC], list(before[_CC])]
    by_line[_LFLAG] &= ~_ECHO
    by_byte: list[Any] = [*by_line[:_CC], list(before[_CC])]
    by_byte[_LFLAG] &= ~termios.ICANON
    by_byte[_CC][termios.VMIN] = 0
    by_byte[_CC][termios.VTIME] = max(1, round(quiet * 10))

    def ask(question: str) -> list[str]:
        termios.tcflush(fd, termios.TCIFLUSH)  # nothing typed before it answers a question
        sys.stderr.write(question)
        sys.stderr.flush()
        data = os.read(fd, MAX_ANSWER)
        ended = not data
        if data:
            termios.tcsetattr(fd, termios.TCSANOW, by_byte)
            while len(data) < MAX_ANSWER and (more := os.read(fd, 4096)):
                data += more
            _apply(fd, by_line)
        sys.stderr.write("\n")
        sys.stderr.flush()
        if ended:
            raise EOFError
        lines = map(str.strip, data.decode("utf-8", "replace").splitlines())
        return [line for line in lines if line]

    try:
        _apply(fd, by_line)
        yield ask
    finally:
        termios.tcflush(fd, termios.TCIFLUSH)
        termios.tcsetattr(fd, termios.TCSAFLUSH, before)
