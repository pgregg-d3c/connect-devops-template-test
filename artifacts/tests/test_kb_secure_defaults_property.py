"""Property-based tests for secure S3 storage defaults of the Knowledge Base bucket.

Property 8: Secure defaults.
For every valid :class:`TemplateConfig`, after ``ensure_source_bucket`` runs against a
mocked AWS, the created Knowledge Base source bucket ALWAYS has encryption at rest,
all four Block Public Access settings enabled, a bucket policy denying non-TLS
transport, versioning enabled, and zero objects.

Validates: Requirements 4.3, 11.1, 11.4, 11.5, 11.6
"""

from __future__ import annotations

import json
from typing import Any

import boto3
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from moto import mock_aws

from common.config import TemplateConfig
from knowledge_base.deploy_knowledge_base import _load_template, ensure_source_bucket

_REGIONS: tuple[str, ...] = ("us-east-1", "us-west-2", "eu-west-1", "ap-southeast-1")


@pytest.fixture(autouse=True)
def _aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide dummy AWS credentials so moto never touches real AWS.

    Args:
        monkeypatch: Pytest monkeypatch fixture used to set environment variables.
    """
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@st.composite
def _s3_safe_label(draw: st.DrawFn) -> str:
    """Generate an S3-bucket-name-safe label.

    The label starts with a lowercase letter and continues with lowercase letters or
    digits, keeping the composed bucket name valid (no leading/trailing hyphen, no
    consecutive hyphens, lowercase only).

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A lowercase alphanumeric label between 1 and 12 characters long.
    """
    first = draw(st.sampled_from("abcdefghijklmnopqrstuvwxyz"))
    rest = draw(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyz0123456789",
            min_size=0,
            max_size=11,
        )
    )
    return f"{first}{rest}"


@st.composite
def _template_configs(draw: st.DrawFn) -> TemplateConfig:
    """Generate an arbitrary valid :class:`TemplateConfig` for the KB deployer.

    Varies ``client_code``, ``project_name``, ``stage`` (``dev``/``prod``), and
    ``region`` while keeping the derived bucket name a valid S3 bucket name.

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A frozen :class:`TemplateConfig` instance.
    """
    return TemplateConfig(
        client_code=draw(_s3_safe_label()),
        project_name=draw(_s3_safe_label()),
        stage=draw(st.sampled_from(("dev", "prod"))),
        region=draw(st.sampled_from(_REGIONS)),
        account_id="123456789012",
        enable_lex_bot=False,
        enable_knowledge_base=True,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn=(
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
        ),
        overrides={},
    )


def _has_secure_transport_deny(policy: dict[str, Any]) -> bool:
    """Return whether a bucket policy denies requests without TLS transport.

    Args:
        policy: The parsed S3 bucket policy document.

    Returns:
        ``True`` if a statement denies access when ``aws:SecureTransport`` is false.
    """
    for statement in policy.get("Statement", []):
        if statement.get("Effect") != "Deny":
            continue
        condition = statement.get("Condition", {})
        secure_transport = condition.get("Bool", {}).get("aws:SecureTransport")
        if str(secure_transport).lower() == "false":
            return True
    return False


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(config=_template_configs())
def test_source_bucket_has_secure_defaults(config: TemplateConfig) -> None:
    """The KB source bucket always ships with secure defaults (Property 8).

    Validates: Requirements 4.3, 11.1, 11.4, 11.5, 11.6
    """
    template = _load_template()

    with mock_aws():
        bucket = ensure_source_bucket(config, template)
        s3_client = boto3.client("s3", region_name=config.region)

        encryption = s3_client.get_bucket_encryption(Bucket=bucket)
        rules = encryption["ServerSideEncryptionConfiguration"]["Rules"]
        assert rules, "expected at least one server-side encryption rule (Req 11.1)"
        algorithms = {
            rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] for rule in rules
        }
        assert algorithms <= {"AES256", "aws:kms"}
        assert algorithms, "encryption at rest must be enabled (Req 11.1)"

        public_access = s3_client.get_public_access_block(Bucket=bucket)
        block = public_access["PublicAccessBlockConfiguration"]
        assert block["BlockPublicAcls"] is True
        assert block["IgnorePublicAcls"] is True
        assert block["BlockPublicPolicy"] is True
        assert block["RestrictPublicBuckets"] is True

        policy = json.loads(s3_client.get_bucket_policy(Bucket=bucket)["Policy"])
        assert _has_secure_transport_deny(policy), (
            "bucket policy must deny non-TLS transport (Req 11.5)"
        )

        versioning = s3_client.get_bucket_versioning(Bucket=bucket)
        assert versioning.get("Status") == "Enabled", "versioning must be enabled (Req 11.6)"

        listing = s3_client.list_objects_v2(Bucket=bucket)
        assert listing.get("KeyCount", 0) == 0, "source bucket must be empty (Req 4.3)"
        assert "Contents" not in listing, "source bucket must contain zero objects (Req 4.3)"
