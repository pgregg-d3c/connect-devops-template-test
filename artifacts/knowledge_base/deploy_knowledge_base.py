"""Idempotent deployer for the conditional Bedrock Knowledge Base artifact.

This module provisions, by prefix-based name, exactly one Bedrock Knowledge Base
and exactly one dedicated S3 source bucket. The bucket is created empty with secure
defaults (encryption at rest, all four Block Public Access settings, a TLS-only
bucket policy, and versioning). The Knowledge Base is backed by an Amazon OpenSearch
Serverless vector collection whose index uses the embedding model named by
``BEDROCK_EMBEDDING_MODEL_ARN``.

All operations are idempotent: existing resources matched by their prefix-based name
are reused and updated in place, retaining their identifiers. No object is ever
written to the source bucket, so it always starts (and stays, for this deployer)
empty.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError

try:
    from common.aws import get_client, get_ssm_parameter
    from common.config import ConfigError, TemplateConfig
    from common.naming import resource_name
except ImportError:  # pragma: no cover - support running as a standalone script
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from common.aws import get_client, get_ssm_parameter
    from common.config import ConfigError, TemplateConfig
    from common.naming import resource_name

_LOGGER = logging.getLogger(__name__)

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "bedrock-kb.json"

_VECTOR_FIELD = "bedrock-knowledge-base-default-vector"
_TEXT_FIELD = "AMAZON_BEDROCK_TEXT_CHUNK"
_METADATA_FIELD = "AMAZON_BEDROCK_METADATA"

_DEFAULT_EMBEDDING_DIMENSION = 1024
_EMBEDDING_DIMENSIONS: dict[str, int] = {
    "titan-embed-text-v2": 1024,
    "titan-embed-text-v1": 1536,
    "cohere.embed": 1024,
}

_COLLECTION_ACTIVE_TIMEOUT_SECONDS = 600
_COLLECTION_POLL_SECONDS = 10

# A freshly created OpenSearch Serverless vector index is not immediately queryable.
# Bedrock validates the index synchronously during CreateKnowledgeBase and raises a
# ValidationException ("no such index") until the index propagates across the collection,
# so that call is retried with a bounded backoff.
_KB_CREATE_RETRY_TIMEOUT_SECONDS = 300
_KB_CREATE_RETRY_DELAY_SECONDS = 15


def _load_template(template_path: Path | None = None) -> dict[str, Any]:
    """Load the Knowledge Base template JSON from disk.

    Args:
        template_path: Optional override path. Defaults to the packaged
            ``templates/bedrock-kb.json``.

    Returns:
        The parsed template as a mutable dictionary.
    """
    path = template_path or _TEMPLATE_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_placeholders(value: Any, config: TemplateConfig) -> Any:
    """Recursively substitute ``${...}`` placeholders in a template value.

    Supported placeholders are ``${PREFIX}`` (the resource-name prefix) and
    ``${BEDROCK_EMBEDDING_MODEL_ARN}`` (the configured embedding model ARN).

    Args:
        value: A template fragment (string, mapping, sequence, or scalar).
        config: The validated deployment configuration.

    Returns:
        The fragment with all supported placeholders replaced.
    """
    if isinstance(value, str):
        return value.replace("${PREFIX}", config.prefix).replace(
            "${BEDROCK_EMBEDDING_MODEL_ARN}", config.bedrock_embedding_model_arn
        )
    if isinstance(value, dict):
        return {key: _resolve_placeholders(item, config) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_placeholders(item, config) for item in value]
    return value


def _embedding_dimension(embedding_model_arn: str) -> int:
    """Resolve the vector dimension for a Bedrock embedding model.

    Args:
        embedding_model_arn: The embedding model ARN from configuration.

    Returns:
        The number of dimensions the model emits, defaulting to 1024 when the
        model is not explicitly recognized.
    """
    for marker, dimension in _EMBEDDING_DIMENSIONS.items():
        if marker in embedding_model_arn:
            return dimension
    return _DEFAULT_EMBEDDING_DIMENSION


def _bucket_exists(s3_client: Any, bucket: str) -> bool:
    """Return whether the named S3 bucket already exists and is owned by the caller.

    Args:
        s3_client: A boto3 S3 client.
        bucket: The bucket name to probe.

    Returns:
        ``True`` if the bucket exists and is accessible, ``False`` if it does not exist.

    Raises:
        ClientError: If the bucket exists but is owned by another account or access
            is otherwise denied.
    """
    try:
        s3_client.head_bucket(Bucket=bucket)
        return True
    except ClientError as error:
        status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
        if status == 404 or error.response.get("Error", {}).get("Code") in {"404", "NoSuchBucket"}:
            return False
        raise


def _tls_only_bucket_policy(bucket: str) -> dict[str, Any]:
    """Build a bucket policy that denies every non-TLS request.

    Args:
        bucket: The bucket name to scope the policy to.

    Returns:
        A bucket policy document denying any request made without HTTPS transport.
    """
    bucket_arn = f"arn:aws:s3:::{bucket}"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "DenyInsecureTransport",
                "Effect": "Deny",
                "Principal": "*",
                "Action": "s3:*",
                "Resource": [bucket_arn, f"{bucket_arn}/*"],
                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
            }
        ],
    }


def _encryption_configuration(kms_key_arn: str | None) -> dict[str, Any]:
    """Build a server-side encryption configuration for the source bucket.

    Uses the provided KMS key when available; otherwise falls back to S3-managed
    (SSE-S3) encryption so that encryption at rest is always enforced.

    Args:
        kms_key_arn: The KMS key ARN to use, or ``None`` for S3-managed encryption.

    Returns:
        A ``ServerSideEncryptionConfiguration`` document.
    """
    if kms_key_arn:
        rule = {
            "ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms",
                "KMSMasterKeyID": kms_key_arn,
            },
            "BucketKeyEnabled": True,
        }
    else:
        rule = {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
    return {"Rules": [rule]}


def ensure_source_bucket(config: TemplateConfig, template: dict[str, Any]) -> str:
    """Create the empty, secure S3 source bucket if absent.

    The bucket is created (when missing) and then converged to secure defaults on
    every run: encryption at rest (KMS when the Connect KMS key is published to SSM,
    otherwise S3-managed), all four Block Public Access settings, a TLS-only bucket
    policy, and versioning. No object is ever uploaded, so the bucket contains zero
    objects.

    Args:
        config: The validated deployment configuration.
        template: The resolved Knowledge Base template.

    Returns:
        The name of the source bucket.
    """
    resolved = _resolve_placeholders(template, config)
    bucket = resolved.get("sourceBucketName") or resource_name(config, "kb-source")

    s3_client = get_client("s3", config)

    if not _bucket_exists(s3_client, bucket):
        params: dict[str, Any] = {"Bucket": bucket}
        if config.region != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": config.region}
        s3_client.create_bucket(**params)
        _LOGGER.info("Created Knowledge Base source bucket %s", bucket)
    else:
        _LOGGER.info("Reusing existing Knowledge Base source bucket %s", bucket)

    s3_client.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )

    kms_key_arn = get_ssm_parameter(config, f"/{config.prefix}/connect/kms-key-arn")
    s3_client.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration=_encryption_configuration(kms_key_arn),
    )

    s3_client.put_bucket_versioning(
        Bucket=bucket,
        VersioningConfiguration={"Status": "Enabled"},
    )

    s3_client.put_bucket_policy(
        Bucket=bucket,
        Policy=json.dumps(_tls_only_bucket_policy(bucket)),
    )

    return bucket


def _ignore_conflict(error: ClientError) -> bool:
    """Return whether a ClientError represents an already-exists conflict.

    Args:
        error: The raised boto3 client error.

    Returns:
        ``True`` if the error indicates the resource already exists.
    """
    code = error.response.get("Error", {}).get("Code", "")
    return code in {"ConflictException", "ResourceAlreadyExistsException", "ValidationException"}


def _ensure_collection_policies(aoss_client: Any, collection: str, principals: list[str]) -> None:
    """Create the encryption, network, and data-access policies for a collection.

    Each policy creation tolerates an already-exists conflict so the operation is
    idempotent across repeated runs.

    Args:
        aoss_client: A boto3 ``opensearchserverless`` client.
        collection: The vector collection name.
        principals: IAM principal ARNs granted data-plane access.
    """
    policy_name = collection[:32]
    resource = [f"collection/{collection}"]
    index_resource = [f"index/{collection}/*"]

    encryption_policy = {
        "Rules": [{"ResourceType": "collection", "Resource": resource}],
        "AWSOwnedKey": True,
    }
    network_policy = [
        {
            "Rules": [
                {"ResourceType": "collection", "Resource": resource},
                {"ResourceType": "dashboard", "Resource": resource},
            ],
            "AllowFromPublic": True,
        }
    ]
    access_policy = [
        {
            "Rules": [
                {
                    "ResourceType": "collection",
                    "Resource": resource,
                    "Permission": ["aoss:*"],
                },
                {
                    "ResourceType": "index",
                    "Resource": index_resource,
                    "Permission": ["aoss:*"],
                },
            ],
            "Principal": principals,
        }
    ]

    for create_kwargs in (
        {"name": policy_name, "type": "encryption", "policy": json.dumps(encryption_policy)},
        {"name": policy_name, "type": "network", "policy": json.dumps(network_policy)},
    ):
        try:
            aoss_client.create_security_policy(**create_kwargs)
        except ClientError as error:
            if not _ignore_conflict(error):
                raise

    try:
        aoss_client.create_access_policy(
            name=policy_name, type="data", policy=json.dumps(access_policy)
        )
    except ClientError as error:
        if not _ignore_conflict(error):
            raise


def _ensure_vector_collection(config: TemplateConfig, collection: str, role_arn: str) -> str:
    """Create-or-reuse the OpenSearch Serverless vector collection.

    Args:
        config: The validated deployment configuration.
        collection: The vector collection name.
        role_arn: The Knowledge Base service role ARN granted data access.

    Returns:
        The collection endpoint host (without scheme) used to manage the index.

    Raises:
        ConfigError: If the collection does not reach an ``ACTIVE`` state in time.
    """
    aoss_client = get_client("opensearchserverless", config)
    sts_client = get_client("sts", config)

    caller_arn = sts_client.get_caller_identity()["Arn"]
    principals = sorted({caller_arn, role_arn})
    _ensure_collection_policies(aoss_client, collection, principals)

    existing = aoss_client.batch_get_collection(names=[collection]).get("collectionDetails", [])
    if not existing:
        try:
            aoss_client.create_collection(name=collection, type="VECTORSEARCH")
            _LOGGER.info("Created vector collection %s", collection)
        except ClientError as error:
            if not _ignore_conflict(error):
                raise

    deadline = time.monotonic() + _COLLECTION_ACTIVE_TIMEOUT_SECONDS
    while True:
        details = aoss_client.batch_get_collection(names=[collection]).get("collectionDetails", [])
        if details and details[0].get("status") == "ACTIVE":
            endpoint = details[0]["collectionEndpoint"]
            return endpoint.replace("https://", "")
        if time.monotonic() >= deadline:
            raise ConfigError(
                f"Vector collection {collection!r} did not become ACTIVE within "
                f"{_COLLECTION_ACTIVE_TIMEOUT_SECONDS} seconds."
            )
        time.sleep(_COLLECTION_POLL_SECONDS)


def _index_definition(dimension: int) -> dict[str, Any]:
    """Build the OpenSearch index definition for a Bedrock vector store.

    Args:
        dimension: The embedding vector dimension.

    Returns:
        The index settings/mappings body.
    """
    return {
        "settings": {"index": {"knn": True}},
        "mappings": {
            "properties": {
                _VECTOR_FIELD: {
                    "type": "knn_vector",
                    "dimension": dimension,
                    "method": {"name": "hnsw", "engine": "faiss", "spaceType": "l2"},
                },
                _TEXT_FIELD: {"type": "text"},
                _METADATA_FIELD: {"type": "text", "index": False},
            }
        },
    }


def _signed_aoss_request(config: TemplateConfig, method: str, url: str, body: Any | None) -> int:
    """Issue a SigV4-signed request to an OpenSearch Serverless collection endpoint.

    Args:
        config: The validated deployment configuration (supplies the region).
        method: The HTTP method.
        url: The fully-qualified request URL.
        body: An optional JSON-serializable request body.

    Returns:
        The HTTP status code of the response.
    """
    data = json.dumps(body).encode("utf-8") if body is not None else None
    session = boto3.Session(region_name=config.region)
    credentials = session.get_credentials().get_frozen_credentials()
    aws_request = AWSRequest(
        method=method, url=url, data=data, headers={"Content-Type": "application/json"}
    )
    SigV4Auth(credentials, "aoss", config.region).add_auth(aws_request)
    prepared = aws_request.prepare()

    request = urllib.request.Request(
        prepared.url, data=data, method=method, headers=dict(prepared.headers)
    )
    try:
        with urllib.request.urlopen(request) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def _ensure_vector_index(config: TemplateConfig, endpoint: str, index: str, dimension: int) -> None:
    """Create the vector index on the collection if it does not already exist.

    Args:
        config: The validated deployment configuration.
        endpoint: The collection endpoint host (without scheme).
        index: The vector index name.
        dimension: The embedding vector dimension.
    """
    index_url = f"https://{endpoint}/{index}"
    if _signed_aoss_request(config, "HEAD", index_url, None) == 200:
        _LOGGER.info("Reusing existing vector index %s", index)
        return
    _signed_aoss_request(config, "PUT", index_url, _index_definition(dimension))
    _LOGGER.info("Created vector index %s", index)


def _is_index_not_ready(error: ClientError) -> bool:
    """Return whether a CreateKnowledgeBase error is the transient AOSS index-propagation case.

    Args:
        error: The ``ClientError`` raised by ``bedrock-agent`` CreateKnowledgeBase.

    Returns:
        ``True`` if the error is a ``ValidationException`` indicating the vector index is not
        yet available (Bedrock reports a 404 "no such index" or an invalid storage
        configuration while the newly created index propagates); ``False`` otherwise.
    """
    err = error.response.get("Error", {})
    if err.get("Code") != "ValidationException":
        return False
    message = err.get("Message", "").lower()
    return "no such index" in message or "storage configuration provided is invalid" in message


def _create_knowledge_base_with_retry(
    agent_client: Any,
    *,
    kb_name: str,
    description: str,
    role_arn: str,
    knowledge_base_configuration: dict[str, Any],
    storage_configuration: dict[str, Any],
) -> str:
    """Create the Knowledge Base, retrying while the new vector index becomes queryable.

    A freshly created OpenSearch Serverless index is not immediately usable. Bedrock
    validates it synchronously during CreateKnowledgeBase, so this retries the transient
    "index not ready" ``ValidationException`` with a bounded backoff and re-raises any other
    error (or once the timeout is exhausted).

    Args:
        agent_client: A boto3 ``bedrock-agent`` client.
        kb_name: The Knowledge Base name.
        description: The Knowledge Base description.
        role_arn: The Knowledge Base service role ARN.
        knowledge_base_configuration: The vector/embedding configuration.
        storage_configuration: The OpenSearch Serverless storage configuration.

    Returns:
        The created ``knowledgeBaseId``.
    """
    deadline = time.monotonic() + _KB_CREATE_RETRY_TIMEOUT_SECONDS
    while True:
        try:
            response = agent_client.create_knowledge_base(
                name=kb_name,
                description=description,
                roleArn=role_arn,
                knowledgeBaseConfiguration=knowledge_base_configuration,
                storageConfiguration=storage_configuration,
            )
            return response["knowledgeBase"]["knowledgeBaseId"]
        except ClientError as error:
            if not _is_index_not_ready(error) or time.monotonic() >= deadline:
                raise
            _LOGGER.info(
                "Vector index not yet queryable; retrying Knowledge Base creation in %ss",
                _KB_CREATE_RETRY_DELAY_SECONDS,
            )
            time.sleep(_KB_CREATE_RETRY_DELAY_SECONDS)


def _find_knowledge_base(agent_client: Any, name: str) -> str | None:
    """Find an existing Knowledge Base by exact name.

    Args:
        agent_client: A boto3 ``bedrock-agent`` client.
        name: The Knowledge Base name to match.

    Returns:
        The matching ``knowledgeBaseId``, or ``None`` if no Knowledge Base matches.
    """
    paginator = agent_client.get_paginator("list_knowledge_bases")
    for page in paginator.paginate():
        for summary in page.get("knowledgeBaseSummaries", []):
            if summary.get("name") == name:
                return summary["knowledgeBaseId"]
    return None


def _find_data_source(agent_client: Any, kb_id: str, name: str) -> str | None:
    """Find an existing data source on a Knowledge Base by exact name.

    Args:
        agent_client: A boto3 ``bedrock-agent`` client.
        kb_id: The owning Knowledge Base identifier.
        name: The data source name to match.

    Returns:
        The matching ``dataSourceId``, or ``None`` if no data source matches.
    """
    paginator = agent_client.get_paginator("list_data_sources")
    for page in paginator.paginate(knowledgeBaseId=kb_id):
        for summary in page.get("dataSourceSummaries", []):
            if summary.get("name") == name:
                return summary["dataSourceId"]
    return None


def _ensure_data_source(agent_client: Any, kb_id: str, name: str, bucket: str) -> str:
    """Create-or-reuse the S3 data source for a Knowledge Base.

    Args:
        agent_client: A boto3 ``bedrock-agent`` client.
        kb_id: The owning Knowledge Base identifier.
        name: The data source name.
        bucket: The source bucket name.

    Returns:
        The resolved ``dataSourceId``.
    """
    data_source_configuration = {
        "type": "S3",
        "s3Configuration": {"bucketArn": f"arn:aws:s3:::{bucket}"},
    }

    existing_id = _find_data_source(agent_client, kb_id, name)
    if existing_id is not None:
        agent_client.update_data_source(
            knowledgeBaseId=kb_id,
            dataSourceId=existing_id,
            name=name,
            dataSourceConfiguration=data_source_configuration,
        )
        return existing_id

    response = agent_client.create_data_source(
        knowledgeBaseId=kb_id,
        name=name,
        dataSourceConfiguration=data_source_configuration,
    )
    return response["dataSource"]["dataSourceId"]


def ensure_knowledge_base(config: TemplateConfig, template: dict[str, Any], bucket: str) -> str:
    """Create-or-update the Bedrock Knowledge Base and its S3 data source.

    The Knowledge Base is matched by its prefix-based name. When it already exists it
    is updated in place and its identifier is retained; otherwise it is created. The
    vector index is configured using ``BEDROCK_EMBEDDING_MODEL_ARN``.

    Args:
        config: The validated deployment configuration.
        template: The Knowledge Base template (unresolved placeholders permitted).
        bucket: The source bucket name backing the data source.

    Returns:
        The resolved ``knowledgeBaseId``.

    Raises:
        ConfigError: If ``BEDROCK_EMBEDDING_MODEL_ARN`` is unset or the service role
            ARN cannot be resolved from SSM.
    """
    resolved = _resolve_placeholders(template, config)
    embedding_model_arn = resolved.get("embeddingModelArn", "").strip()
    if not embedding_model_arn:
        raise ConfigError("BEDROCK_EMBEDDING_MODEL_ARN is required to deploy the Knowledge Base.")

    role_arn = get_ssm_parameter(config, resolved["roleArnSsmPath"])
    if not role_arn:
        raise ConfigError(
            f"Knowledge Base service role ARN not found at SSM path "
            f"{resolved['roleArnSsmPath']!r}."
        )

    kb_name = resolved.get("knowledgeBaseName") or resource_name(config, "kb")
    vector_store = resolved["vectorStore"]
    collection_name = vector_store["collectionName"]
    index_name = vector_store["indexName"]

    endpoint = _ensure_vector_collection(config, collection_name, role_arn)
    _ensure_vector_index(config, endpoint, index_name, _embedding_dimension(embedding_model_arn))

    agent_client = get_client("bedrock-agent", config)
    collection_arn = _collection_arn(config, collection_name)

    knowledge_base_configuration = {
        "type": "VECTOR",
        "vectorKnowledgeBaseConfiguration": {"embeddingModelArn": embedding_model_arn},
    }
    storage_configuration = {
        "type": "OPENSEARCH_SERVERLESS",
        "opensearchServerlessConfiguration": {
            "collectionArn": collection_arn,
            "vectorIndexName": index_name,
            "fieldMapping": {
                "vectorField": _VECTOR_FIELD,
                "textField": _TEXT_FIELD,
                "metadataField": _METADATA_FIELD,
            },
        },
    }

    kb_id = _find_knowledge_base(agent_client, kb_name)
    if kb_id is not None:
        agent_client.update_knowledge_base(
            knowledgeBaseId=kb_id,
            name=kb_name,
            description=resolved.get("description", ""),
            roleArn=role_arn,
            knowledgeBaseConfiguration=knowledge_base_configuration,
            storageConfiguration=storage_configuration,
        )
        _LOGGER.info("Updated existing Knowledge Base %s", kb_name)
    else:
        kb_id = _create_knowledge_base_with_retry(
            agent_client,
            kb_name=kb_name,
            description=resolved.get("description", ""),
            role_arn=role_arn,
            knowledge_base_configuration=knowledge_base_configuration,
            storage_configuration=storage_configuration,
        )
        _LOGGER.info("Created Knowledge Base %s", kb_name)

    _ensure_data_source(agent_client, kb_id, resource_name(config, "kb-source-ds"), bucket)
    return kb_id


def _collection_arn(config: TemplateConfig, collection: str) -> str:
    """Resolve the ARN of an OpenSearch Serverless collection by name.

    Args:
        config: The validated deployment configuration.
        collection: The vector collection name.

    Returns:
        The collection ARN.

    Raises:
        ConfigError: If the collection cannot be found.
    """
    aoss_client = get_client("opensearchserverless", config)
    details = aoss_client.batch_get_collection(names=[collection]).get("collectionDetails", [])
    if not details:
        raise ConfigError(f"Vector collection {collection!r} was not found.")
    return details[0]["arn"]


def deploy(config: TemplateConfig, manifest: dict[str, Any]) -> dict[str, Any]:
    """Idempotently deploy the Knowledge Base and its source bucket.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest of resolved resource identifiers (read-only here).

    Returns:
        A mapping ``{'knowledgeBaseId', 'sourceBucket'}`` with the resolved identifiers.
    """
    template = _load_template()
    bucket = ensure_source_bucket(config, template)
    knowledge_base_id = ensure_knowledge_base(config, template, bucket)
    return {"knowledgeBaseId": knowledge_base_id, "sourceBucket": bucket}


def main() -> int:
    """Standalone entry point for deploying the Knowledge Base stack.

    Loads configuration from ``.env``, reads the local manifest for the active stage,
    and runs :func:`deploy`. Exits non-zero on any configuration or deployment failure.

    Returns:
        ``0`` on success; ``1`` on a deployment or configuration failure.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from common.config import load_config  # local import to keep module import light
    from common.state import read_manifest

    artifacts_root = Path(__file__).resolve().parent.parent
    config = load_config(artifacts_root.parent / ".env")
    manifest = read_manifest(artifacts_root / "manifest.json")
    stage_manifest = manifest.get(config.stage, {})

    try:
        resolved = deploy(config, stage_manifest)
    except (ConfigError, ClientError) as exc:
        _LOGGER.error("Knowledge Base deploy failed: %s", exc)
        return 1

    _LOGGER.info("Knowledge Base deploy complete")
    return 0 if resolved else 1


