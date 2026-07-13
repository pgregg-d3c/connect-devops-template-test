"""Unit tests for Bedrock Knowledge Base deployer idempotency.

Property 3: Idempotency.
Running the Knowledge Base deployer twice with identical configuration produces no
duplicate resources and no error; resolved identifiers are stable across runs. A first
run against an empty account creates each resource exactly once; a second consecutive
run against the resources created by the first reuses every identifier and creates
nothing new (updating in place when configuration differs).

Because moto's coverage for ``bedrock-agent`` and ``opensearchserverless`` (aoss) is
limited, the boto3 clients are replaced with small stateful fakes via
``common.aws.get_client``, the SSM lookups and the SigV4-signed aoss HTTP helper are
stubbed, and collection polling resolves immediately, so the tests are fast and
deterministic.

Validates: Requirements 4.1, 4.4, 12.1, 12.2, 12.3
"""

from __future__ import annotations

from typing import Any, Callable

import pytest
from botocore.exceptions import ClientError

from common.config import TemplateConfig
from knowledge_base import deploy_knowledge_base as dkb

_ROLE_ARN = "arn:aws:iam::123456789012:role/d3c-dev-connect-kb-role"
_CALLER_ARN = "arn:aws:iam::123456789012:role/deployer"


def _make_config() -> TemplateConfig:
    """Build a deterministic Knowledge-Base-enabled configuration.

    Returns:
        A frozen :class:`TemplateConfig` with prefix ``d3c-dev-connect``.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="123456789012",
        enable_lex_bot=False,
        enable_knowledge_base=True,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn=(
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
        ),
    )


class _FakePaginator:
    """Minimal paginator that yields pages from a producer callable."""

    def __init__(self, producer: Callable[..., list[dict[str, Any]]]) -> None:
        self._producer = producer

    def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Return the list of pages produced for the given arguments."""
        return self._producer(**kwargs)


class FakeBedrockAgentClient:
    """Stateful stand-in for a boto3 ``bedrock-agent`` client.

    Tracks Knowledge Bases and data sources by name and counts create/update calls so
    idempotency can be asserted across consecutive deploys.
    """

    def __init__(self) -> None:
        self.knowledge_bases: dict[str, str] = {}
        self.data_sources: dict[tuple[str, str], str] = {}
        self.create_kb_calls = 0
        self.update_kb_calls = 0
        self.create_ds_calls = 0
        self.update_ds_calls = 0
        self._counter = 0

    def _next_id(self, kind: str) -> str:
        self._counter += 1
        return f"{kind}-{self._counter:04d}"

    def get_paginator(self, operation: str) -> _FakePaginator:
        if operation == "list_knowledge_bases":
            return _FakePaginator(self._paginate_knowledge_bases)
        if operation == "list_data_sources":
            return _FakePaginator(self._paginate_data_sources)
        raise ValueError(f"unexpected paginator {operation!r}")

    def _paginate_knowledge_bases(self) -> list[dict[str, Any]]:
        summaries = [
            {"name": name, "knowledgeBaseId": kb_id}
            for name, kb_id in self.knowledge_bases.items()
        ]
        return [{"knowledgeBaseSummaries": summaries}]

    def _paginate_data_sources(self, knowledgeBaseId: str) -> list[dict[str, Any]]:
        summaries = [
            {"name": name, "dataSourceId": ds_id}
            for (kb_id, name), ds_id in self.data_sources.items()
            if kb_id == knowledgeBaseId
        ]
        return [{"dataSourceSummaries": summaries}]

    def create_knowledge_base(self, name: str, **_: Any) -> dict[str, Any]:
        self.create_kb_calls += 1
        kb_id = self._next_id("kb")
        self.knowledge_bases[name] = kb_id
        return {"knowledgeBase": {"knowledgeBaseId": kb_id}}

    def update_knowledge_base(self, knowledgeBaseId: str, name: str, **_: Any) -> dict[str, Any]:
        self.update_kb_calls += 1
        self.knowledge_bases[name] = knowledgeBaseId
        return {}

    def create_data_source(self, knowledgeBaseId: str, name: str, **_: Any) -> dict[str, Any]:
        self.create_ds_calls += 1
        ds_id = self._next_id("ds")
        self.data_sources[(knowledgeBaseId, name)] = ds_id
        return {"dataSource": {"dataSourceId": ds_id}}

    def update_data_source(
        self, knowledgeBaseId: str, dataSourceId: str, name: str, **_: Any
    ) -> dict[str, Any]:
        self.update_ds_calls += 1
        self.data_sources[(knowledgeBaseId, name)] = dataSourceId
        return {}


