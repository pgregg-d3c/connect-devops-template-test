"""Property-based tests for strict boolean flag parsing.

Property 10: Boolean parsing.
Only ``true/1/yes/on`` (case-insensitive, surrounding whitespace ignored) parse as
``True``; every other value -- including ``None``, empty, and whitespace-only strings --
parses as ``False``. The parser is total: it is deterministic and never raises.

Validates: Requirements 7.1, 7.2, 7.3, 7.4
"""

from __future__ import annotations

import string

from hypothesis import assume, given
from hypothesis import strategies as st

from common.config import parse_bool

_TRUTHY_TOKENS: tuple[str, ...] = ("true", "1", "yes", "on")

_WHITESPACE = " \t\n\r\f\v"


def _randomize_case(token: str, flags: list[bool]) -> str:
    """Return ``token`` with each alphabetic character cased per ``flags``.

    Args:
        token: The base token whose letters are recased.
        flags: One boolean per character; ``True`` uppercases that character.

    Returns:
        The token with arbitrary letter casing applied.
    """
    return "".join(
        ch.upper() if flag else ch.lower() for ch, flag in zip(token, flags)
    )


@st.composite
def truthy_strings(draw: st.DrawFn) -> str:
    """Generate a truthy flag value: a truthy token in arbitrary case with whitespace.

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A string that, after trim + lowercase, equals one of the truthy tokens.
    """
    token = draw(st.sampled_from(_TRUTHY_TOKENS))
    case_flags = draw(st.lists(st.booleans(), min_size=len(token), max_size=len(token)))
    leading = draw(st.text(alphabet=_WHITESPACE, max_size=5))
    trailing = draw(st.text(alphabet=_WHITESPACE, max_size=5))
    return f"{leading}{_randomize_case(token, case_flags)}{trailing}"


def _is_truthy_after_normalization(value: str) -> bool:
    """Return whether ``value`` normalizes to a recognized truthy token."""
    return value.strip().lower() in _TRUTHY_TOKENS


@given(truthy_strings())
def test_truthy_tokens_parse_true(value: str) -> None:
    """Any cased/whitespaced truthy token parses as ``True`` (Req 7.1)."""
    assert parse_bool(value) is True


@given(st.text())
def test_non_truthy_text_parses_false(value: str) -> None:
    """Arbitrary text that is not a truthy token parses as ``False`` (Req 7.2, 7.3)."""
    assume(not _is_truthy_after_normalization(value))
    assert parse_bool(value) is False


@given(st.text(alphabet=_WHITESPACE, max_size=20))
def test_empty_and_whitespace_parse_false(value: str) -> None:
    """Empty and whitespace-only strings parse as ``False`` (Req 7.3)."""
    assert parse_bool(value) is False


def test_none_parses_false() -> None:
    """An unset flag (``None``) parses as ``False`` (Req 7.3)."""
    assert parse_bool(None) is False


@given(st.one_of(st.none(), st.text()))
def test_parse_bool_never_raises_and_returns_bool(value: str | None) -> None:
    """``parse_bool`` is total: it returns a ``bool`` for any input and never raises (Req 7.4)."""
    result = parse_bool(value)
    assert isinstance(result, bool)


@given(st.one_of(st.none(), st.text()))
def test_parse_bool_is_deterministic(value: str | None) -> None:
    """The same input always yields the same output (Req 7.4)."""
    assert parse_bool(value) == parse_bool(value)


@given(
    st.text(alphabet=string.printable, max_size=30),
    st.text(alphabet=_WHITESPACE, max_size=5),
    st.text(alphabet=_WHITESPACE, max_size=5),
)
def test_surrounding_whitespace_does_not_change_result(
    core: str, leading: str, trailing: str
) -> None:
    """Surrounding whitespace never changes the parsed result (Req 7.1, 7.2)."""
    assume(core == core.strip())
    assert parse_bool(f"{leading}{core}{trailing}") == parse_bool(core)