if __name__ == "__main__":
    sys.exit(main())


_KB_DELETE_TIMEOUT_SECONDS = 300
_KB_DELETE_POLL_SECONDS = 10


def _is_not_found(error: ClientError) -> bool:
    """Return whether a ClientError indicates the target resource is already absent.

    Args:
        error: The raised boto3 client error.

    Returns:
        ``True`` if the error code marks the resource as not found.
    """
    return error.response.get("Error", {}).get("Code", "") in {
        "ResourceNotFoundException",
        "NoSuchBucket",
        "404",
    }


def _wait_kb_deleted(agent_client: Any, kb_id: str) -> None:
    """Poll until a Bedrock Knowledge Base no longer exists.

    Args:
        agent_client: A boto3 ``bedrock-agent`` client.
        kb_id: The Knowledge Base identifier being deleted.

    Raises:
        ConfigError: If the Knowledge Base is not gone within the timeout.
    """
    deadline = time.monotonic() + _KB_DELETE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            agent_client.get_knowledge_base(knowledgeBaseId=kb_id)
        except ClientError as exc:
            if _is_not_found(exc):
                return
            raise
        time.sleep(_KB_DELETE_POLL_SECONDS)
    raise ConfigError(
        f"Knowledge Base {kb_id!r} was not deleted within {_KB_DELETE_TIMEOUT_SECONDS} seconds."
    )


