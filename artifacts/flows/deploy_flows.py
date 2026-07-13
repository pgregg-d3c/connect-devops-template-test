"""Conditional contact-flow deployer for the connect-template artifact layer.

Mirrors the behavior proven in ``import_connect.py``: contact flows are created or
updated by name and always left in status ``SAVED``. This deployer NEVER publishes or
activates a flow, so every imported flow can be reviewed in the Amazon Connect console
before it goes live.

Idempotency is by name: an existing flow whose name matches a template is updated in
place (retaining its identifier); a flow that does not yet exist is created with status
``SAVED``. If importing any flow fails, the deployer raises :class:`FlowDeployError` so
the orchestrator exits with a non-zero status without publishing or activating anything.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from common.aws import get_client
from common.config import TemplateConfig

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"

_PREFIX_PLACEHOLDER = "${PREFIX}"
_FLOW_STATUS_SAVED = "SAVED"
_DEFAULT_FLOW_TYPE = "CONTACT_FLOW"


class FlowDeployError(Exception):
    """Raised when a contact flow cannot be imported.

    The orchestrator treats this exception as a fail-fast signal: it is raised instead
    of publishing or activating any flow, so a failed import leaves every flow in its
    pre-existing state and causes a non-zero exit.
    """


def _render_placeholders(text: str, config: TemplateConfig) -> str:
    """Resolve template placeholders against the deployment configuration.

    Args:
        text: Raw template text that may contain ``${PREFIX}`` placeholders.
        config: The validated deployment configuration supplying the prefix.

    Returns:
        The text with every supported placeholder replaced by its resolved value.
    """
    return text.replace(_PREFIX_PLACEHOLDER, config.prefix)


def load_flow_templates(
    config: TemplateConfig, templates_dir: Path = TEMPLATES_DIR
) -> list[dict[str, Any]]:
    """Load and render every contact-flow template from disk.

    Each ``*.json`` template under ``templates_dir`` is read, has its placeholders
    resolved, and is parsed into a flow definition. The flow's ``Content`` is serialized
    to the JSON string expected by the Connect import APIs.

    Args:
        config: The validated deployment configuration used to resolve placeholders.
        templates_dir: Directory containing the contact-flow template files.

    Returns:
        A list of flow records, each with ``name``, ``type``, ``description``, and a
        JSON-serialized ``content`` string, ordered by template filename.
    """
    flows: list[dict[str, Any]] = []
    for path in sorted(templates_dir.glob("*.json")):
        rendered = _render_placeholders(path.read_text(encoding="utf-8"), config)
        obj = json.loads(rendered)
        flows.append(
            {
                "name": obj["Name"],
                "type": obj.get("Type", _DEFAULT_FLOW_TYPE),
                "description": obj.get("Description", "") or "",
                "content": json.dumps(obj["Content"]),
            }
        )
    return flows


def list_existing_flows(connect: Any, instance_id: str) -> dict[str, str]:
    """Return a name to contact-flow identifier map for existing flows.

    Args:
        connect: A boto3 Amazon Connect client.
        instance_id: The Connect instance identifier to enumerate flows for.

    Returns:
        A mapping of existing contact-flow name to its identifier, used to make imports
        idempotent by name.
    """
    existing: dict[str, str] = {}
    paginator = connect.get_paginator("list_contact_flows")
    for page in paginator.paginate(InstanceId=instance_id):
        for item in page.get("ContactFlowSummaryList", []):
            existing[item["Name"]] = item["Id"]
    return existing


def ensure_contact_flow(
    connect: Any,
    instance_id: str,
    flow: dict[str, Any],
    existing: dict[str, str],
) -> str:
    """Create or update a single contact flow as ``SAVED`` without publishing.

    If a flow with the same name already exists its content is updated in place and its
    identifier is retained; otherwise the flow is created with status ``SAVED``. Neither
    branch publishes or activates the flow.

    Args:
        connect: A boto3 Amazon Connect client.
        instance_id: The Connect instance identifier to import into.
        flow: A rendered flow record from :func:`load_flow_templates`.
        existing: Map of existing flow name to identifier for idempotent reuse.

    Returns:
        The resolved contact-flow identifier.

    Raises:
        FlowDeployError: If the create or update request fails. The flow is neither
            published nor activated.
    """
    name = flow["name"]
    try:
        if name in existing:
            flow_id = existing[name]
            connect.update_contact_flow_content(
                InstanceId=instance_id,
                ContactFlowId=flow_id,
                Content=flow["content"],
            )
            logger.info("Updated contact flow (SAVED): %s (%s)", name, flow_id)
            return flow_id

        response = connect.create_contact_flow(
            InstanceId=instance_id,
            Name=name,
            Type=flow["type"],
            Content=flow["content"],
            Status=_FLOW_STATUS_SAVED,
            Description=flow["description"],
        )
        flow_id = response["ContactFlowId"]
        logger.info("Created contact flow (SAVED): %s (%s)", name, flow_id)
        return flow_id
    except ClientError as exc:
        raise FlowDeployError(f"Failed to import contact flow '{name}': {exc}") from exc


def _resolve_instance_id(config: TemplateConfig, manifest: dict[str, Any]) -> str:
    """Resolve the Connect instance identifier for flow imports.

    The manifest value published by the orchestrator takes precedence; a pinned
    ``CONNECT_INSTANCE_ID`` override is used as a fallback.

    Args:
        config: The validated deployment configuration (source of overrides).
        manifest: The current manifest of resolved resource identifiers.

    Returns:
        The resolved Connect instance identifier.

    Raises:
        FlowDeployError: If no Connect instance identifier can be resolved.
    """
    instance_id = manifest.get("connectInstanceId") or config.overrides.get("CONNECT_INSTANCE_ID")
    if not instance_id:
        raise FlowDeployError(
            "Connect instance identifier is unavailable; run the CDK layer first."
        )
    return instance_id


def deploy(config: TemplateConfig, manifest: dict[str, Any]) -> dict[str, Any]:
    """Idempotently import contact-flow artifacts as ``SAVED``.

    Gated by ``ENABLE_CONTACT_FLOWS``: when the flag is not truthy no flow is imported
    and an empty map is returned. When enabled, every template flow is created or updated
    by name with status ``SAVED`` and is never published or activated.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest of resolved resource identifiers; supplies the
            resolved Connect instance identifier.

    Returns:
        A map of contact-flow name to its resolved contact-flow identifier. Empty when
        ``ENABLE_CONTACT_FLOWS`` is not truthy or no templates exist.

    Raises:
        FlowDeployError: If the Connect instance cannot be resolved or any flow import
            fails. No flow is published or activated on failure.
    """
    if not config.enable_contact_flows:
        return {}

    flows = load_flow_templates(config)
    if not flows:
        return {}

    instance_id = _resolve_instance_id(config, manifest)
    connect = get_client("connect", config)
    existing = list_existing_flows(connect, instance_id)

    resolved: dict[str, str] = {}
    for flow in flows:
        resolved[flow["name"]] = ensure_contact_flow(connect, instance_id, flow, existing)
    return resolved


_NOT_FOUND_CODES: frozenset[str] = frozenset(
    {"ResourceNotFoundException", "InstanceNotFoundException", "InvalidParameterException"}
)


def _is_instance_gone(error: ClientError) -> bool:
    """Return whether a ClientError indicates the Connect instance no longer exists.

    Args:
        error: The raised boto3 client error.

    Returns:
        ``True`` if the error code indicates the instance (or flow) is already absent.
    """
    return error.response.get("Error", {}).get("Code", "") in _NOT_FOUND_CODES


def destroy(config: TemplateConfig, manifest: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Delete the contact flows this layer imports, by name, if they still exist.

    Flows live inside the Connect instance. When the instance identifier cannot be
    resolved (e.g. the instance was already destroyed by the CDK layer), there is nothing
    to clean and an empty map is returned. Deletion is idempotent: a template flow that is
    not present is skipped. The Connect instance itself is never deleted here.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest record; supplies the resolved Connect instance id.
        dry_run: When ``True``, discover and log the flows that would be deleted without
            issuing any delete request.

    Returns:
        A map of deleted contact-flow name to its identifier (the planned deletions when
        ``dry_run`` is ``True``).

    Raises:
        FlowDeployError: If a delete request fails for a reason other than the flow or
            instance already being absent.
    """
    instance_id = manifest.get("connectInstanceId") or config.overrides.get("CONNECT_INSTANCE_ID")
    if not instance_id:
        logger.info("No Connect instance id resolved; skipping contact-flow cleanup.")
        return {}

    connect = get_client("connect", config)
    try:
        existing = list_existing_flows(connect, instance_id)
    except ClientError as exc:
        if _is_instance_gone(exc):
            logger.info("Connect instance %s not found; contact flows already gone.", instance_id)
            return {}
        raise

    removed: dict[str, str] = {}
    for flow in load_flow_templates(config):
        name = flow["name"]
        flow_id = existing.get(name)
        if not flow_id:
            continue
        if dry_run:
            logger.info("[dry-run] Would delete contact flow %s (%s)", name, flow_id)
            removed[name] = flow_id
            continue
        try:
            connect.delete_contact_flow(InstanceId=instance_id, ContactFlowId=flow_id)
        except ClientError as exc:
            if _is_instance_gone(exc):
                continue
            raise FlowDeployError(f"Failed to delete contact flow '{name}': {exc}") from exc
        logger.info("Deleted contact flow %s (%s)", name, flow_id)
        removed[name] = flow_id
    return removed
