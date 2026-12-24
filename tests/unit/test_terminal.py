"""Hidden questions, asked on a terminal the test holds the other end of."""

from __future__ import annotations

import io
import os
import sys
import termios
from collections.abc import Callable, Iterator

import pytest

from tests.unit.ptys import Terminal, terminal
from tryout.secrets.terminal import TerminalError, hidden

VALUE = b"not-a-real-secret-0123456789"
QUIET = 0.2  # seconds; long enough for bytes that are already on their way


@pytest.fixture
def term() -> Iterator[Terminal]:
    with terminal() as t:
        yield t


class Prompts(io.StringIO):
    """Stands for the screen the questions are written to, and presses keys once a question
    is there, which is when a person would."""

    def __init__(self, on_question: Callable[[str], None]) -> None:
        super().__init__()
        self._on_question = on_question

    def write(self, text: str) -> int:
        size = super().write(text)
        if text.strip():
            self._on_question(text)
        return size


@pytest.fixture
def answer(term: Terminal, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Prompts]:
    def prepare(*answers: bytes) -> Prompts:
        queue = list(answers)
        prompts = Prompts(lambda question: term.press(queue.pop(0)))
        monkeypatch.setattr(sys, "stderr", prompts)
        return prompts

    return prepare


def test_an_answer_is_returned_and_never_shown(
    term: Terminal, answer: Callable[..., Prompts]
) -> None:
    prompts = answer(b"  " + VALUE + b" \n")
    with hidden(term.fd, quiet=QUIET) as ask:
        assert ask("Value: ") == [VALUE.decode()]
    assert prompts.getvalue() == "Value: \n"
    assert term.left() == b""
    assert term.screen() == b""


def test_every_line_of_a_paste_is_taken_in(term: Terminal, answer: Callable[..., Prompts]) -> None:
    # The last line has no line break: a shell would show it, and run it at the next Enter.
    answer(b"\n\n one \r\ntwo\nthree-without-a-line-break")
    with hidden(term.fd, quiet=QUIET) as ask:
        assert ask("Value: ") == ["one", "two", "three-without-a-line-break"]
    assert term.left() == b""


def test_an_empty_answer_has_no_lines(term: Terminal, answer: Callable[..., Prompts]) -> None:
    answer(b"  \n")
    with hidden(term.fd, quiet=QUIET) as ask:
        assert ask("Value: ") == []


def test_line_editing_still_works(term: Terminal, answer: Callable[..., Prompts]) -> None:
    answer(b"wrong\x15right?\x7f\n")  # Ctrl-U clears the line, Delete takes one character
    with hidden(term.fd, quiet=QUIET) as ask:
        assert ask("Value: ") == ["right"]


def test_keys_pressed_before_a_question_do_not_answer_it(
    term: Terminal, answer: Callable[..., Prompts]
) -> None:
    answer(b"second\n")
    with hidden(term.fd, quiet=QUIET) as ask:
        term.press(b"yes\n")
        assert ask("Sure? ") == ["second"]


def test_what_comes_after_the_last_answer_is_hidden_and_never_reaches_the_shell(
    term: Terminal, answer: Callable[..., Prompts]
) -> None:
    answer(b"first\n")
    with hidden(term.fd, quiet=QUIET) as ask:
        ask("Value: ")
        term.press(VALUE + b"\n" + VALUE)
    assert term.left() == b""
    assert VALUE not in term.screen()


@pytest.mark.parametrize("stop", [None, RuntimeError, KeyboardInterrupt, SystemExit])
def test_the_terminal_is_put_back_however_it_ends(
    term: Terminal, stop: type[BaseException] | None
) -> None:
    before = term.mode()
    assert term.echoes()
    try:
        with hidden(term.fd, quiet=QUIET):
            assert not term.echoes()
            if stop is not None:
                raise stop
    except (RuntimeError, KeyboardInterrupt, SystemExit):
        pass
    assert term.mode() == before


def test_ctrl_c_while_waiting_puts_the_terminal_back(
    term: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = term.mode()
    real_read = os.read

    def interrupted(fd: int, size: int) -> bytes:
        if fd == term.fd:
            raise KeyboardInterrupt
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", interrupted)
    with pytest.raises(KeyboardInterrupt), hidden(term.fd, quiet=QUIET) as ask:
        ask("Value: ")
    assert term.mode() == before


def test_the_end_of_input_is_not_an_empty_answer(
    term: Terminal, answer: Callable[..., Prompts]
) -> None:
    answer(b"\x04")  # Ctrl-D
    before = term.mode()
    with pytest.raises(EOFError), hidden(term.fd, quiet=QUIET) as ask:
        ask("Value: ")
    assert term.mode() == before


def test_a_pipe_is_refused_unread() -> None:
    reader, writer = os.pipe()
    try:
        os.write(writer, VALUE)
        with pytest.raises(TerminalError, match="not a terminal"), hidden(reader):
            pytest.fail("a pipe was taken for a terminal")
        assert os.read(reader, 4096) == VALUE
    finally:
        os.close(reader)
        os.close(writer)


def test_a_terminal_that_keeps_showing_input_is_refused(
    term: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    # tcsetattr reports success if it could make any one of the changes asked for.
    monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, mode: None)
    with pytest.raises(TerminalError, match="cannot hide"), hidden(term.fd):
        pytest.fail("asked although the answer would show")
