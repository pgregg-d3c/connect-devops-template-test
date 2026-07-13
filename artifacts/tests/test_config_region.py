"""Unit tests for region format and region-support validation.

Covers :func:`validate_region_format` and :func:`validate_region` from
``common.config``. These checks gate every AWS mutation: a malformed ``AWS_REGION``
halts the deployment (Req 8.5), and an enabled service whose supported-region list
excludes the configured region produces a fail-fast error that names the offending
service(s) and the region value (Req 9.1, 9.2, 9.3, 9.4).

Unsupported example regions are derived from the actual supported-region constants so
the test data stays correct if those constants change.

Validates: Requirements 8.5, 9.1, 9.2, 9.3, 9.4
"""

from __future__ import annotations

import pytest

from common.config import (
    KNOWLEDGE_BASE_SUPPORTED_REGIONS,
    WISDOM_SUPPORTED_REGIONS,
    ConfigError,
    TemplateConfig,
    validate_region,
    validate_region_format,
)

# A validly-formatted region supported by Wisdom but not by the Knowledge Base.
_KB_UNSUPPORTED_REGION = "af-south-1"
# A validly-formatted region supported by the Knowledge Base but not by Wisdom.
_WISDOM_UNSUPPORTED_REGION = "eu-west-1"
# A validly-formatted region supported by neither service.
_BOTH_UNSUPPORTED_REGION = "me-central-1"


def _make_config(
    *,
    region: str,
    enable_knowledge_base: bool = False,
    enable_wisdom_agent: bool = False,
) -> TemplateConfig:
    """Build a :class:`TemplateConfig` with the supplied region and service flags.

    Non-relevant fields are populated with valid placeholder values so the frozen
    dataclass constructs successfully; only ``region`` and the two service flags vary.

    Args:
        region: The ``AWS_REGION`` value under test.
        enable_knowledge_base: Whether the Knowledge Base service is enabled.
        enable_wisdom_agent: Whether the Wisdom Assistant service is enabled.

    Returns:
        A fully constructed :class:`TemplateConfig`.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region=region,
        account_id="",
        enable_lex_bot=False,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


def test_example_regions_are_consistent_with_constants() -> None:
    """Guard the derived example regions against the actual constants."""
    assert _KB_UNSUPPORTED_REGION not in KNOWLEDGE_BASE_SUPPORTED_REGIONS
    assert _KB_UNSUPPORTED_REGION in WISDOM_SUPPORTED_REGIONS
    assert _WISDOM_UNSUPPORTED_REGION not in WISDOM_SUPPORTED_REGIONS
    assert _WISDOM_UNSUPPORTED_REGION in KNOWLEDGE_BASE_SUPPORTED_REGIONS
    assert _BOTH_UNSUPPORTED_REGION not in KNOWLEDGE_BASE_SUPPORTED_REGIONS
    assert _BOTH_UNSUPPORTED_REGION not in WISDOM_SUPPORTED_REGIONS


# --- Region format validation (Requirement 8.5) ---------------------------------


@pytest.mark.parametrize(
    "region",
    [
        "US_EAST_1",
        "useast1",
        "",
        "us east 1",
        "us--",
        "US-EAST-1",
        "us_east_1",
        "-us-east-1",
        "us-east-1-",
    ],
)
def test_validate_region_format_rejects_malformed(region: str) -> None:
    """Malformed regions raise a ConfigError indicating the region is invalid (Req 8.5)."""
    with pytest.raises(ConfigError) as exc_info:
        validate_region_format(region)
    message = str(exc_info.value)
    assert "invalid" in message.lower()


@pytest.mark.parametrize(
    "region",
    ["us-east-1", "ap-southeast-2", "eu-west-3", "me-central-1", "af-south-1"],
)
def test_validate_region_format_accepts_valid(region: str) -> None:
    """Validly-formatted regions pass the format check (Req 8.5)."""
    assert validate_region_format(region) is None


def test_validate_region_rejects_malformed_even_with_no_services() -> None:
    """``validate_region`` halts on a malformed region before service checks (Req 8.5)."""
    config = _make_config(region="US_EAST_1")
    with pytest.raises(ConfigError) as exc_info:
        validate_region(config)
    assert "invalid" in str(exc_info.value).lower()


# --- Per-service region-support validation (Requirements 9.1-9.4) ----------------


def test_knowledge_base_unsupported_region_raises() -> None:
    """KB enabled in an unsupported region names the service and region (Req 9.1, 9.4)."""
    config = _make_config(
        region=_KB_UNSUPPORTED_REGION,
        enable_knowledge_base=True,
    )
    with pytest.raises(ConfigError) as exc_info:
        validate_region(config)
    message = str(exc_info.value)
    assert "ENABLE_KNOWLEDGE_BASE" in message
    assert _KB_UNSUPPORTED_REGION in message
    assert "ENABLE_WISDOM_AGENT" not in message


def test_wisdom_unsupported_region_raises() -> None:
    """Wisdom enabled in an unsupported region names the service and region (Req 9.2, 9.4)."""
    config = _make_config(
        region=_WISDOM_UNSUPPORTED_REGION,
        enable_wisdom_agent=True,
    )
    with pytest.raises(ConfigError) as exc_info:
        validate_region(config)
    message = str(exc_info.value)
    assert "ENABLE_WISDOM_AGENT" in message
    assert _WISDOM_UNSUPPORTED_REGION in message
    assert "ENABLE_KNOWLEDGE_BASE" not in message


def test_both_services_unsupported_region_names_both() -> None:
    """Both services excluded names both services and the region (Req 9.3, 9.4)."""
    config = _make_config(
        region=_BOTH_UNSUPPORTED_REGION,
        enable_knowledge_base=True,
        enable_wisdom_agent=True,
    )
    with pytest.raises(ConfigError) as exc_info:
        validate_region(config)
    message = str(exc_info.value)
    assert "ENABLE_KNOWLEDGE_BASE" in message
    assert "ENABLE_WISDOM_AGENT" in message
    assert _BOTH_UNSUPPORTED_REGION in message


def test_enabled_services_in_supported_region_pass() -> None:
    """Enabled services in a commonly-supported region pass (Req 9.1, 9.2, 9.3)."""
    config = _make_config(
        region="us-east-1",
        enable_knowledge_base=True,
        enable_wisdom_agent=True,
    )
    assert validate_region(config) is None


def test_only_offending_service_named_when_one_supported() -> None:
    """Only the service that excludes the region is named (Req 9.3, 9.4).

    With both services enabled in a region supported by Wisdom but not by the
    Knowledge Base, only ``ENABLE_KNOWLEDGE_BASE`` is reported as offending.
    """
    config = _make_config(
        region=_KB_UNSUPPORTED_REGION,
        enable_knowledge_base=True,
        enable_wisdom_agent=True,
    )
    with pytest.raises(ConfigError) as exc_info:
        validate_region(config)
    message = str(exc_info.value)
    assert "ENABLE_KNOWLEDGE_BASE" in message
    assert "ENABLE_WISDOM_AGENT" not in message


def test_no_services_enabled_any_valid_region_passes() -> None:
    """With no services enabled, any validly-formatted region passes (Req 9.1, 9.2)."""
    for region in (_BOTH_UNSUPPORTED_REGION, _KB_UNSUPPORTED_REGION, "us-east-1"):
        config = _make_config(region=region)
        assert validate_region(config) is None
