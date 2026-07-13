"""Property-based tests for single-region consistency.

Property 6: Single-region consistency.
The single ``AWS_REGION`` value is applied identically across layers. Every boto3 client
the artifact layer creates through :func:`common.aws.get_client` is bound to
``config.region``, and an ``AWS_REGION`` override is applied without altering any other
configuration value. No client ever resolves a region that differs from
``config.region`` -- it never falls back to a default or ``None``.

These tests patch ``common.aws.boto3`` with an in-memory recorder so no AWS call is made;
every recorded ``client(...)`` invocation is asserted against ``config.region`` for
arbitrary valid regions and arbitrary service names.

Validates: Requirements 8.1, 8.4, 8.6
"""

from __future__ import annotations

import dataclasses
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from common import aws
from common.config import TemplateConfig, validate_region_format

# Services the artifact deployers actually request clients for (see the deploy_* modules).
_SERVICES: tuple[str, ...] = (
    "s3",
    "ssm",
    "connect",
    "qconnect",
    "lexv2-models",
    "bedrock-agent",
    "opensearchserverless",
    "sts",
)

# A representative set of real, validly-formatted AWS regions.
_KNOWN_REGIONS: tuple[str, ...] = (
    "us-east-1",
    "us-east-2",
    "us-west-1",
    "us-west-2",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
    "eu-central-1",
    "ap-southeast-1",
    "ap-southeast-2",
    "ap-northeast-1",
    "ca-central-1",
    "af-south-1",
    "me-central-1",
    "sa-east-1",
)

_LOWER_ALNUM = "abcdefghijklmnopqrstuvwxyz0123456789"


@st.composite
def generated_regions(draw: st.DrawFn) -> str:
    """Generate an arbitrary string matching the AWS region format.

    The AWS region format accepted by the loader is one or more lowercase alphanumeric
    segments joined by single hyphens (for example ``us-east-1``). Regions are assembled
    compositionally from 2-4 such segments, which is far cheaper to generate than an
    equivalent ``st.from_regex`` strategy.

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A string that matches the AWS region format.
    """
    segment = st.text(alphabet=_LOWER_ALNUM, min_size=1, max_size=10)
    segments = draw(st.lists(segment, min_size=2, max_size=4))
    return "-".join(segments)


# Any region drawn either from the known set or freshly generated to the AWS format.
regions = st.one_of(
    st.sampled_from(_KNOWN_REGIONS),
    generated_regions(),
)

services = st.sampled_from(_SERVICES)


class _RecordingBoto3:
    """Stand-in for the ``boto3`` module that records every ``client`` invocation.

    Attributes:
        calls: A list of ``(service, region_name)`` tuples captured per ``client`` call.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def client(self, service: str, region_name: str | None = None, **kwargs: Any) -> Any:
        """Record the requested service and region, returning a sentinel client.

        Args:
            service: The AWS service name requested.
            region_name: The region the client was bound to, if any.
            **kwargs: Additional keyword arguments (ignored).

        Returns:
            A sentinel string identifying the requested service and region.
        """
        self.calls.append((service, region_name))
        return f"client::{service}::{region_name}"


def _make_config(region: str) -> TemplateConfig:
    """Build a deterministic configuration bound to ``region``.

    Args:
        region: The AWS region to bind into the configuration.

    Returns:
        A frozen :class:`TemplateConfig` with prefix ``d3c-dev-connect``.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region=region,
        account_id="123456789012",
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
    )


@given(region=regions, service=services)
def test_generated_regions_are_valid_format(region: str, service: str) -> None:
    """Every generated region is itself a valid AWS region (guards the generators).

    A region that did not match the AWS format would make the binding assertions
    vacuous, so this anchors the input space the other properties rely on.

    Validates: Requirements 8.1
    """
    assert validate_region_format(region) is None
    assert service in _SERVICES


@given(region=regions, service=services)
def test_get_client_binds_to_configured_region(region: str, service: str) -> None:
    """``get_client`` binds every client to ``config.region`` for any service/region.

    No client is ever created with a region different from ``config.region`` and the
    region is never ``None`` (no silent fallback to an ambient/default region).

    Validates: Requirements 8.1, 8.6
    """
    config = _make_config(region)
    recorder = _RecordingBoto3()
    original = aws.boto3
    aws.boto3 = recorder  # type: ignore[assignment]
    try:
        client = aws.get_client(service, config)
    finally:
        aws.boto3 = original  # type: ignore[assignment]

    assert recorder.calls == [(service, config.region)]
    recorded_region = recorder.calls[0][1]
    assert recorded_region == config.region
    assert recorded_region is not None
    assert client == f"client::{service}::{config.region}"


@given(region=regions)
def test_all_services_resolve_the_same_single_region(region: str) -> None:
    """Clients for every artifact-layer service share one region: ``config.region``.

    This is the cross-layer consistency guarantee: the single ``AWS_REGION`` value is
    applied identically to every client the layer creates, so no two clients diverge.

    Validates: Requirements 8.1, 8.6
    """
    config = _make_config(region)
    recorder = _RecordingBoto3()
    original = aws.boto3
    aws.boto3 = recorder  # type: ignore[assignment]
    try:
        for service in _SERVICES:
            aws.get_client(service, config)
    finally:
        aws.boto3 = original  # type: ignore[assignment]

    assert [svc for svc, _ in recorder.calls] == list(_SERVICES)
    bound_regions = {region_name for _, region_name in recorder.calls}
    assert bound_regions == {config.region}


@given(base_region=regions, override_region=regions, service=services)
def test_region_override_changes_only_region(
    base_region: str, override_region: str, service: str
) -> None:
    """An ``AWS_REGION`` override is applied to clients without altering other config.

    Constructing a configuration that differs only in ``region`` must (a) leave every
    other field identical and (b) cause ``get_client`` to bind to exactly the overridden
    region -- the override is applied with full fidelity and no side effects.

    Validates: Requirements 8.4
    """
    base_config = _make_config(base_region)
    overridden_config = dataclasses.replace(base_config, region=override_region)

    # Only the region field changed; everything else (prefix included) is untouched.
    assert overridden_config.region == override_region
    assert overridden_config.prefix == base_config.prefix
    base_other = {k: v for k, v in dataclasses.asdict(base_config).items() if k != "region"}
    over_other = {
        k: v for k, v in dataclasses.asdict(overridden_config).items() if k != "region"
    }
    assert base_other == over_other

    recorder = _RecordingBoto3()
    original = aws.boto3
    aws.boto3 = recorder  # type: ignore[assignment]
    try:
        aws.get_client(service, overridden_config)
    finally:
        aws.boto3 = original  # type: ignore[assignment]

    assert recorder.calls == [(service, override_region)]