class FakeAossClient:
    """Stateful stand-in for a boto3 ``opensearchserverless`` client.

    Collections become ``ACTIVE`` immediately on creation so the deployer's polling
    loop returns without sleeping.
    """

    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.create_collection_calls = 0

    def create_security_policy(self, **_: Any) -> dict[str, Any]:
        return {}

    def create_access_policy(self, **_: Any) -> dict[str, Any]:
        return {}

    def batch_get_collection(self, names: list[str]) -> dict[str, Any]:
        details = [self.collections[name] for name in names if name in self.collections]
        return {"collectionDetails": details}

    def create_collection(self, name: str, type: str) -> dict[str, Any]:  # noqa: A002
        self.create_collection_calls += 1
        self.collections[name] = {
            "name": name,
            "status": "ACTIVE",
            "collectionEndpoint": f"https://{name}.us-east-1.aoss.amazonaws.com",
            "arn": f"arn:aws:aoss:us-east-1:123456789012:collection/{name}",
        }
        return {}

    def seed_active(self, name: str) -> None:
        """Pre-create an already-ACTIVE collection (simulates a prior run)."""
        self.collections[name] = {
            "name": name,
            "status": "ACTIVE",
            "collectionEndpoint": f"https://{name}.us-east-1.aoss.amazonaws.com",
            "arn": f"arn:aws:aoss:us-east-1:123456789012:collection/{name}",
        }


class FakeStsClient:
    """Stand-in for a boto3 ``sts`` client."""

    def get_caller_identity(self) -> dict[str, Any]:
        return {"Arn": _CALLER_ARN}


class FakeS3Client:
    """Stateful stand-in for a boto3 ``s3`` client tracking bucket creation."""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.buckets: set[str] = set(existing or set())
        self.create_bucket_calls = 0

    def head_bucket(self, Bucket: str) -> dict[str, Any]:
        if Bucket in self.buckets:
            return {}
        raise ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
            "HeadBucket",
        )

    def create_bucket(self, Bucket: str, **_: Any) -> dict[str, Any]:
        self.create_bucket_calls += 1
        self.buckets.add(Bucket)
        return {}

    def put_public_access_block(self, **_: Any) -> dict[str, Any]:
        return {}

    def put_bucket_encryption(self, **_: Any) -> dict[str, Any]:
        return {}

    def put_bucket_versioning(self, **_: Any) -> dict[str, Any]:
        return {}

    def put_bucket_policy(self, **_: Any) -> dict[str, Any]:
        return {}


class _Fakes:
    """Bundle of fake clients keyed by AWS service name."""

    def __init__(self, *, existing_buckets: set[str] | None = None) -> None:
        self.s3 = FakeS3Client(existing=existing_buckets)
        self.aoss = FakeAossClient()
        self.sts = FakeStsClient()
        self.agent = FakeBedrockAgentClient()

    def get_client(self, service: str, _config: TemplateConfig) -> Any:
        mapping = {
            "s3": self.s3,
            "opensearchserverless": self.aoss,
            "sts": self.sts,
            "bedrock-agent": self.agent,
        }
        return mapping[service]