def _wait_collection_deleted(aoss_client: Any, collection: str) -> None:
    """Poll until an OpenSearch Serverless collection no longer exists.

    Args:
        aoss_client: A boto3 ``opensearchserverless`` client.
        collection: The vector collection name being deleted.

    Raises:
        ConfigError: If the collection is not gone within the timeout.
    """
    deadline = time.monotonic() + _KB_DELETE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        details = aoss_client.batch_get_collection(names=[collection]).get("collectionDetails", [])
        if not details:
            return
        time.sleep(_KB_DELETE_POLL_SECONDS)
    raise ConfigError(
        f"Vector collection {collection!r} was not deleted within "
        f"{_KB_DELETE_TIMEOUT_SECONDS} seconds."
    )


def _empty_bucket(s3_client: Any, bucket: str) -> None:
    """Delete every object version and delete marker in a versioned bucket.

    Args:
        s3_client: A boto3 S3 client.
        bucket: The bucket name to empty.
    """
    paginator = s3_client.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        to_delete = [
            {"Key": item["Key"], "VersionId": item["VersionId"]}
            for item in page.get("Versions", []) + page.get("DeleteMarkers", [])
        ]
        if to_delete:
            s3_client.delete_objects(Bucket=bucket, Delete={"Objects": to_delete})


