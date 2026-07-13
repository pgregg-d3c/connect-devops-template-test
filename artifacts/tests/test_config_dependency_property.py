"""Property-based tests for flag-dependency validation.

Property 5: Dependency validation.
``validate_dependencies`` raises :class:`ConfigError` if and only if ``ENABLE_LEX_BOT``
is truthy while ``ENABLE_WISDOM_AGENT`` is not truthy. Every other combination of the
four ``enable_*`` flags passes (returns ``None``). The check is pure: it performs no AWS
calls and therefore runs without any AWS mocking.

Validates: Requirements 6.1, 6.2, 6.4, 6.5
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.config import ConfigError, TemplateConfig, validate_dependencies


def _make_config(
    *,
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> TemplateConfig:
    """Build a valid :class:`TemplateConfig` with the supplied flag values.

    The non-flag fields are populated with valid placeholder values so that the frozen
    dataclass constructs successfully; only the four ``enable_*`` flags vary.

    Args:
        enable_lex_bot: Value for the Lex bot flag.
        enable_knowledge_base: Value for the Knowledge Base flag.
        enable_wisdom_agent: Value for the Wisdom agent flag.
        enable_contact_flows: Value for the contact flows flag.

    Returns:
        A fully constructed :class:`TemplateConfig`.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="",
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


@given(
    enable_lex_bot=st.booleans(),
    enable_knowledge_base=st.booleans(),
    enable_wisdom_agent=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_dependency_validation_matches_lex_without_wisdom(
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> None:
    """Validation rejects iff Lex is enabled without Wisdom (Req 6.1, 6.4, 6.5).

    For every combination where ``ENABLE_LEX_BOT`` is truthy AND ``ENABLE_WISDOM_AGENT``
    is not truthy, ``validate_dependencies`` raises :class:`ConfigError` whose message
    names both flags (Req 6.1). For every other combination -- including all-false,
    Lex+Wisdom both true, and Knowledge-Base-only -- it returns ``None`` without raising
    (Req 6.4, 6.5).
    """
    config = _make_config(
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
    )

    if enable_lex_bot and not enable_wisdom_agent:
        with pytest.raises(ConfigError) as exc_info:
            validate_dependencies(config)
        message = str(exc_info.value)
        assert "ENABLE_LEX_BOT" in message
        assert "ENABLE_WISDOM_AGENT" in message
    else:
        assert validate_dependencies(config) is None


@given(
    enable_knowledge_base=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_lex_with_wisdom_always_passes(
    enable_knowledge_base: bool,
    enable_contact_flows: bool,
) -> None:
    """Lex enabled together with Wisdom always passes validation (Req 6.4)."""
    config = _make_config(
        enable_lex_bot=True,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=True,
        enable_contact_flows=enable_contact_flows,
    )
    assert validate_dependencies(config) is None


@given(
    enable_knowledge_base=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_lex_disabled_always_passes(
    enable_knowledge_base: bool,
    enable_contact_flows: bool,
) -> None:
    """Any combination with Lex disabled passes regardless of Wisdom (Req 6.5)."""
    for enable_wisdom_agent in (False, True):
        config = _make_config(
            enable_lex_bot=False,
            enable_knowledge_base=enable_knowledge_base,
            enable_wisdom_agent=enable_wisdom_agent,
            enable_contact_flows=enable_contact_flows,
        )
        assert validate_dependencies(config) is None


def test_all_false_passes() -> None:
    """All flags false passes validation (Req 6.5)."""
    config = _make_config(
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
    )
    assert validate_dependencies(config) is None


def test_lex_without_wisdom_message_states_requirement() -> None:
    """The rejection message states that Lex requires Wisdom (Req 6.1)."""
    config = _make_config(
        enable_lex_bot=True,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
    )
    with pytest.raises(ConfigError) as exc_info:
        validate_dependencies(config)
    message = str(exc_info.value)
    assert "ENABLE_LEX_BOT" in message
    assert "ENABLE_WISDOM_AGENT" in message
    assert "requires" in message.lower()