def _install_fakes(monkeypatch: pytest.MonkeyPatch, fakes: _Fakes, *, index_exists: bool) -> None:
    """Patch the deployer's AWS seams to use the supplied fakes.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        fakes: The fake-client bundle.
        index_exists: Whether the SigV4 aoss HEAD probe reports the index as present.
    """
    monkeypatch.setattr(dkb, "get_client", fakes.get_client)

    def fake_get_ssm_parameter(_config: TemplateConfig, name: str) -> str | None:
        if name.endswith("/kb/service-role-arn"):
            return _ROLE_ARN
        return None

    monkeypatch.setattr(dkb, "get_ssm_parameter", fake_get_ssm_parameter)

    def fake_signed_request(_config: TemplateConfig, method: str, _url: str, _body: Any) -> int:
        if method == "HEAD":
            return 200 if index_exists else 404
        return 200

    monkeypatch.setattr(dkb, "_signed_aoss_request", fake_signed_request)


def test_first_deploy_creates_each_resource_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean first deploy creates the bucket, collection, KB, and data source once.

    Validates: Requirement 4.1.
    """
    config = _make_config()
    fakes = _Fakes()
    _install_fakes(monkeypatch, fakes, index_exists=False)

    result = dkb.deploy(config, {})

    assert fakes.s3.create_bucket_calls == 1
    assert fakes.aoss.create_collection_calls == 1
    assert fakes.agent.create_kb_calls == 1
    assert fakes.agent.update_kb_calls == 0
    assert fakes.agent.create_ds_calls == 1
    assert fakes.agent.update_ds_calls == 0
    assert result["knowledgeBaseId"]
    assert result["sourceBucket"] == "d3c-dev-connect-kb-source"


def test_deploy_returns_only_kb_and_bucket_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """``deploy`` returns exactly ``knowledgeBaseId`` and ``sourceBucket``.

    Validates: Requirement 4.1.
    """
    config = _make_config()
    fakes = _Fakes()
    _install_fakes(monkeypatch, fakes, index_exists=False)

    result = dkb.deploy(config, {})

    assert set(result.keys()) == {"knowledgeBaseId", "sourceBucket"}
    assert result["sourceBucket"].startswith(config.prefix + "-")


def test_second_deploy_creates_nothing_and_reuses_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second consecutive deploy creates zero resources and reuses every identifier.

    Validates: Requirements 4.4, 12.1, 12.2, 12.3.
    """
    config = _make_config()
    fakes = _Fakes()
    _install_fakes(monkeypatch, fakes, index_exists=False)

    first = dkb.deploy(config, {})

    monkeypatch.setattr(dkb, "_signed_aoss_request", lambda *_a, **_k: 200)

    second = dkb.deploy(config, {})

    assert second == first

    assert fakes.s3.create_bucket_calls == 1
    assert fakes.aoss.create_collection_calls == 1
    assert fakes.agent.create_kb_calls == 1
    assert fakes.agent.create_ds_calls == 1

    assert fakes.agent.update_kb_calls == 1
    assert fakes.agent.update_ds_calls == 1

    assert len(fakes.agent.knowledge_bases) == 1
    assert len(fakes.agent.data_sources) == 1


def test_ensure_source_bucket_reuses_existing_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    """An existing source bucket is reused without a second create.

    Validates: Requirements 4.4, 12.2.
    """
    config = _make_config()
    bucket = "d3c-dev-connect-kb-source"
    fakes = _Fakes(existing_buckets={bucket})
    _install_fakes(monkeypatch, fakes, index_exists=True)

    template = dkb._load_template()
    returned = dkb.ensure_source_bucket(config, template)

    assert returned == bucket
    assert returned.startswith(config.prefix + "-")
    assert fakes.s3.create_bucket_calls == 0


def test_ensure_knowledge_base_updates_in_place_retaining_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefix-named KB that already exists is updated in place, keeping its id.

    Validates: Requirement 12.3.
    """
    config = _make_config()
    fakes = _Fakes()
    _install_fakes(monkeypatch, fakes, index_exists=True)

    kb_name = "d3c-dev-connect-kb"
    existing_id = "kb-preexisting"
    fakes.agent.knowledge_bases[kb_name] = existing_id
    fakes.aoss.seed_active("d3c-dev-connect-kb-collection")

    template = dkb._load_template()
    resolved_id = dkb.ensure_knowledge_base(config, template, "d3c-dev-connect-kb-source")

    assert resolved_id == existing_id
    assert fakes.agent.create_kb_calls == 0
    assert fakes.agent.update_kb_calls == 1