def _delete_collection_policies(aoss_client: Any, collection: str, *, dry_run: bool) -> None:
    """Delete the encryption, network, and data-access policies for a collection.

    The policy name mirrors the creation logic (the collection name truncated to 32
    characters). Each delete tolerates an already-absent policy.

    Args:
        aoss_client: A boto3 ``opensearchserverless`` client.
        collection: The vector collection name.
        dry_run: When ``True``, log without issuing any delete request.
    """
    policy_name = collection[:32]
    security_types = ("encryption", "network")
    for policy_type in security_types:
        if dry_run:
            _LOGGER.info("[dry-run] Would delete %s security policy %s", policy_type, policy_name)
            continue
        try:
            aoss_client.delete_security_policy(name=policy_name, type=policy_type)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
    if dry_run:
        _LOGGER.info("[dry-run] Would delete data access policy %s", policy_name)
        return
    try:
        aoss_client.delete_access_policy(name=policy_name, type="data")
    except ClientError as exc:
        if not _is_not_found(exc):
            raise


def destroy(config: TemplateConfig, manifest: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Tear down the Knowledge Base, its vector store, and its source bucket.

    Deletion order: the Bedrock Knowledge Base (which removes its data source) is deleted
    and awaited first so it stops referencing the vector collection; then the OpenSearch
    Serverless collection is deleted and awaited, followed by its three policies; finally
    the versioned S3 source bucket is emptied and removed. Resources are matched by their
    prefix-based names. The KB service IAM role, KMS key, and SSM parameters (owned by the
    CDK layer) are never deleted. Every step tolerates an already-absent resource.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest record (unused; discovery is name-based).
        dry_run: When ``True``, discover and log without issuing any delete request.

    Returns:
        A map of the resources that were (or would be) deleted.
    """
    del manifest
    resolved = _resolve_placeholders(_load_template(), config)
    kb_name = resolved.get("knowledgeBaseName") or resource_name(config, "kb")
    collection_name = resolved["vectorStore"]["collectionName"]
    bucket = resolved.get("sourceBucketName") or resource_name(config, "kb-source")

    removed: dict[str, Any] = {}

    agent_client = get_client("bedrock-agent", config)
    kb_id = _find_knowledge_base(agent_client, kb_name)
    if kb_id:
        if dry_run:
            _LOGGER.info("[dry-run] Would delete Knowledge Base %s (%s)", kb_name, kb_id)
        else:
            agent_client.delete_knowledge_base(knowledgeBaseId=kb_id)
            _wait_kb_deleted(agent_client, kb_id)
            _LOGGER.info("Deleted Knowledge Base %s (%s)", kb_name, kb_id)
        removed["knowledgeBaseId"] = kb_id

    aoss_client = get_client("opensearchserverless", config)
    details = aoss_client.batch_get_collection(names=[collection_name]).get("collectionDetails", [])
    if details:
        collection_id = details[0]["id"]
        if dry_run:
            _LOGGER.info("[dry-run] Would delete vector collection %s (%s)", collection_name, collection_id)
        else:
            aoss_client.delete_collection(id=collection_id)
            _wait_collection_deleted(aoss_client, collection_name)
            _LOGGER.info("Deleted vector collection %s", collection_name)
        removed["collection"] = collection_name
    _delete_collection_policies(aoss_client, collection_name, dry_run=dry_run)

    s3_client = get_client("s3", config)
    if _bucket_exists(s3_client, bucket):
        if dry_run:
            _LOGGER.info("[dry-run] Would empty and delete source bucket %s", bucket)
        else:
            _empty_bucket(s3_client, bucket)
            s3_client.delete_bucket(Bucket=bucket)
            _LOGGER.info("Deleted Knowledge Base source bucket %s", bucket)
        removed["sourceBucket"] = bucket

    return removed
