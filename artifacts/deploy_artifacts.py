"""Orchestrator entrypoint for the connect-template artifact deployers.

This is the single entrypoint the GitHub Actions workflows invoke. It loads and
validates ``.env`` configuration, fails fast on any invalid combination *before* any
AWS mutation, resolves the Connect instance identifier published by the CDK layer, and
then runs each enabled conditional deployer in strict dependency order:

    Knowledge Base -> Wisdom Assistant -> Lex bot -> Contact flows

The Knowledge Base is provisioned before Wisdom so the orchestration agent's Retrieve
tool can reference the resolved knowledge-base association, and Wisdom is provisioned
before Lex so the QnA intent can reference the resolved assistant identifier
(Requirements 13.1, 13.2). Conditional gating lives here (the single source of truth)
so local runs and CI behave identically.

The Manifest (``artifacts/manifest.json``) is keyed by Stage and rewritten with an
atomic, durable write after every successful step, so an interrupted run retains the
identifiers resolved up to the point of failure and re-runs converge idempotently
(Requirements 14.1, 14.4). On any deployer failure, dependent deployers are skipped,
already-persisted identifiers are retained, an error naming the failed prerequisite and
the skipped dependents is surfaced, and the process exits non-zero (Requirement 13.5).

Log output names operations and resources only; it never records secrets or PII.
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable

from botocore.exceptions import ClientError

try:
    from common.aws import RetryExhaustedError, get_ssm_parameter
    from common.config import ConfigError, TemplateConfig, load_config
    from common.config import validate_dependencies, validate_region
    from common.state import (
        ManifestError,
        merge_stage_results,
        read_manifest,
        write_manifest,
    )
    from flows import deploy_flows
    from knowledge_base import deploy_knowledge_base
    from lex import deploy_lex_bot
    from wisdom import deploy_wisdom_agent
except ImportError:  # pragma: no cover - support running as a standalone script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common.aws import RetryExhaustedError, get_ssm_parameter
    from common.config import ConfigError, TemplateConfig, load_config
    from common.config import validate_dependencies, validate_region
    from common.state import (
        ManifestError,
        merge_stage_results,
        read_manifest,
        write_manifest,
    )
    from flows import deploy_flows
    from knowledge_base import deploy_knowledge_base
    from lex import deploy_lex_bot
    from wisdom import deploy_wisdom_agent

logger = logging.getLogger(__name__)

_ARTIFACTS_ROOT = Path(__file__).resolve().parent
ENV_PATH = _ARTIFACTS_ROOT.parent / ".env"
MANIFEST_PATH = _ARTIFACTS_ROOT / "manifest.json"

_INSTANCE_ID_SSM_SUFFIX = "connect/instance-id"

_CONNECT_INSTANCE_ID_PATTERN: re.Pattern[str] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


class OrchestrationError(Exception):
    """Raised when the orchestrator cannot proceed and must exit non-zero.

    The message names the failed prerequisite (and any skipped dependents) so the
    cause is identifiable from the logs without exposing any secret or PII.
    """


def _is_valid_connect_instance_id(value: str) -> bool:
    """Return whether a value is a syntactically valid Connect instance identifier.

    A Connect instance identifier is a UUID. This check rejects empty strings and any
    value that does not match the canonical hyphenated UUID form.

    Args:
        value: The candidate instance identifier.

    Returns:
        ``True`` when ``value`` is a syntactically valid Connect instance identifier.
    """
    return bool(_CONNECT_INSTANCE_ID_PATTERN.fullmatch(value.strip()))


def resolve_connect_instance_id(config: TemplateConfig) -> str:
    """Resolve and validate the Connect instance identifier before any AWS mutation.

    The identifier is read from the SSM parameter the CDK layer publishes under
    ``/{prefix}/connect/instance-id`` (Requirement 15.1). A pinned
    ``CONNECT_INSTANCE_ID`` override, when supplied, takes precedence. Transient SSM
    throttling is absorbed by the shared retry helper for up to five attempts
    (Requirement 15.5).

    Args:
        config: The validated deployment configuration supplying the prefix and region.

    Returns:
        The resolved, syntactically valid Connect instance identifier.

    Raises:
        OrchestrationError: If the parameter is absent (Requirement 15.3), present but
            empty or not a valid Connect instance identifier (Requirement 15.4), or the
            read fails after exhausting the retry budget or with a non-transient AWS
            error (Requirement 15.5).
    """
    parameter_name = f"/{config.prefix}/{_INSTANCE_ID_SSM_SUFFIX}"

    override = config.overrides.get("CONNECT_INSTANCE_ID", "").strip()
    if override:
        if not _is_valid_connect_instance_id(override):
            raise OrchestrationError(
                "CONNECT_INSTANCE_ID override is present but is not a syntactically "
                "valid Connect instance identifier."
            )
        logger.info("Using Connect instance id from CONNECT_INSTANCE_ID override.")
        return override

    try:
        value = get_ssm_parameter(config, parameter_name)
    except RetryExhaustedError as exc:
        raise OrchestrationError(
            f"Failed to read the Connect instance id from SSM parameter "
            f"{parameter_name!r} after exhausting retries: {exc}"
        ) from exc
    except ClientError as exc:
        raise OrchestrationError(
            f"Failed to read the Connect instance id from SSM parameter "
            f"{parameter_name!r}: {exc}"
        ) from exc

    if value is None:
        raise OrchestrationError(
            f"Connect instance id SSM parameter {parameter_name!r} was not found. "
            "Run the CDK layer first to provision the Connect instance and publish "
            "this parameter, then re-run the artifact deployer."
        )

    if not _is_valid_connect_instance_id(value):
        raise OrchestrationError(
            f"Connect instance id SSM parameter {parameter_name!r} is present but its "
            "value is empty or not a syntactically valid Connect instance identifier."
        )

    logger.info("Resolved Connect instance id from SSM.")
    return value.strip()


def _run_deployer(
    name: str,
    section_key: str,
    deploy_fn: Callable[[TemplateConfig, dict[str, Any]], dict[str, Any]],
    config: TemplateConfig,
    manifest: dict[str, Any],
    stage_record: dict[str, Any],
) -> None:
    """Run a single deployer step and persist its results to the Manifest.

    The deployer receives the current Stage record so it can read identifiers resolved
    by earlier steps (e.g. the Knowledge Base id consumed by Wisdom). Its results are
    merged into the Stage record under ``section_key`` and the full Manifest is rewritten
    atomically before returning, so an interruption never loses a completed step
    (Requirements 14.1, 14.4).

    Args:
        name: Human-readable deployer name used in logs.
        section_key: Stage-record key the results are stored under (e.g. ``knowledgeBase``).
        deploy_fn: The deployer's ``deploy(config, manifest)`` callable.
        config: The validated deployment configuration.
        manifest: The full Manifest mapping keyed by Stage.
        stage_record: The Stage record passed to the deployer.
    """
    logger.info("Deploying %s...", name)
    results = deploy_fn(config, stage_record)
    merge_stage_results(manifest, config.stage, {section_key: results})
    write_manifest(MANIFEST_PATH, manifest)
    logger.info("%s deploy complete; manifest persisted.", name)


def build_pipeline(
    config: TemplateConfig,
) -> list[tuple[str, str, Callable[..., dict[str, Any]], bool]]:
    """Build the conditional-artifact deployment pipeline in dependency order.

    The pipeline contains only the four conditional artifacts (Knowledge Base, Wisdom
    Assistant, Lex bot, contact flows) in their strict dependency order. The mandatory
    layers -- the Connect Instance (owned by CDK) and the Lambda function set (owned by
    Serverless) -- are deliberately absent: they are never gated by an ``enable_*`` flag
    and are deployed by their own layers before the orchestrator runs (Property 1).

    Args:
        config: The validated deployment configuration whose ``enable_*`` flags decide
            which conditional artifacts run.

    Returns:
        A list of ``(name, section_key, deploy_fn, enabled)`` tuples, one per conditional
        artifact, in the order Knowledge Base -> Wisdom -> Lex -> Flows.
    """
    return [
        (
            "Knowledge Base",
            "knowledgeBase",
            deploy_knowledge_base.deploy,
            config.enable_knowledge_base,
        ),
        ("Wisdom Assistant", "wisdom", deploy_wisdom_agent.deploy, config.enable_wisdom_agent),
        ("Lex bot", "lexBot", deploy_lex_bot.deploy, config.enable_lex_bot),
        ("Contact flows", "flows", deploy_flows.deploy, config.enable_contact_flows),
    ]


def main() -> int:
    """Load configuration, validate it, and deploy enabled artifacts in order.

    Returns:
        ``0`` on success; a non-zero status on any configuration, manifest, instance
        resolution, or deployer failure.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        config = load_config(ENV_PATH)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    try:
        validate_dependencies(config)
        validate_region(config)
        if config.enable_knowledge_base and not config.bedrock_embedding_model_arn:
            raise ConfigError(
                "ENABLE_KNOWLEDGE_BASE is set but BEDROCK_EMBEDDING_MODEL_ARN is unset "
                "or empty; set the embedding model ARN before deploying the Knowledge Base."
            )
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    try:
        manifest = read_manifest(MANIFEST_PATH)
    except ManifestError as exc:
        logger.error("Manifest error: %s", exc)
        return 1

    try:
        instance_id = resolve_connect_instance_id(config)
    except OrchestrationError as exc:
        logger.error("%s", exc)
        return 1

    stage_record = manifest.setdefault(config.stage, {})
    merge_stage_results(manifest, config.stage, {"connectInstanceId": instance_id})
    try:
        write_manifest(MANIFEST_PATH, manifest)
    except OSError as exc:
        logger.error("Failed to persist manifest: %s", exc)
        return 1

    if config.enable_knowledge_base and not config.enable_wisdom_agent:
        logger.warning(
            "ENABLE_KNOWLEDGE_BASE is set without ENABLE_WISDOM_AGENT: the Knowledge "
            "Base will be provisioned but no resource consumes it."
        )

    pipeline = build_pipeline(config)

    enabled_steps = [step for step in pipeline if step[3]]

    for index, (name, section_key, deploy_fn, _enabled) in enumerate(enabled_steps):
        try:
            _run_deployer(name, section_key, deploy_fn, config, manifest, stage_record)
        except Exception as exc:  # noqa: BLE001 - surface any deployer failure uniformly
            skipped = [step[0] for step in enabled_steps[index + 1 :]]
            if skipped:
                logger.error(
                    "%s deploy failed: %s. Skipping dependent artifact(s): %s. "
                    "Retaining already-persisted manifest.",
                    name,
                    exc,
                    ", ".join(skipped),
                )
            else:
                logger.error(
                    "%s deploy failed: %s. Retaining already-persisted manifest.",
                    name,
                    exc,
                )
            return 1

    logger.info("Artifact deployment complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
