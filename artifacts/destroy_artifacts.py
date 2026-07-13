"""Teardown orchestrator for the connect-template artifact deployers.

This is the local-only counterpart to ``deploy_artifacts.py``. It removes every AWS
resource the artifact layer creates, in reverse dependency order:

    Contact flows -> Lex bot -> Wisdom Assistant -> Knowledge Base

Unlike the deploy orchestrator, teardown is deliberately NOT gated by the ``ENABLE_*``
flags: a flag may have been switched off while its resource still exists, so every layer
is always attempted. Resources are rediscovered by their prefix-based name (the same way
the deployers discover them), so teardown works even when ``manifest.json`` is absent.

Resources owned by other layers -- the Amazon Connect instance and KMS key (CDK), the
service IAM roles (CDK), and the Lambda functions (Serverless) -- are never touched.

Each layer's teardown is best-effort: a failure in one layer is recorded and reported,
but the remaining layers still run. The process exits non-zero if any layer failed.
Pass ``--dry-run`` to preview deletions without mutating AWS, and ``--yes`` to skip the
interactive confirmation prompt.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Callable

try:
    from common.aws import get_ssm_parameter
    from common.config import ConfigError, TemplateConfig, load_config, validate_region_format
    from common.state import ManifestError, read_manifest, write_manifest
    from flows import deploy_flows
    from knowledge_base import deploy_knowledge_base
    from lex import deploy_lex_bot
    from wisdom import deploy_wisdom_agent
except ImportError:  # pragma: no cover - support running as a standalone script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common.aws import get_ssm_parameter
    from common.config import ConfigError, TemplateConfig, load_config, validate_region_format
    from common.state import ManifestError, read_manifest, write_manifest
    from flows import deploy_flows
    from knowledge_base import deploy_knowledge_base
    from lex import deploy_lex_bot
    from wisdom import deploy_wisdom_agent

logger = logging.getLogger(__name__)

_ARTIFACTS_ROOT = Path(__file__).resolve().parent
ENV_PATH = _ARTIFACTS_ROOT.parent / ".env"
MANIFEST_PATH = _ARTIFACTS_ROOT / "manifest.json"

_INSTANCE_ID_SSM_SUFFIX = "connect/instance-id"


def _resolve_instance_id(config: TemplateConfig, stage_record: dict[str, Any]) -> str | None:
    """Resolve the Connect instance id without failing when it is unavailable.

    Teardown must work even after the Connect instance is gone, so this never raises.
    Resolution order: a pinned ``CONNECT_INSTANCE_ID`` override, the value persisted in the
    manifest stage record, then the SSM parameter the CDK layer publishes.

    Args:
        config: The validated deployment configuration.
        stage_record: The manifest record for the active stage.

    Returns:
        The resolved Connect instance identifier, or ``None`` when it cannot be resolved.
    """
    override = config.overrides.get("CONNECT_INSTANCE_ID", "").strip()
    if override:
        return override

    persisted = stage_record.get("connectInstanceId")
    if persisted:
        return str(persisted)

    try:
        value = get_ssm_parameter(config, f"/{config.prefix}/{_INSTANCE_ID_SSM_SUFFIX}")
    except Exception as exc:  # noqa: BLE001 - resolution is strictly best-effort
        logger.warning("Could not read Connect instance id from SSM: %s", exc)
        return None
    return value.strip() if value else None


def _confirm(stage: str, prefix: str) -> bool:
    """Prompt for interactive confirmation before destroying resources.

    Args:
        stage: The stage being torn down.
        prefix: The resource-name prefix whose resources will be deleted.

    Returns:
        ``True`` when the operator types the exact stage name, otherwise ``False``.
    """
    logger.warning(
        "About to DELETE all artifact resources for prefix %r (stage %r). "
        "This is irreversible.",
        prefix,
        stage,
    )
    answer = input(f"Type the stage name '{stage}' to confirm: ").strip()
    return answer == stage


def build_pipeline() -> list[tuple[str, Callable[..., dict[str, Any]]]]:
    """Build the teardown pipeline in reverse dependency order.

    Returns:
        A list of ``(name, destroy_fn)`` tuples ordered Flows -> Lex -> Wisdom -> KB.
    """
    return [
        ("Contact flows", deploy_flows.destroy),
        ("Lex bot", deploy_lex_bot.destroy),
        ("Wisdom Assistant", deploy_wisdom_agent.destroy),
        ("Knowledge Base", deploy_knowledge_base.destroy),
    ]


def _prune_manifest(stage: str) -> None:
    """Remove the torn-down stage from the manifest, deleting it when empty.

    Args:
        stage: The stage whose record should be removed.
    """
    try:
        manifest = read_manifest(MANIFEST_PATH)
    except ManifestError as exc:
        logger.warning("Manifest not pruned (%s).", exc)
        return

    if stage not in manifest:
        return

    del manifest[stage]
    if manifest:
        write_manifest(MANIFEST_PATH, manifest)
    else:
        MANIFEST_PATH.unlink(missing_ok=True)
    logger.info("Removed stage %r from manifest.", stage)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse command-line arguments for the teardown orchestrator.

    Args:
        argv: The argument vector, or ``None`` to read from ``sys.argv``.

    Returns:
        The parsed arguments namespace with ``dry_run`` and ``yes`` flags.
    """
    parser = argparse.ArgumentParser(
        description="Tear down all artifact-layer AWS resources for the configured stage."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List the resources that would be deleted without mutating AWS.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Load configuration and tear down every artifact-layer resource in reverse order.

    Args:
        argv: Optional argument vector for testing; defaults to ``sys.argv``.

    Returns:
        ``0`` on success (or a confirmed-cancel); a non-zero status on configuration
        failure or when any layer's teardown fails.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args(argv)

    try:
        config = load_config(ENV_PATH)
        validate_region_format(config.region)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    try:
        manifest = read_manifest(MANIFEST_PATH)
    except ManifestError as exc:
        logger.error("Manifest error: %s", exc)
        return 1

    stage_record = dict(manifest.get(config.stage, {}))
    instance_id = _resolve_instance_id(config, stage_record)
    if instance_id:
        stage_record["connectInstanceId"] = instance_id
    else:
        logger.warning(
            "Connect instance id unresolved; Connect-side cleanup (flows, bot and "
            "assistant associations) will be skipped."
        )

    if not args.dry_run and not args.yes:
        if not _confirm(config.stage, config.prefix):
            logger.info("Confirmation failed; aborting without deleting anything.")
            return 0

    mode = "[dry-run] " if args.dry_run else ""
    logger.info("%sTearing down artifact resources for prefix %s", mode, config.prefix)

    failures: list[str] = []
    for name, destroy_fn in build_pipeline():
        try:
            logger.info("%sDestroying %s...", mode, name)
            destroy_fn(config, stage_record, dry_run=args.dry_run)
            logger.info("%s%s teardown complete.", mode, name)
        except Exception as exc:  # noqa: BLE001 - surface every layer failure uniformly
            logger.error("%s teardown failed: %s", name, exc)
            failures.append(name)

    if failures:
        logger.error(
            "Teardown finished with failures in: %s. Re-run after resolving the cause; "
            "teardown is idempotent.",
            ", ".join(failures),
        )
        return 1

    if not args.dry_run:
        _prune_manifest(config.stage)

    logger.info("%sArtifact teardown complete.", mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
