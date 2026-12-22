from collections.abc import Callable
from functools import partial

import pytest

from tests.unit.hostile import SHORT_QUOTES, calls
from tryout.mine.markdown import MAX_REREAD, TooComplexError, code_blocks, read

Parse = Callable[[str], object]


def _read(text: str) -> object:
    return read(text, lambda name: False)


def _refused(parse: Parse, text: str) -> None:
    with pytest.raises(TooComplexError):
        parse(text)


@pytest.mark.parametrize("parse", [code_blocks, _read])
@pytest.mark.parametrize("unit", SHORT_QUOTES.values(), ids=SHORT_QUOTES)
def test_quotes_that_end_early_do_not_make_reading_quadratic(unit: str, parse: Parse) -> None:
    # Both sizes are over the limit; without one, twice the text takes four times the calls.
    small, large = (
        calls(partial(_refused, parse, unit * (size // len(unit)))) for size in (8_000, 16_000)
    )
    assert large < 2.5 * small


@pytest.mark.parametrize("parse", [code_blocks, _read])
def test_what_quotes_read_again_is_counted_in_lines(parse: Parse) -> None:
    # The quote is one line, and the parser looks at ``more`` lines after it.
    parse("> # a\n" + "x\n" * MAX_REREAD)
    parse(("> # a\n" + "x\n" * 10 + "\n") * (MAX_REREAD // 10))
    with pytest.raises(TooComplexError):
        parse("> # a\n" + "x\n" * (MAX_REREAD + 1))
    with pytest.raises(TooComplexError):
        parse(("> # a\n" + "x\n" * 10 + "\n") * (MAX_REREAD // 10 + 1))


def test_plain_long_quotes_read_nothing_again() -> None:
    lines = MAX_REREAD * 2
    code_blocks("> a\n" * lines)
    code_blocks("> a\nb\n" * lines)
    code_blocks("> # a\n\nb\n" * lines)
    code_blocks("- > a\n" * lines)
